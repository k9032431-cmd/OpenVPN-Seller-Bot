"""Binance API (только чтение): проверка оплат диллеров.

Деньги идут напрямую на аккаунт Binance владельца:
  • Binance Pay — перевод на Binance ID владельца (история: /sapi/v1/pay/transactions);
  • USDT в любой сети (BEP20, TRC20, TON, Aptos…) — на адреса пополнения Binance владельца
    (история: /sapi/v1/capital/deposit/hisrec, адрес: /sapi/v1/capital/deposit/address).

Нужен API-ключ Binance с правом только «Enable Reading» — бот не может выводить деньги.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urlencode

import aiohttp

BASE = "https://api.binance.com"
COIN = "USDT"


class BinanceError(RuntimeError):
    pass


def _dec(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _human(code, msg: str) -> str:
    if code in (-2014, -2015, -1022):
        return ("Binance не принял API-ключ: проверьте ключ и секрет, право «Enable Reading» "
                "и ограничение по IP (IP сервера бота должен быть разрешён)")
    if code == -1021:
        return "Часы сервера бота сильно расходятся с Binance — включите синхронизацию времени (timedatectl)"
    return f"Binance: {msg or code}"


class Binance:
    def __init__(self, api_key: str, api_secret: str):
        self.key, self.secret = api_key, api_secret

    async def _get(self, path: str, params: Optional[dict] = None) -> dict | list:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        query = urlencode(params)
        signature = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = f"{BASE}{path}?{query}&signature={signature}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                async with session.get(url, headers={"X-MBX-APIKEY": self.key}) as resp:
                    if resp.status in (451, 403) and "binance" in str(resp.url):
                        body = await resp.text()
                        if resp.status == 451 or "restricted location" in body.lower():
                            raise BinanceError("Binance недоступен из страны, где стоит сервер бота (например, США). "
                                               "Поставьте бота на сервер в другой стране (Германия, Нидерланды и т.п.)")
                    data = await resp.json(content_type=None)
                    if resp.status != 200:
                        err = data if isinstance(data, dict) else {}
                        raise BinanceError(_human(err.get("code"), err.get("msg", str(resp.status))))
                    return data
        except aiohttp.ClientError as e:
            raise BinanceError(f"Нет связи с Binance: {e}") from e
        except TimeoutError as e:
            raise BinanceError("Binance не ответил вовремя") from e

    async def usdt_networks(self) -> list[dict]:
        """Сети, в которых можно пополнить USDT: [{network: 'BSC', name: 'BNB Smart Chain (BEP20)'}…]."""
        data = await self._get("/sapi/v1/capital/config/getall")
        for coin in data:
            if coin.get("coin") == COIN:
                return [{"network": n["network"], "name": n.get("name") or n["network"]}
                        for n in coin.get("networkList", []) if n.get("depositEnable")]
        return []

    async def deposit_address(self, network: str) -> tuple[str, Optional[str]]:
        """Адрес пополнения USDT в сети network и memo/tag (для TON и т.п.)."""
        data = await self._get("/sapi/v1/capital/deposit/address", {"coin": COIN, "network": network})
        return data["address"], (data.get("tag") or None)

    async def deposits(self, since_ms: int) -> list[dict]:
        """Пополнения USDT (все статусы): [{txid, amount, network, time, status, credited}]."""
        data = await self._get("/sapi/v1/capital/deposit/hisrec", {"coin": COIN, "startTime": since_ms})
        result = []
        for d in data:
            status = int(d.get("status", 0))
            result.append({"txid": str(d.get("txId") or d.get("id")), "ids": [str(d.get("txId") or "")],
                           "amount": _dec(d.get("amount")), "network": d.get("network"),
                           "time": int(d.get("insertTime", 0)), "status": status,
                           "credited": status in (1, 6)})   # 1 — зачислено, 6 — зачислено, вывод позже
        return result

    async def pay_incoming(self, since_ms: int) -> list[dict]:
        """Входящие переводы Binance Pay в USDT: [{txid, ids, amount, time, credited}]."""
        data = await self._get("/sapi/v1/pay/transactions", {"startTime": since_ms, "limit": 100})
        rows = data.get("data", []) if isinstance(data, dict) else []
        result = []
        for t in rows:
            amount = _dec(t.get("amount"))
            if t.get("currency") == COIN and amount > 0:
                ids = [str(t.get(k)) for k in ("transactionId", "orderId", "prepayId") if t.get(k)]
                result.append({"txid": "pay:" + str(t.get("transactionId")), "ids": ids, "amount": amount,
                               "network": "pay", "time": int(t.get("transactionTime", 0)), "status": 1,
                               "credited": True})
        return result
