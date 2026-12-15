"""Отправка ключей на email (Gmail и любой SMTP).

Для Gmail нужен «пароль приложения» (App Password), а не обычный пароль от почты:
Google-аккаунт → Безопасность → Двухэтапная аутентификация → Пароли приложений.
"""
from __future__ import annotations

import asyncio
import re
import smtplib
import ssl
from email.message import EmailMessage
from typing import Optional

from .db import DB

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class MailError(RuntimeError):
    pass


def configured(db: DB) -> bool:
    return bool(db.get_setting("smtp_user") and db.get_setting("smtp_pass"))


def _settings(db: DB) -> dict:
    return {"user": db.get_setting("smtp_user", ""), "password": db.get_setting("smtp_pass", ""),
            "host": db.get_setting("smtp_host", "smtp.gmail.com"), "port": int(db.get_setting("smtp_port", "587"))}


def _send(conf: dict, msg: Optional[EmailMessage]) -> None:
    """Подключиться к SMTP, войти и (если msg) отправить письмо. Выполняется в потоке."""
    try:
        context = ssl.create_default_context()
        if conf["port"] == 465:
            server = smtplib.SMTP_SSL(conf["host"], conf["port"], timeout=30, context=context)
        else:
            server = smtplib.SMTP(conf["host"], conf["port"], timeout=30)
            server.starttls(context=context)
        with server:
            server.login(conf["user"], conf["password"])
            if msg is not None:
                server.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        raise MailError("Почта не приняла логин/пароль. Для Gmail нужен «пароль приложения» (App Password), "
                        "а не обычный пароль") from e
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"Не удалось отправить письмо: {e}") from e


async def check_login(user: str, password: str, host: str = "smtp.gmail.com", port: int = 587) -> None:
    await asyncio.to_thread(_send, {"user": user, "password": password, "host": host, "port": port}, None)


async def send_key(db: DB, to: str, name: str, filename: Optional[str], value: bytes, title: str = "") -> None:
    """Письмо с ключом: файл во вложении (.ovpn) или текст ключа (vless://…) в письме."""
    if not configured(db):
        raise MailError("Почта не настроена: ⚙️ Настройки → 📧 Email")
    conf = _settings(db)
    msg = EmailMessage()
    msg["From"], msg["To"] = conf["user"], to
    msg["Subject"] = title or f"Ваш VPN-ключ {name}"
    body = [f"Здравствуйте! {title or 'Ваш VPN-ключ'}: {name}.", ""]
    if filename:
        body += ["Файл ключа — во вложении.", "",
                 "Как подключиться:",
                 "1. Установите приложение OpenVPN Connect (Android, iPhone, Windows, macOS).",
                 "2. Откройте вложенный файл и импортируйте его в OpenVPN Connect.",
                 "3. Нажмите Connect."]
    else:
        body += ["Ваш ключ:", "", value.decode(errors="replace")]
    msg.set_content("\n".join(body))
    if filename:
        msg.add_attachment(value, maintype="application", subtype="octet-stream", filename=filename)
    await asyncio.to_thread(_send, conf, msg)
