"""Продажа ключей диллерам с автоматической проверкой оплаты через Binance.

Как это работает:
  1. Диллер выбирает количество ключей и способ оплаты (Binance Pay или USDT в нужной сети).
  2. Бот создаёт счёт с УНИКАЛЬНОЙ суммой (например 30.37 USDT) — по ней платёж узнаётся среди других.
  3. Раз в 30 секунд бот смотрит историю Binance владельца (пополнения и Binance Pay).
     Пришла ровно такая сумма после создания счёта → счёт оплачен → диллеру начисляется пакет ключей.
  4. Пакет: N ключей; все ключи из пакета отключатся через «срок пакета» дней от момента оплаты.
"""
from __future__ import annotations

import asyncio
import html
import logging
import random
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Optional

from aiogram import Bot

from . import services
from .binance import Binance, BinanceError
from .config import Config
from .db import DB

log = logging.getLogger(__name__)
esc = html.escape
INVOICE_TTL = 60 * 60            # счёт ждёт оплату час (поздние оплаты ещё сутки засчитываются)
CENT = Decimal("0.01")

# названия сетей для людей (Binance отдаёт свои, но короткие привычнее)
NETWORK_NAMES = {"BSC": "BEP20 (BSC)", "TRX": "TRC20 (Tron)", "ETH": "ERC20 (Ethereum)", "TON": "TON",
                 "APT": "Aptos", "SOL": "Solana", "MATIC": "Polygon", "ARBITRUM": "Arbitrum One",
                 "OPTIMISM": "Optimism", "AVAXC": "Avalanche C", "BASE": "Base", "NEAR": "NEAR"}


def network_name(code: str) -> str:
    return NETWORK_NAMES.get(code, code)


def method_name(method: str) -> str:
    return "Binance Pay" if method == "pay" else f"USDT {network_name(method)}"


@dataclass
class Sale:
    enabled: bool
    price: Decimal          # за 1 ключ, USDT
    days: int               # срок пакета
    min_qty: int
    pay_id: str             # Binance ID для Binance Pay
    networks: list[str]     # включённые сети USDT (коды Binance)
    api_key: str
    api_secret: str

    @property
    def binance_ready(self) -> bool:
        return bool(self.api_key and self.api_secret)

    @property
    def methods(self) -> list[str]:
        return (["pay"] if self.pay_id else []) + self.networks


def sale(db: DB) -> Sale:
    def dec(key, default):
        try:
            return Decimal(db.get_setting(key, default))
        except Exception:
            return Decimal(default)
    return Sale(
        enabled=db.get_setting("sale_enabled", "0") == "1",
        price=dec("sale_price", "2"),
        days=int(db.get_setting("sale_days", "30")),
        min_qty=int(db.get_setting("sale_min_qty", "1")),
        pay_id=db.get_setting("binance_pay_id", "") or "",
        networks=[n for n in (db.get_setting("sale_networks", "") or "").split(",") if n],
        api_key=db.get_setting("binance_key", "") or "",
        api_secret=db.get_setting("binance_secret", "") or "",
    )


def sale_on(db: DB) -> bool:
    """Продажи включены: диллер создаёт ключи только из оплаченных пакетов."""
    return sale(db).enabled


def client(db: DB) -> Binance:
    s = sale(db)
    return Binance(s.api_key, s.api_secret)


def fmt(amount: Decimal) -> str:
    return f"{amount.quantize(CENT, rounding=ROUND_DOWN)}"


def unique_amount(db: DB, base: Decimal) -> Decimal:
    """base + несколько центов, которых нет среди открытых счетов — чтобы узнать, кто заплатил."""
    taken = {Decimal(i["amount"]) for i in db.open_invoices()}
    cents = list(range(1, 100))
    random.shuffle(cents)
    for c in cents:
        amount = (base + Decimal(c) * CENT).quantize(CENT)
        if amount not in taken:
            return amount
    raise RuntimeError("Слишком много открытых счетов, попробуйте через несколько минут")


async def create_invoice(db: DB, dealer_id: int, qty: int, method: str) -> int:
    s = sale(db)
    amount = unique_amount(db, (s.price * qty).quantize(CENT))
    address = memo = None
    if method != "pay":
        cached = db.get_setting(f"addr_{method}")
        if cached:
            address, _, memo = cached.partition("|")
            memo = memo or None
        else:
            address, memo = await client(db).deposit_address(method)
            db.set_setting(f"addr_{method}", f"{address}|{memo or ''}")
    return db.add_invoice(dealer_id, qty, fmt(amount), method, address, memo, INVOICE_TTL)


async def credit(bot: Bot, db: DB, cfg: Config, inv, txid: str) -> Optional[int]:
    """Счёт оплачен: начислить пакет ключей диллеру и сообщить. → id пакета (None — уже был оплачен)."""
    s = sale(db)
    pid = db.add_purchase(inv["dealer_id"], inv["qty"], s.days, inv["amount"], inv["method"])
    if not db.mark_invoice_paid(inv["id"], txid, pid):
        with db.conn:
            db.conn.execute("DELETE FROM purchases WHERE id=?", (pid,))
        return None
    p = db.purchase(pid)
    dealer = db.dealer(inv["dealer_id"])
    until = services.fmt_date(p["expires_at"])
    if dealer and dealer["tg_id"]:
        await services.safe_send(bot, dealer["tg_id"],
                                 f"✅ <b>Оплата получена</b>\nДоступно ключей: <b>+{inv['qty']}</b>\n"
                                 f"Ключи из этого пакета действуют до <b>{until}</b>.\n"
                                 "Создайте ключ: 🏠 Главное меню → ➕ Новый ключ")
    name = esc(dealer["name"]) if dealer else "?"
    await services.notify_admins(bot, cfg, f"💰 <b>Оплата от диллера {name}</b>\n"
                                           f"{inv['amount']} USDT · {esc(method_name(inv['method']))}\n"
                                           f"+{inv['qty']} ключей до {until}")
    return pid


async def check_payments(bot: Bot, db: DB, cfg: Config) -> list[int]:
    """Проверить открытые счета по истории Binance. → id оплаченных счетов."""
    now = int(time.time())
    for inv in db.open_invoices():
        if inv["status"] == "pending" and inv["expires_at"] < now:
            db.set_invoice_status(inv["id"], "expired")
    invoices = db.open_invoices()
    s = sale(db)
    if not invoices or not s.binance_ready:
        return []
    since_ms = (min(i["created_at"] for i in invoices) - 300) * 1000
    bn = client(db)
    deposits = await bn.deposits(since_ms) if any(i["method"] != "pay" for i in invoices) else []
    pays = await bn.pay_incoming(since_ms) if any(i["method"] == "pay" for i in invoices) else []
    paid = []
    for inv in invoices:
        amount = Decimal(inv["amount"])
        pool = pays if inv["method"] == "pay" else [d for d in deposits if d["network"] == inv["method"]]
        for tx in pool:
            if tx["amount"] == amount and tx["time"] >= (inv["created_at"] - 300) * 1000 \
                    and not db.txid_used(tx["txid"]):
                if await credit(bot, db, cfg, inv, tx["txid"]):
                    paid.append(inv["id"])
                break
    return paid


async def payments_loop(bot: Bot, db: DB, cfg: Config) -> None:
    """Каждые 30 секунд проверяет оплаты (только когда есть открытые счета)."""
    last_error_note = 0.0
    while True:
        try:
            await check_payments(bot, db, cfg)
        except asyncio.CancelledError:
            raise
        except BinanceError as e:
            log.warning("Проверка оплат: %s", e)
            if time.time() - last_error_note > 3600:   # не чаще раза в час
                last_error_note = time.time()
                await services.notify_admins(bot, cfg, f"⚠️ <b>Не удаётся проверить оплаты</b>\n{esc(str(e))}")
        except Exception:
            log.exception("Ошибка проверки оплат")
        await asyncio.sleep(30)
