"""Продажа ключей диллерам с проверкой оплаты по ID транзакции (TxID) через Binance.

Как это работает:
  1. Диллер выбирает количество ключей и способ оплаты (Binance Pay или USDT в нужной сети).
  2. Бот создаёт счёт с УНИКАЛЬНОЙ суммой (например 30.37 USDT).
  3. Диллер платит, жмёт «✅ Я оплатил» и присылает ID транзакции (TxID / Order ID).
  4. Бот ищет эту транзакцию в истории Binance владельца:
       • нашлась, зачислена, сеть и сумма совпадают → счёт оплачен, диллеру начисляется пакет;
       • не нашлась → «оплата не получена»; ещё не подтверждена сетью → «подождите»;
       • нашлась, но сумма/сеть другие → отправляется админу на ручную проверку.
     Один TxID засчитывается только один раз. Уникальная сумма не даёт «украсть» чужой TxID
     (транзакции в блокчейне видны всем, но сумма чужой оплаты не совпадёт с вашим счётом).
  5. Пакет: N ключей; все ключи из пакета отключатся через «срок пакета» дней от момента оплаты.
"""
from __future__ import annotations

import asyncio
import html
import logging
import random
import re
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
INVOICE_TTL = 24 * 60 * 60       # счёт ждёт оплату сутки
LATE_WINDOW = 3 * 24 * 60 * 60   # TxID по счёту принимается 3 суток с момента создания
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
    taken = {Decimal(i["amount"]) for i in db.open_invoices(LATE_WINDOW)}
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


# ---------------- проверка по TxID ----------------
@dataclass
class TxCheck:
    """Результат проверки TxID.
    status: ok | bad | not_found | used | pending | review"""
    status: str
    tx: Optional[dict] = None
    reason: str = ""          # для review: почему нужна ручная проверка


def norm_txid(text: str) -> str:
    """TxID для сравнения: из ссылки на обозреватель берётся хвост, без пробелов, регистра и 0x."""
    t = (text or "").strip()
    if "/" in t:
        t = t.split("?")[0].split("#")[0].rstrip("/").split("/")[-1]
    t = re.sub(r"\s+", "", t).lower()
    return t[2:] if t.startswith("0x") else t


def _matches(tx: dict, q: str) -> bool:
    for raw in tx["ids"]:
        n = norm_txid(raw)
        if n and (n == q or (len(q) >= 8 and n.endswith(q))):   # «Off-chain transfer 123…» → 123…
            return True
    return False


def can_confirm(inv) -> bool:
    return inv["status"] in ("pending", "expired") and inv["created_at"] > time.time() - LATE_WINDOW


async def verify_tx(db: DB, inv, raw: str) -> TxCheck:
    """Найти TxID в истории Binance владельца и сверить со счётом. Бросает BinanceError."""
    q = norm_txid(raw)
    if len(q) < 6 or len(q) > 200:
        return TxCheck("bad")
    since_ms = (inv["created_at"] - 600) * 1000
    bn = client(db)
    is_pay = inv["method"] == "pay"
    primary = await (bn.pay_incoming(since_ms) if is_pay else bn.deposits(since_ms))
    tx = next((t for t in primary if _matches(t, q)), None)
    other_method = False
    if tx is None:   # вдруг заплатил не тем способом (Pay вместо сети или наоборот)
        try:
            other = await (bn.deposits(since_ms) if is_pay else bn.pay_incoming(since_ms))
        except BinanceError:
            other = []
        tx = next((t for t in other if _matches(t, q)), None)
        other_method = tx is not None
    if tx is None:
        return TxCheck("not_found")
    if db.txid_used(tx["txid"]):
        return TxCheck("used", tx)
    if not tx["credited"]:
        if tx["status"] in (0, 8):     # ждёт подтверждений сети
            return TxCheck("pending", tx)
        return TxCheck("review", tx, f"статус пополнения в Binance: {tx['status']}")
    if other_method:
        return TxCheck("review", tx, f"оплачено через {method_name(tx['network'])}, "
                                     f"а счёт был на {method_name(inv['method'])}")
    if not is_pay and tx["network"] != inv["method"]:
        return TxCheck("review", tx, f"пришло в сети {network_name(tx['network'])}, "
                                     f"а счёт был на {network_name(inv['method'])}")
    expected = Decimal(inv["amount"])
    if tx["amount"].quantize(CENT, rounding=ROUND_DOWN) != expected:
        return TxCheck("review", tx, f"пришло {fmt(tx['amount'])} USDT, а по счёту {inv['amount']} USDT")
    return TxCheck("ok", tx)


def save_claim(db: DB, inv, tx: dict, reason: str) -> None:
    """Запомнить транзакцию, которую админ должен проверить вручную."""
    db.set_setting(f"claim_{inv['id']}", f"{tx['txid']}|{fmt(tx['amount'])}|{tx['network']}|{reason}")
    db.set_invoice_status(inv["id"], "review")


def claim(db: DB, iid: int) -> Optional[dict]:
    raw = db.get_setting(f"claim_{iid}")
    if not raw:
        return None
    txid, amount, network, reason = (raw.split("|", 3) + ["", "", ""])[:4]
    return {"txid": txid, "amount": amount, "network": network, "reason": reason}


async def payments_loop(bot: Bot, db: DB, cfg: Config) -> None:
    """Раз в 5 минут помечает просроченные счета (оплату проверяет диллер по TxID)."""
    while True:
        try:
            now = int(time.time())
            for inv in db.open_invoices():
                if inv["status"] == "pending" and inv["expires_at"] < now:
                    db.set_invoice_status(inv["id"], "expired")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка обработки счетов")
        await asyncio.sleep(300)
