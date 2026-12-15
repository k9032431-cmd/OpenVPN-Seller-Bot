"""SQLite-хранилище: скрипты, серверы и ключи клиентов."""
from __future__ import annotations

import secrets
import sqlite3
import time
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS servers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    kind       TEXT    NOT NULL DEFAULT 'ssh',   -- ssh | local (бот стоит на этом сервере)
    host       TEXT    NOT NULL,                 -- IP или домен для SSH
    port       INTEGER NOT NULL DEFAULT 22,
    user       TEXT    NOT NULL DEFAULT 'root',
    host_key   TEXT,                             -- ключ SSH-сервера (защита от подмены)
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS clients (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id    INTEGER,
    name         TEXT    NOT NULL,               -- название ключа ({name} в шагах)
    tg_id        INTEGER,                        -- Telegram ID владельца ключа
    tg_username  TEXT,
    invite_token TEXT    UNIQUE,                 -- токен из ссылки t.me/bot?start=...
    note         TEXT,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER,                        -- NULL = бессрочно
    status       TEXT    NOT NULL DEFAULT 'active',   -- active | revoked
    warned       INTEGER NOT NULL DEFAULT 0,
    UNIQUE(server_id, name)
);
CREATE INDEX IF NOT EXISTS idx_clients_tg ON clients(tg_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS scripts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    filename      TEXT,                          -- файл, загружаемый в ~/vpnbot
    content       BLOB,
    source_url    TEXT,
    install_steps TEXT NOT NULL DEFAULT '',      -- строки, которые «печатаются» в терминал
    check_cmd     TEXT NOT NULL DEFAULT '',      -- успешна → установка уже есть
    key_steps     TEXT NOT NULL DEFAULT '',
    result_type   TEXT NOT NULL DEFAULT 'file',  -- file | output
    result_path   TEXT NOT NULL DEFAULT '',      -- напр. /root/{name}.ovpn
    key_regex     TEXT NOT NULL DEFAULT '',
    delete_steps  TEXT NOT NULL DEFAULT '',
    ip_steps      TEXT NOT NULL DEFAULT '',      -- команды при смене IP сервера
    enabled       INTEGER NOT NULL DEFAULT 1,
    version       INTEGER NOT NULL DEFAULT 1,
    created_at    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dealers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT    NOT NULL,
    tg_id        INTEGER UNIQUE,                 -- заполняется, когда диллер откроет ссылку
    tg_username  TEXT,
    invite_token TEXT    UNIQUE,
    active       INTEGER NOT NULL DEFAULT 1,     -- 0 = заблокирован
    created_at   INTEGER NOT NULL,
    key_limit    INTEGER                         -- макс. активных ключей; NULL = без лимита
);
CREATE TABLE IF NOT EXISTS purchases (       -- пакеты ключей диллера (оплаченные или подаренные)
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    dealer_id  INTEGER NOT NULL,
    qty        INTEGER NOT NULL,                -- сколько ключей можно создать
    used       INTEGER NOT NULL DEFAULT 0,
    amount     TEXT,                            -- сколько заплатил (USDT)
    method     TEXT,                            -- pay | сеть (BSC, TRX…) | gift
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL                 -- ключи пакета отключатся в это время
);
CREATE TABLE IF NOT EXISTS invoices (        -- счета на оплату
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dealer_id   INTEGER NOT NULL,
    qty         INTEGER NOT NULL,
    amount      TEXT    NOT NULL,               -- сумма к оплате (цена × количество)
    method      TEXT    NOT NULL,               -- pay | сеть Binance (BSC, TRX, TON…)
    address     TEXT,
    memo        TEXT,
    status      TEXT    NOT NULL DEFAULT 'pending',   -- pending | expired | review | paid | cancelled
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    paid_at     INTEGER,
    txid        TEXT,
    purchase_id INTEGER
);
CREATE TABLE IF NOT EXISTS server_scripts (
    server_id INTEGER NOT NULL,
    script_id INTEGER NOT NULL,
    version   INTEGER NOT NULL,
    PRIMARY KEY (server_id, script_id)
);
"""

# dealer_id: кто создал ключ (NULL — главный админ)
CLIENT_COLUMNS = {"script_id": "INTEGER", "value": "BLOB", "filename": "TEXT", "dealer_id": "INTEGER",
                  "email": "TEXT", "purchase_id": "INTEGER"}
SCRIPT_FIELDS = {"name", "filename", "content", "source_url", "install_steps", "check_cmd", "key_steps",
                 "result_type", "result_path", "key_regex", "delete_steps", "ip_steps", "enabled"}
# изменение этих полей требует повторной установки на серверах
REINSTALL_FIELDS = {"filename", "content", "install_steps", "check_cmd"}

DAY = 86400


def new_token() -> str:
    return secrets.token_urlsafe(16)


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._migrate()
        with self.conn:
            self.conn.executescript(SCHEMA)
            have = {r[1] for r in self.conn.execute("PRAGMA table_info(clients)")}
            for col, typ in CLIENT_COLUMNS.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE clients ADD COLUMN {col} {typ}")
            if "key_limit" not in {r[1] for r in self.conn.execute("PRAGMA table_info(dealers)")}:
                self.conn.execute("ALTER TABLE dealers ADD COLUMN key_limit INTEGER")

    def _migrate(self) -> None:
        """Старая версия базы (без серверов) → новая."""
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(clients)")]
        if cols and "server_id" not in cols:
            with self.conn:
                self.conn.execute("ALTER TABLE clients RENAME TO clients_old")
                self.conn.executescript(SCHEMA)
                self.conn.execute(
                    "INSERT INTO clients(name, tg_id, tg_username, invite_token, note, created_at,"
                    " expires_at, status, warned) SELECT name, tg_id, tg_username, invite_token,"
                    " note, created_at, expires_at, status, warned FROM clients_old")
                self.conn.execute("DROP TABLE clients_old")

    # ---------- серверы ----------
    def add_server(self, name: str, kind: str, host: str, port: int = 22, user: str = "root",
                   host_key: Optional[str] = None) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO servers(name, kind, host, port, user, host_key, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (name, kind, host, port, user, host_key, int(time.time())))
        return cur.lastrowid

    def server(self, sid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()

    def servers(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM servers ORDER BY id").fetchall()

    def set_server_host(self, sid: int, host: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE servers SET host=? WHERE id=?", (host, sid))

    def set_server_access(self, sid: int, host: str, host_key: Optional[str]) -> None:
        with self.conn:
            self.conn.execute("UPDATE servers SET host=?, host_key=? WHERE id=?", (host, host_key, sid))

    def rename_server(self, sid: int, name: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE servers SET name=? WHERE id=?", (name, sid))

    def reset_installed(self, sid: int) -> None:
        """Сервер заменён новым — скрипты нужно ставить заново."""
        with self.conn:
            self.conn.execute("DELETE FROM server_scripts WHERE server_id=?", (sid,))

    def delete_server(self, sid: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM clients WHERE server_id=?", (sid,))
            self.conn.execute("DELETE FROM server_scripts WHERE server_id=?", (sid,))
            self.conn.execute("DELETE FROM servers WHERE id=?", (sid,))

    def count_active(self, sid: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM clients WHERE server_id=? AND status='active'", (sid,)).fetchone()[0]

    # ---------- ключи ----------
    def get(self, cid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM clients WHERE id=?", (cid,)).fetchone()

    def get_by_name(self, sid: int, name: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM clients WHERE server_id=? AND name=?", (sid, name)).fetchone()

    def get_by_token(self, token: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM clients WHERE invite_token=?", (token,)).fetchone()

    def add_client(self, sid: int, script_id: int, name: str, value: bytes, filename: Optional[str],
                   days: int = 0, note: Optional[str] = None, dealer_id: Optional[int] = None) -> int:
        now = int(time.time())
        expires = now + days * DAY if days > 0 else None
        with self.conn:
            self.conn.execute(
                "DELETE FROM clients WHERE server_id=? AND name=? AND status='revoked'", (sid, name))
            cur = self.conn.execute(
                "INSERT INTO clients(server_id, script_id, name, value, filename, invite_token, note,"
                " created_at, expires_at, dealer_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sid, script_id, name, value, filename, new_token(), note, now, expires, dealer_id))
        return cur.lastrowid

    def name_taken(self, sid: int, name: str) -> bool:
        return self.conn.execute("SELECT 1 FROM clients WHERE server_id=? AND name=?",
                                 (sid, name)).fetchone() is not None

    def move_client(self, cid: int, sid: int, name: str, value: bytes, filename: Optional[str]) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET server_id=?, name=?, value=?, filename=? WHERE id=?",
                              (sid, name, value, filename, cid))

    def set_value(self, cid: int, value: bytes) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET value=? WHERE id=?", (value, cid))

    def server_clients(self, sid: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM clients WHERE server_id=?", (sid,)).fetchall()

    def bind(self, cid: int, tg_id: int, username: Optional[str]) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET tg_id=?, tg_username=? WHERE id=?",
                              (tg_id, username, cid))

    def reset_invite(self, cid: int) -> str:
        token = new_token()
        with self.conn:
            self.conn.execute(
                "UPDATE clients SET invite_token=?, tg_id=NULL, tg_username=NULL WHERE id=?",
                (token, cid))
        return token

    def set_status(self, cid: int, status: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET status=? WHERE id=?", (status, cid))

    def extend(self, cid: int, days: int) -> Optional[int]:
        row = self.get(cid)
        if row is None:
            return None
        new_exp = None if days <= 0 else max(int(time.time()), row["expires_at"] or 0) + days * DAY
        with self.conn:
            self.conn.execute("UPDATE clients SET expires_at=?, warned=0 WHERE id=?", (new_exp, cid))
        return new_exp

    def mark_warned(self, cid: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET warned=1 WHERE id=?", (cid,))

    def list_all(self, dealer_id: Optional[int] = None) -> list[sqlite3.Row]:
        """Все ключи (dealer_id=None) или только ключи одного диллера."""
        if dealer_id is None:
            return self.conn.execute("SELECT * FROM clients ORDER BY status, server_id, created_at").fetchall()
        return self.conn.execute("SELECT * FROM clients WHERE dealer_id=? ORDER BY status, server_id, created_at",
                                 (dealer_id,)).fetchall()

    def active(self, sid: Optional[int] = None) -> list[sqlite3.Row]:
        if sid is None:
            return self.conn.execute("SELECT * FROM clients WHERE status='active'").fetchall()
        return self.conn.execute(
            "SELECT * FROM clients WHERE status='active' AND server_id=?", (sid,)).fetchall()

    def active_bound(self, sid: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM clients WHERE status='active' AND tg_id IS NOT NULL AND server_id=?",
            (sid,)).fetchall()

    def clients_of(self, tg_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM clients WHERE tg_id=? AND status='active' ORDER BY created_at",
            (tg_id,)).fetchall()

    def user_ids(self) -> list[int]:
        rows = self.conn.execute(
            "SELECT DISTINCT tg_id FROM clients WHERE status='active' AND tg_id IS NOT NULL").fetchall()
        return [r[0] for r in rows]

    def expired(self, now: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM clients WHERE status='active' AND expires_at IS NOT NULL AND expires_at<=?",
            (now,)).fetchall()

    def expiring(self, until: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM clients WHERE status='active' AND warned=0"
            " AND expires_at IS NOT NULL AND expires_at<=?", (until,)).fetchall()

    # ---------- скрипты ----------
    def add_script(self, **fields) -> int:
        fields = {k: v for k, v in fields.items() if k in SCRIPT_FIELDS}
        cols = ", ".join(fields) + ", created_at"
        marks = ", ".join("?" * len(fields)) + ", ?"
        with self.conn:
            cur = self.conn.execute(f"INSERT INTO scripts ({cols}) VALUES ({marks})",
                                    (*fields.values(), int(time.time())))
        return cur.lastrowid

    def script(self, script_id) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM scripts WHERE id=?", (script_id,)).fetchone()

    def scripts(self, only_enabled: bool = False) -> list[sqlite3.Row]:
        where = "WHERE enabled=1" if only_enabled else ""
        return self.conn.execute(f"SELECT * FROM scripts {where} ORDER BY id").fetchall()

    def update_script(self, script_id: int, **fields) -> None:
        fields = {k: v for k, v in fields.items() if k in SCRIPT_FIELDS}
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        if REINSTALL_FIELDS & fields.keys():
            sets += ", version=version+1"
        with self.conn:
            self.conn.execute(f"UPDATE scripts SET {sets} WHERE id=?", (*fields.values(), script_id))

    def bump_script(self, script_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE scripts SET version=version+1 WHERE id=?", (script_id,))

    def delete_script(self, script_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM server_scripts WHERE script_id=?", (script_id,))
            self.conn.execute("UPDATE clients SET script_id=NULL WHERE script_id=?", (script_id,))
            self.conn.execute("DELETE FROM scripts WHERE id=?", (script_id,))

    def installed_version(self, sid: int, script_id: int) -> Optional[int]:
        row = self.conn.execute("SELECT version FROM server_scripts WHERE server_id=? AND script_id=?",
                                (sid, script_id)).fetchone()
        return row[0] if row else None

    def set_installed(self, sid: int, script_id: int, version: int) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO server_scripts(server_id, script_id, version) VALUES (?,?,?)"
                " ON CONFLICT(server_id, script_id) DO UPDATE SET version=excluded.version",
                (sid, script_id, version))

    def installed_scripts(self, sid: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT sc.* FROM scripts sc JOIN server_scripts ss ON ss.script_id=sc.id WHERE ss.server_id=?",
            (sid,)).fetchall()

    def script_servers(self, script_id: int, version: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM server_scripts WHERE script_id=? AND version=?",
                                 (script_id, version)).fetchone()[0]

    # ---------- диллеры ----------
    def add_dealer(self, name: str) -> int:
        with self.conn:
            cur = self.conn.execute("INSERT INTO dealers(name, invite_token, created_at) VALUES (?,?,?)",
                                    (name, "dl_" + new_token(), int(time.time())))
        return cur.lastrowid

    def dealer(self, did) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM dealers WHERE id=?", (did,)).fetchone() if did else None

    def dealer_by_tg(self, tg_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM dealers WHERE tg_id=?", (tg_id,)).fetchone()

    def dealer_by_token(self, token: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM dealers WHERE invite_token=?", (token,)).fetchone()

    def dealers(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM dealers ORDER BY id").fetchall()

    def bind_dealer(self, did: int, tg_id: int, username: Optional[str]) -> None:
        with self.conn:
            self.conn.execute("UPDATE dealers SET tg_id=NULL, tg_username=NULL WHERE tg_id=? AND id<>?", (tg_id, did))
            self.conn.execute("UPDATE dealers SET tg_id=?, tg_username=? WHERE id=?", (tg_id, username, did))

    def reset_dealer_invite(self, did: int) -> str:
        token = "dl_" + new_token()
        with self.conn:
            self.conn.execute("UPDATE dealers SET invite_token=?, tg_id=NULL, tg_username=NULL WHERE id=?",
                              (token, did))
        return token

    def set_dealer_active(self, did: int, active: bool) -> None:
        with self.conn:
            self.conn.execute("UPDATE dealers SET active=? WHERE id=?", (1 if active else 0, did))

    def delete_dealer(self, did: int) -> None:
        """Ключи диллера остаются и переходят главному админу."""
        with self.conn:
            self.conn.execute("UPDATE clients SET dealer_id=NULL WHERE dealer_id=?", (did,))
            self.conn.execute("DELETE FROM dealers WHERE id=?", (did,))

    def dealer_counts(self, did: int) -> tuple[int, int]:
        """(активных ключей, всего ключей)."""
        row = self.conn.execute(
            "SELECT SUM(status='active'), COUNT(*) FROM clients WHERE dealer_id=?", (did,)).fetchone()
        return row[0] or 0, row[1] or 0

    def set_dealer_limit(self, did: int, limit: Optional[int]) -> None:
        """limit=None — без лимита."""
        with self.conn:
            self.conn.execute("UPDATE dealers SET key_limit=? WHERE id=?", (limit, did))

    def dealer_slots_left(self, did: int) -> Optional[int]:
        """Сколько ещё активных ключей может создать диллер (None — без лимита)."""
        d = self.dealer(did)
        if d is None or d["key_limit"] is None:
            return None
        active, _ = self.dealer_counts(did)
        return max(0, d["key_limit"] - active)

    def delete_client(self, cid: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM clients WHERE id=?", (cid,))

    def delete_revoked(self, dealer_id: Optional[int] = None) -> int:
        """Удаляет отключённые ключи (все или одного диллера). → сколько удалено."""
        with self.conn:
            if dealer_id is None:
                cur = self.conn.execute("DELETE FROM clients WHERE status='revoked'")
            else:
                cur = self.conn.execute("DELETE FROM clients WHERE status='revoked' AND dealer_id=?", (dealer_id,))
        return cur.rowcount

    # ---------- пользователи (клиенты, открывшие ссылку) ----------
    def users(self, dealer_id: Optional[int] = None) -> list[sqlite3.Row]:
        """Telegram-пользователи с ключами: tg_id, username, keys, active. dealer_id — только клиенты диллера."""
        where, args = ("AND dealer_id=?", (dealer_id,)) if dealer_id is not None else ("", ())
        return self.conn.execute(
            "SELECT tg_id, MAX(tg_username) AS username, COUNT(*) AS keys, SUM(status='active') AS active,"
            " MAX(created_at) AS last FROM clients WHERE tg_id IS NOT NULL " + where +
            " GROUP BY tg_id ORDER BY last DESC", args).fetchall()

    def user_keys(self, tg_id: int, dealer_id: Optional[int] = None) -> list[sqlite3.Row]:
        if dealer_id is None:
            return self.conn.execute("SELECT * FROM clients WHERE tg_id=? ORDER BY status, created_at",
                                     (tg_id,)).fetchall()
        return self.conn.execute("SELECT * FROM clients WHERE tg_id=? AND dealer_id=? ORDER BY status, created_at",
                                 (tg_id, dealer_id)).fetchall()

    def reactivate(self, cid: int, name: str, value: bytes, filename: Optional[str], days: int) -> None:
        """Возобновить отключённый ключ: новый файл, новый срок, привязка к клиенту/диллеру сохраняется."""
        expires = int(time.time()) + days * DAY if days > 0 else None
        with self.conn:
            self.conn.execute("UPDATE clients SET name=?, value=?, filename=?, status='active', expires_at=?, warned=0"
                              " WHERE id=?", (name, value, filename, expires, cid))

    def set_expiry(self, cid: int, expires_at: Optional[int]) -> None:
        """Точная дата окончания (None — бессрочно)."""
        with self.conn:
            self.conn.execute("UPDATE clients SET expires_at=?, warned=0 WHERE id=?", (expires_at, cid))

    # ---------- email ключа ----------
    def set_email(self, cid: int, email: Optional[str]) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET email=? WHERE id=?", (email, cid))

    def set_purchase(self, cid: int, purchase_id: Optional[int]) -> None:
        with self.conn:
            self.conn.execute("UPDATE clients SET purchase_id=? WHERE id=?", (purchase_id, cid))

    # ---------- пакеты ключей диллера ----------
    def add_purchase(self, dealer_id: int, qty: int, days: int, amount: Optional[str], method: str) -> int:
        now = int(time.time())
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO purchases(dealer_id, qty, amount, method, created_at, expires_at) VALUES (?,?,?,?,?,?)",
                (dealer_id, qty, amount, method, now, now + days * DAY))
        return cur.lastrowid

    def purchase(self, pid) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM purchases WHERE id=?", (pid,)).fetchone() if pid else None

    def active_purchases(self, dealer_id: int) -> list[sqlite3.Row]:
        """Пакеты, где ещё остались ключи и срок не истёк (сначала те, что раньше кончаются)."""
        return self.conn.execute(
            "SELECT * FROM purchases WHERE dealer_id=? AND used<qty AND expires_at>? ORDER BY expires_at",
            (dealer_id, int(time.time()))).fetchall()

    def credits_left(self, dealer_id: int) -> int:
        return sum(p["qty"] - p["used"] for p in self.active_purchases(dealer_id))

    def take_credit(self, dealer_id: int) -> Optional[sqlite3.Row]:
        """Списать 1 ключ из пакета, который кончается раньше всех. → пакет или None."""
        with self.conn:
            for p in self.active_purchases(dealer_id):
                cur = self.conn.execute("UPDATE purchases SET used=used+1 WHERE id=? AND used<qty", (p["id"],))
                if cur.rowcount:
                    return self.purchase(p["id"])
        return None

    def purchases_of(self, dealer_id: int, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM purchases WHERE dealer_id=? ORDER BY id DESC LIMIT ?",
                                 (dealer_id, limit)).fetchall()

    # ---------- счета на оплату ----------
    def add_invoice(self, dealer_id: int, qty: int, amount: str, method: str, address: Optional[str],
                    memo: Optional[str], ttl: int) -> int:
        now = int(time.time())
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO invoices(dealer_id, qty, amount, method, address, memo, created_at, expires_at)"
                " VALUES (?,?,?,?,?,?,?,?)", (dealer_id, qty, amount, method, address, memo, now, now + ttl))
        return cur.lastrowid

    def invoice(self, iid) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()

    def open_invoices(self, late_window: int = 86400) -> list[sqlite3.Row]:
        """Ждут оплаты / на проверке + просроченные за late_window (вдруг оплатили с опозданием)."""
        return self.conn.execute(
            "SELECT * FROM invoices WHERE status IN ('pending','review') OR (status='expired' AND created_at>?)"
            " ORDER BY id",
            (int(time.time()) - late_window,)).fetchall()

    def set_invoice_status(self, iid: int, status: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE invoices SET status=? WHERE id=?", (status, iid))

    def mark_invoice_paid(self, iid: int, txid: str, purchase_id: int) -> bool:
        """→ False, если счёт уже оплачен (защита от двойного зачисления)."""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE invoices SET status='paid', paid_at=?, txid=?, purchase_id=? WHERE id=? AND status<>'paid'",
                (int(time.time()), txid, purchase_id, iid))
        return cur.rowcount == 1

    def txid_used(self, txid: str) -> bool:
        return self.conn.execute("SELECT 1 FROM invoices WHERE txid=?", (txid,)).fetchone() is not None

    def paid_invoices(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM invoices WHERE status='paid' ORDER BY paid_at DESC LIMIT ?",
                                 (limit,)).fetchall()

    # ---------- настройки (ключ → значение) ----------
    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO settings(key, value) VALUES(?,?)"
                              " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
