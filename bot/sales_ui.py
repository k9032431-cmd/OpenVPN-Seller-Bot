"""Продажи диллерам (Binance), почта и отправка ключей на email.

Админ: 💰 Продажи (цена, срок пакета, Binance API, Binance Pay ID, сети USDT, история оплат),
       ⚙️ Настройки (Gmail для отправки ключей), 🎁 выдать пакет ключей диллеру.
Диллер: 💳 Купить ключи → количество → способ оплаты → счёт → «✅ Я оплатил» → TxID → проверка в Binance.
Все: 📧 отправить ключ на email клиента.
"""
from __future__ import annotations

import html
import time
from decimal import Decimal, InvalidOperation

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import mailer, payments, services
from .binance import BinanceError
from .config import Config
from .db import DB
from .handlers import Staff, can_manage, dealer_screen, key_screen, resolve_scope
from .ui import fields, ikb, nav, pairs, screen, show

esc = html.escape
DEFAULT_NETWORKS = ("BSC", "TRX", "TON", "APT")


class SaleEdit(StatesGroup):
    value = State()


class BinanceKeys(StatesGroup):
    key = State()
    secret = State()


class Gift(StatesGroup):
    qty = State()


class Buy(StatesGroup):
    qty = State()
    txid = State()


class KeyEmail(StatesGroup):
    value = State()


class MailSetup(StatesGroup):
    user = State()
    password = State()


# ======================= экраны =======================
def sales_screen(db: DB, top: str = ""):
    s = payments.sale(db)
    nets = ", ".join(payments.network_name(n) for n in s.networks) or "—"
    info = fields(("Статус", "✅ Включены" if s.enabled else "⏸ Выключены"),
                  ("Цена за ключ", f"{s.price} USDT"),
                  ("Срок пакета", f"{s.days} дн. с момента оплаты"),
                  ("Минимальная покупка", f"{s.min_qty} шт."),
                  ("Binance API", "✅ подключён" if s.binance_ready else "⚠️ не задан"),
                  ("Binance Pay ID", s.pay_id or "—"),
                  ("Сети USDT", nets))
    about = ("Когда продажи включены, диллер создаёт ключи только из оплаченных пакетов: "
             "купил 15 ключей — может создать 15, и все они отключатся через срок пакета.")
    kb = ikb([("⏸ Выключить продажи", "sl_tog") if s.enabled else ("✅ Включить продажи", "sl_tog")],
             [("💲 Цена за ключ", "sl_e:price"), ("📅 Срок пакета", "sl_e:days")],
             [("🔢 Мин. покупка", "sl_e:min"), ("🆔 Binance Pay ID", "sl_e:pay")],
             [("🔑 Binance API", "sl_api"), ("🌐 Сети USDT", "sl_nw")],
             [("🔌 Проверить Binance", "sl_test"), ("🧾 Оплаты", "sl_hist")],
             nav())
    return screen("💰 Продажи ключей диллерам", top, info, about,
                  hint="Деньги приходят прямо на ваш Binance: по Binance ID или на ваши адреса пополнения USDT"), kb


def settings_screen(db: DB, top: str = ""):
    user = db.get_setting("smtp_user")
    info = fields(("📧 Почта для ключей", esc(user) if mailer.configured(db) else "не настроена"))
    rows = [[("📧 Настроить Gmail", "ms_set")]]
    if mailer.configured(db):
        rows.append([("✉️ Тестовое письмо", "ms_test"), ("🗑 Отключить почту", "ms_off")])
    rows.append(nav())
    return screen("⚙️ Настройки", top, info,
                  "С почтой в карточке ключа появится «📧 Отправить на email», а при смене IP сервера "
                  "клиенты с email получат новый файл и на почту."), ikb(*rows)


def buy_screen(db: DB, dealer, top: str = "", error: str = ""):
    s = payments.sale(db)
    options = [q for q in (5, 10, 15, 30, 50) if q >= s.min_qty] or [s.min_qty]
    rows = pairs([(f"{q} шт · {payments.fmt(s.price * q)} USDT", f"byq:{q}") for q in options])
    rows += [[("✏️ Своё количество", "byq:own")], nav()]
    info = fields(("Цена", f"{s.price} USDT за ключ"), ("Срок", f"{s.days} дн. с момента оплаты"),
                  ("Сейчас можно создать", db.credits_left(dealer["id"])))
    return screen("💳 Купить ключи", top, info, "Сколько ключей купить?", f"⚠️ {error}" if error else None,
                  hint=f"Минимум {s.min_qty} шт. После оплаты пришлите боту ID транзакции — ключи начислятся сразу"), ikb(*rows)


def methods_screen(db: DB, qty: int):
    s = payments.sale(db)
    rows = []
    if s.pay_id:
        rows.append([("🟡 Binance Pay (по Binance ID)", f"bym:{qty}:pay")])
    rows += pairs([(f"USDT {payments.network_name(n)}", f"bym:{qty}:{n}") for n in s.networks])
    rows.append(nav("buy"))
    return screen("💳 Способ оплаты", fields(("Ключей", qty), ("Сумма", f"≈ {payments.fmt(s.price * qty)} USDT")),
                  "Как будете платить?" if len(rows) > 1 else "Способы оплаты пока не настроены."), ikb(*rows)


TXID_HELP = {
    "pay": "Binance → Pay → История → ваш перевод → <b>Order ID / ID транзакции</b>",
    "chain": "Биржа/кошелёк → История выводов → ваш перевод → <b>TxID</b> (хеш транзакции). "
             "Можно прислать ссылку на транзакцию в обозревателе блокчейна.",
}


def txid_help(method: str) -> str:
    return TXID_HELP["pay" if method == "pay" else "chain"]


def invoice_screen(db: DB, inv, top: str = ""):
    s = payments.sale(db)
    lines = [fields(("Ключей", inv["qty"]), ("Срок", f"{s.days} дн. с момента оплаты"))]
    amount = f"<b>Сумма к оплате:</b> <code>{inv['amount']}</code> USDT"
    if inv["method"] == "pay":
        how = (f"{amount}\n<b>Binance Pay</b> → Отправить → по Binance ID\n"
               f"Binance ID: <code>{esc(s.pay_id)}</code>")
    else:
        how = (f"{amount}\n<b>Сеть:</b> {esc(payments.network_name(inv['method']))}\n"
               f"<b>Адрес:</b> <code>{esc(inv['address'] or '')}</code>")
        if inv["memo"]:
            how += f"\n⚠️ <b>MEMO / Tag:</b> <code>{esc(inv['memo'])}</code> — обязательно укажите, иначе деньги не дойдут"
    lines.append(how)
    exchange = "" if inv["method"] == "pay" else (" Если переводите с биржи, на адрес должна прийти ровно "
                                                   "эта сумма (комиссию сети добавьте сверху).")
    lines.append(f"⚠️ Отправьте <b>ровно</b> эту сумму.{exchange}\n"
                 "После оплаты нажмите <b>«✅ Я оплатил»</b> и пришлите ID транзакции.")
    status = {"pending": f"⏳ Ждём оплату до {services.fmt_date(inv['expires_at'])[:16]}",
              "expired": "⌛ Время вышло. Если уже оплатили — нажмите «✅ Я оплатил» и пришлите TxID",
              "review": "🕵️ Оплата на проверке у администратора — вы получите сообщение",
              "paid": "✅ Оплачен — ключи начислены",
              "cancelled": "✖️ Отменён"}[inv["status"]]
    lines.append(f"<b>Статус:</b> {status}")
    rows = []
    if payments.can_confirm(inv):
        rows.append([("✅ Я оплатил — ввести TxID", f"byp:{inv['id']}")])
    if inv["status"] == "pending":
        rows.append([("✖️ Отменить счёт", f"byx:{inv['id']}")])
    rows.append(nav())
    return screen(f"🧾 Счёт №{inv['id']}", top, *lines), ikb(*rows)


def parse_amount(text: str) -> Decimal | None:
    try:
        v = Decimal((text or "").strip().replace(",", "."))
        return v if 0 < v <= 100000 else None
    except InvalidOperation:
        return None


# ======================= роутер =======================
def build_sales_router(cfg: Config) -> Router:
    r = Router(name="sales")
    r.message.filter(Staff(cfg))
    r.callback_query.filter(Staff(cfg))

    async def admin_only(cb: CallbackQuery, role: str) -> bool:
        if role != "admin":
            await cb.answer("Только для администратора", show_alert=True)
            return False
        return True

    # ---------------- 💰 Продажи (админ) ----------------
    @r.callback_query(F.data == "sales")
    async def cb_sales(cb: CallbackQuery, state: FSMContext, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        await state.clear()
        await cb.answer()
        await show(cb, *sales_screen(db))

    @r.callback_query(F.data == "sl_tog")
    async def cb_toggle(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        s = payments.sale(db)
        if not s.enabled:
            missing = []
            if not s.binance_ready:
                missing.append("Binance API")
            if not s.methods:
                missing.append("Binance Pay ID или сети USDT")
            if missing:
                return await cb.answer("Сначала задайте: " + ", ".join(missing), show_alert=True)
        db.set_setting("sale_enabled", "0" if s.enabled else "1")
        await cb.answer("Готово")
        await show(cb, *sales_screen(db, top="⏸ Продажи выключены" if s.enabled else
                                     "✅ Продажи включены — диллеры создают ключи из оплаченных пакетов"))

    EDITS = {
        "price": ("💲 Цена за ключ", "Напишите цену одного ключа в USDT, например <code>2</code> или <code>1.5</code>"),
        "days": ("📅 Срок пакета", "Сколько дней действуют ключи пакета с момента оплаты? Например <code>30</code>"),
        "min": ("🔢 Минимальная покупка", "Сколько ключей минимум можно купить за раз? Например <code>5</code>"),
        "pay": ("🆔 Binance Pay ID", "Напишите ваш <b>Binance ID</b> (Binance → Профиль → цифры под именем, "
                                    "или Pay → Получить). Чтобы убрать Binance Pay — напишите <code>-</code>"),
    }

    @r.callback_query(F.data.startswith("sl_e:"))
    async def cb_edit(cb: CallbackQuery, state: FSMContext, role: str):
        if not await admin_only(cb, role):
            return
        field = cb.data[5:]
        await cb.answer()
        await state.set_state(SaleEdit.value)
        await state.update_data(field=field)
        title, question = EDITS[field]
        await show(cb, screen(title, question), ikb(nav("sales")))

    @r.message(SaleEdit.value, F.text)
    async def edit_value(m: Message, state: FSMContext, db: DB):
        field = (await state.get_data())["field"]
        text = m.text.strip()
        title, question = EDITS[field]
        error = ""
        if field == "price":
            v = parse_amount(text)
            error = "" if v else "Напишите число больше нуля, например 2"
            value = str(v)
        elif field in ("days", "min"):
            ok = text.isdigit() and 1 <= int(text) <= (3650 if field == "days" else 1000)
            error = "" if ok else "Напишите целое число, например 30"
            value = text
        else:
            ok = text == "-" or (text.isdigit() and 5 <= len(text) <= 15)
            error = "" if ok else "Binance ID — это только цифры, например 123456789"
            value = "" if text == "-" else text
        if error:
            return await show(m, screen(title, question, f"⚠️ {error}"), ikb(nav("sales")))
        key = {"price": "sale_price", "days": "sale_days", "min": "sale_min_qty", "pay": "binance_pay_id"}[field]
        db.set_setting(key, value)
        await state.clear()
        await show(m, *sales_screen(db, top=f"✅ Сохранено: {title}"))

    # ---- Binance API ----
    API_HELP = ("<b>Как получить ключ:</b> Binance → Профиль → <b>Управление API</b> → Создать API → "
                "«Системный» → включите <b>только «Enable Reading»</b> (чтение). "
                "Вывод средств НЕ включайте — боту он не нужен.\n"
                "<i>Если включите ограничение по IP — добавьте IP сервера, где стоит бот.</i>")

    @r.callback_query(F.data == "sl_api")
    async def cb_api(cb: CallbackQuery, state: FSMContext, role: str):
        if not await admin_only(cb, role):
            return
        await cb.answer()
        await state.set_state(BinanceKeys.key)
        await show(cb, screen("🔑 Binance API · шаг 1 из 2", API_HELP, "Пришлите <b>API Key</b>.",
                              hint="Сообщение с ключом бот сразу удалит"), ikb(nav("sales")))

    @r.message(BinanceKeys.key, F.text)
    async def api_key(m: Message, state: FSMContext):
        await state.update_data(key=m.text.strip())
        await state.set_state(BinanceKeys.secret)
        await show(m, screen("🔑 Binance API · шаг 2 из 2", "Теперь пришлите <b>Secret Key</b>.",
                             hint="Сообщение с секретом бот сразу удалит"), ikb(nav("sales")))

    @r.message(BinanceKeys.secret, F.text)
    async def api_secret(m: Message, state: FSMContext, db: DB):
        data = await state.get_data()
        panel = await show(m, screen("🔑 Binance API", "⏳ Проверяю ключ…"))
        from .binance import Binance
        try:
            networks = await Binance(data["key"], m.text.strip()).usdt_networks()
        except BinanceError as e:
            await state.set_state(BinanceKeys.key)
            text, kb = screen("🔑 Binance API · шаг 1 из 2", API_HELP, f"⚠️ {esc(str(e))}",
                              "Пришлите <b>API Key</b> ещё раз."), ikb(nav("sales"))
            return await panel.edit_text(text, reply_markup=kb)
        await state.clear()
        db.set_setting("binance_key", data["key"])
        db.set_setting("binance_secret", m.text.strip())
        if not payments.sale(db).networks:
            available = {n["network"] for n in networks}
            db.set_setting("sale_networks", ",".join(n for n in DEFAULT_NETWORKS if n in available))
        text, kb = sales_screen(db, top="✅ Binance подключён")
        await panel.edit_text(text, reply_markup=kb)

    # ---- сети USDT ----
    async def networks_screen(db: DB, top: str = ""):
        try:
            nets = await payments.client(db).usdt_networks()
        except BinanceError as e:
            return screen("🌐 Сети USDT", f"⚠️ {esc(str(e))}"), ikb(nav("sales"))
        on = set(payments.sale(db).networks)
        rows = pairs([(("✅ " if n["network"] in on else "▫️ ") + payments.network_name(n["network"]),
                       f"nw:{n['network']}") for n in nets])
        rows.append(nav("sales"))
        return screen("🌐 Сети USDT", top, "Нажмите на сеть, чтобы включить или выключить её.",
                      hint="Это сети, в которых ваш Binance принимает USDT. Адреса бот возьмёт из Binance сам"), ikb(*rows)

    @r.callback_query(F.data == "sl_nw")
    async def cb_networks(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        if not payments.sale(db).binance_ready:
            return await cb.answer("Сначала подключите Binance API", show_alert=True)
        await cb.answer()
        await show(cb, *await networks_screen(db))

    @r.callback_query(F.data.startswith("nw:"))
    async def cb_network_toggle(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        code = cb.data[3:]
        nets = payments.sale(db).networks
        nets = [n for n in nets if n != code] if code in nets else nets + [code]
        db.set_setting("sale_networks", ",".join(nets))
        await cb.answer("Включена" if code in nets else "Выключена")
        await show(cb, *await networks_screen(db))

    @r.callback_query(F.data == "sl_test")
    async def cb_test(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        if not payments.sale(db).binance_ready:
            return await cb.answer("Сначала подключите Binance API", show_alert=True)
        await cb.answer("Проверяю…")
        bn, since = payments.client(db), int((time.time() - 86400) * 1000)
        checks = []
        for title, call in (("Сети USDT", bn.usdt_networks()), ("История пополнений", bn.deposits(since)),
                            ("История Binance Pay", bn.pay_incoming(since))):
            try:
                await call
                checks.append(f"✅ {title}")
            except BinanceError as e:
                checks.append(f"❌ {title}: {esc(str(e))}")
        await show(cb, screen("🔌 Проверка Binance", "\n".join(checks)), ikb(nav("sales")))

    @r.callback_query(F.data == "sl_hist")
    async def cb_history(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        await cb.answer()
        lines = []
        for inv in db.paid_invoices(15):
            d = db.dealer(inv["dealer_id"])
            lines.append(f"{services.fmt_date(inv['paid_at'])[:16]} · {esc(d['name']) if d else '?'} · "
                         f"<b>{inv['amount']} USDT</b> · {esc(payments.method_name(inv['method']))} · +{inv['qty']}")
        await show(cb, screen("🧾 Последние оплаты", "\n".join(lines) or "Оплат пока нет."), ikb(nav("sales")))

    # ---------------- 🎁 выдать ключи диллеру (админ) ----------------
    @r.callback_query(F.data.startswith("dg:"))
    async def cb_gift(cb: CallbackQuery, state: FSMContext, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        did = int(cb.data[3:])
        await cb.answer()
        await state.set_state(Gift.qty)
        await state.update_data(did=did)
        s = payments.sale(db)
        await show(cb, screen("🎁 Выдать ключи", f"Сколько ключей выдать диллеру <b>{esc(db.dealer(did)['name'])}</b>?\n"
                                                f"<i>Пакет будет действовать {s.days} дн. (срок пакета из «💰 Продажи»)</i>"),
                   ikb(*pairs([(str(q), f"dgq:{did}:{q}") for q in (5, 10, 20, 50)]), nav(f"dl:{did}")))

    async def give(event, state: FSMContext, db: DB, bot: Bot, bot_username: str, did: int, qty: int):
        await state.clear()
        s = payments.sale(db)
        pid = db.add_purchase(did, qty, s.days, None, "gift")
        until = services.fmt_date(db.purchase(pid)["expires_at"])[:10]
        d = db.dealer(did)
        if d and d["tg_id"]:
            await services.safe_send(bot, d["tg_id"], f"🎁 <b>Вам выдано ключей: {qty}</b>\nДействуют до {until}.")
        await show(event, *dealer_screen(db, did, bot_username, top=f"🎁 Выдано ключей: {qty} (до {until})"))

    @r.callback_query(F.data.startswith("dgq:"))
    async def cb_gift_qty(cb: CallbackQuery, state: FSMContext, db: DB, bot: Bot, bot_username: str, role: str):
        if not await admin_only(cb, role):
            return
        _, did, qty = cb.data.split(":")
        await cb.answer("Выдано")
        await give(cb, state, db, bot, bot_username, int(did), int(qty))

    @r.message(Gift.qty, F.text)
    async def gift_qty(m: Message, state: FSMContext, db: DB, bot: Bot, bot_username: str):
        did = (await state.get_data())["did"]
        if not m.text.strip().isdigit() or not 1 <= int(m.text.strip()) <= 10000:
            return await show(m, screen("🎁 Выдать ключи", "⚠️ Напишите число, например 15"), ikb(nav(f"dl:{did}")))
        await give(m, state, db, bot, bot_username, did, int(m.text.strip()))

    # ---------------- ⚙️ Настройки: почта (админ) ----------------
    @r.callback_query(F.data == "settings")
    async def cb_settings(cb: CallbackQuery, state: FSMContext, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        await state.clear()
        await cb.answer()
        await show(cb, *settings_screen(db))

    GMAIL_HELP = ("Нужен <b>пароль приложения</b> Gmail (16 букв), а не обычный пароль:\n"
                  "Google-аккаунт → Безопасность → включите двухэтапную аутентификацию → "
                  "<b>Пароли приложений</b> → создайте пароль для «Почта».")

    @r.callback_query(F.data == "ms_set")
    async def cb_mail_set(cb: CallbackQuery, state: FSMContext, role: str):
        if not await admin_only(cb, role):
            return
        await cb.answer()
        await state.set_state(MailSetup.user)
        await show(cb, screen("📧 Gmail · шаг 1 из 2", "Напишите адрес Gmail, с которого бот будет отправлять ключи.\n"
                                                      "Например: <code>myvpn.shop@gmail.com</code>"), ikb(nav("settings")))

    @r.message(MailSetup.user, F.text)
    async def mail_user(m: Message, state: FSMContext):
        email = m.text.strip()
        if not mailer.EMAIL_RE.match(email):
            return await show(m, screen("📧 Gmail · шаг 1 из 2", "⚠️ Это не похоже на email. Пример: myvpn.shop@gmail.com"),
                              ikb(nav("settings")))
        await state.update_data(user=email)
        await state.set_state(MailSetup.password)
        await show(m, screen("📧 Gmail · шаг 2 из 2", GMAIL_HELP, "Пришлите пароль приложения.",
                             hint="Сообщение с паролем бот сразу удалит"), ikb(nav("settings")))

    @r.message(MailSetup.password, F.text)
    async def mail_password(m: Message, state: FSMContext, db: DB):
        user = (await state.get_data())["user"]
        password = m.text.strip().replace(" ", "")
        panel = await show(m, screen("📧 Gmail", "⏳ Проверяю вход в почту…"))
        try:
            await mailer.check_login(user, password)
        except mailer.MailError as e:
            text, kb = screen("📧 Gmail · шаг 2 из 2", GMAIL_HELP, f"⚠️ {esc(str(e))}", "Пришлите пароль приложения ещё раз."), \
                ikb(nav("settings"))
            return await panel.edit_text(text, reply_markup=kb)
        await state.clear()
        db.set_setting("smtp_user", user)
        db.set_setting("smtp_pass", password)
        db.set_setting("smtp_host", "smtp.gmail.com")
        db.set_setting("smtp_port", "587")
        text, kb = settings_screen(db, top="✅ Почта подключена")
        await panel.edit_text(text, reply_markup=kb)

    @r.callback_query(F.data == "ms_test")
    async def cb_mail_test(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        await cb.answer("Отправляю…")
        to = db.get_setting("smtp_user")
        try:
            await mailer.send_key(db, to, "тест", None, "Это тестовое письмо от VPN-бота — почта работает.".encode(),
                                  "Тестовое письмо")
            top = f"✅ Тестовое письмо отправлено на {esc(to)}"
        except mailer.MailError as e:
            top = f"⚠️ {esc(str(e))}"
        await show(cb, *settings_screen(db, top=top))

    @r.callback_query(F.data == "ms_off")
    async def cb_mail_off(cb: CallbackQuery, db: DB, role: str):
        if not await admin_only(cb, role):
            return
        db.set_setting("smtp_pass", "")
        await cb.answer("Почта отключена")
        await show(cb, *settings_screen(db, top="🗑 Почта отключена"))

    # ---------------- 💳 Купить ключи (диллер) ----------------
    @r.callback_query(F.data == "buy")
    async def cb_buy(cb: CallbackQuery, state: FSMContext, db: DB, role: str, dealer):
        await state.clear()
        if role != "dealer":
            return await cb.answer("Покупка — для диллеров", show_alert=True)
        if not payments.sale_on(db):
            return await cb.answer("Продажи сейчас выключены — обратитесь к администратору", show_alert=True)
        await cb.answer()
        await show(cb, *buy_screen(db, dealer))

    @r.callback_query(F.data == "byq:own")
    async def cb_buy_own(cb: CallbackQuery, state: FSMContext, db: DB, role: str, dealer):
        if role != "dealer":
            return await cb.answer()
        await cb.answer()
        await state.set_state(Buy.qty)
        await show(cb, screen("💳 Купить ключи", "Напишите, сколько ключей купить, например <code>12</code>"),
                   ikb(nav("buy")))

    async def ask_method(event, db: DB, dealer, qty: int):
        s = payments.sale(db)
        if qty < s.min_qty or qty > 1000:
            return await show(event, *buy_screen(db, dealer, error=f"Можно купить от {s.min_qty} до 1000 ключей"))
        await show(event, *methods_screen(db, qty))

    @r.message(Buy.qty, F.text)
    async def buy_qty_text(m: Message, state: FSMContext, db: DB, role: str, dealer):
        if not m.text.strip().isdigit():
            return await show(m, *buy_screen(db, dealer, error="Напишите число, например 12"))
        await state.clear()
        await ask_method(m, db, dealer, int(m.text.strip()))

    @r.callback_query(F.data.startswith("byq:"))
    async def cb_buy_qty(cb: CallbackQuery, db: DB, role: str, dealer):
        if role != "dealer":
            return await cb.answer()
        await cb.answer()
        await ask_method(cb, db, dealer, int(cb.data[4:]))

    @r.callback_query(F.data.startswith("bym:"))
    async def cb_buy_method(cb: CallbackQuery, db: DB, role: str, dealer):
        if role != "dealer" or not payments.sale_on(db):
            return await cb.answer("Продажи сейчас выключены", show_alert=True)
        _, qty, method = cb.data.split(":")
        if method not in payments.sale(db).methods:
            return await cb.answer("Этот способ оплаты больше не доступен", show_alert=True)
        await cb.answer("Создаю счёт…")
        try:
            iid = await payments.create_invoice(db, dealer["id"], int(qty), method)
        except (BinanceError, RuntimeError) as e:
            return await show(cb, screen("💳 Оплата", f"⚠️ Не удалось создать счёт: {esc(str(e))}",
                                         hint="Попробуйте другой способ оплаты или позже"), ikb(nav("buy")))
        await show(cb, *invoice_screen(db, db.invoice(iid)))

    def own_invoice(db: DB, dealer, iid: int):
        inv = db.invoice(iid)
        return inv if inv and dealer and inv["dealer_id"] == dealer["id"] else None

    def txid_screen(inv, error: str = ""):
        return (screen(f"🧾 Счёт №{inv['id']} · подтверждение оплаты",
                       fields(("Сумма", f"{inv['amount']} USDT"), ("Способ", payments.method_name(inv["method"]))),
                       "Пришлите <b>ID транзакции</b> одним сообщением.", error or None,
                       hint=f"Где взять: {txid_help(inv['method'])}"),
                ikb(nav(f"byi:{inv['id']}")))

    @r.callback_query(F.data.startswith("byi:"))
    async def cb_invoice(cb: CallbackQuery, state: FSMContext, db: DB, role: str, dealer):
        await state.clear()
        inv = own_invoice(db, dealer, int(cb.data[4:]))
        if not inv:
            return await cb.answer("Счёт не найден", show_alert=True)
        await cb.answer()
        await show(cb, *invoice_screen(db, inv))

    @r.callback_query(F.data.startswith("byp:"))
    async def cb_paid(cb: CallbackQuery, state: FSMContext, db: DB, role: str, dealer):
        inv = own_invoice(db, dealer, int(cb.data[4:]))
        if not inv or not payments.can_confirm(inv):
            return await cb.answer("По этому счёту оплату уже нельзя подтвердить", show_alert=True)
        await cb.answer()
        await state.set_state(Buy.txid)
        await state.update_data(invoice=inv["id"])
        await show(cb, *txid_screen(inv))

    @r.message(Buy.txid, F.text)
    async def paid_txid(m: Message, state: FSMContext, db: DB, bot: Bot, role: str, dealer):
        inv = own_invoice(db, dealer, (await state.get_data()).get("invoice"))
        if not inv or not payments.can_confirm(inv):
            await state.clear()
            return await show(m, screen("🧾 Счёт", "По этому счёту оплату уже нельзя подтвердить."), ikb(nav("buy")))
        raw = m.text.strip()
        try:
            res = await payments.verify_tx(db, inv, raw)
        except BinanceError as e:
            await services.notify_admins(bot, cfg, f"⚠️ <b>Не удалось проверить оплату</b> (счёт №{inv['id']})\n{esc(str(e))}")
            return await show(m, *txid_screen(inv, "⚠️ Не удалось связаться с Binance. Попробуйте через пару минут — "
                                                   "администратор уже получил уведомление."))
        if res.status == "bad":
            return await show(m, *txid_screen(inv, "⚠️ Это не похоже на ID транзакции. Скопируйте его целиком."))
        if res.status == "not_found":
            return await show(m, *txid_screen(inv, "❌ <b>Оплата не получена.</b> Транзакция с таким ID не найдена "
                                                   "среди поступлений. Проверьте ID, сеть и адрес. Если только что "
                                                   "отправили — подождите 2–5 минут и пришлите ID ещё раз."))
        if res.status == "used":
            return await show(m, *txid_screen(inv, "❌ Эта транзакция уже засчитана по другому счёту."))
        if res.status == "pending":
            return await show(m, *txid_screen(inv, "⏳ Транзакция найдена, но ещё не подтверждена сетью. "
                                                   "Подождите несколько минут и пришлите ID ещё раз."))
        await state.clear()
        if res.status == "review":
            payments.save_claim(db, inv, res.tx, res.reason)
            d = db.dealer(inv["dealer_id"])
            await services.notify_admins(
                bot, cfg,
                f"🕵️ <b>Оплата на проверку</b> · счёт №{inv['id']}\n"
                f"Диллер: <b>{esc(d['name']) if d else '?'}</b> · ключей: {inv['qty']}\n"
                f"По счёту: <b>{inv['amount']} USDT</b> · {esc(payments.method_name(inv['method']))}\n"
                f"Пришло: <b>{payments.fmt(res.tx['amount'])} USDT</b> · {esc(payments.method_name(res.tx['network']))}\n"
                f"Причина: {esc(res.reason)}\nTxID: <code>{esc(res.tx['txid'])}</code>",
                reply_markup=ikb([("✅ Засчитать", f"pvok:{inv['id']}"), ("❌ Отклонить", f"pvno:{inv['id']}")]))
            return await show(m, *invoice_screen(db, db.invoice(inv["id"]),
                                                 top=f"🕵️ Платёж найден, но {esc(res.reason)}. "
                                                     "Отправлено администратору на проверку."))
        await payments.credit(bot, db, cfg, inv, res.tx["txid"])
        await show(m, *invoice_screen(db, db.invoice(inv["id"]), top="✅ Оплата подтверждена — ключи начислены"))

    # ручная проверка спорной оплаты (админ)
    @r.callback_query(F.data.startswith("pvok:") | F.data.startswith("pvno:"))
    async def cb_review(cb: CallbackQuery, db: DB, bot: Bot, role: str):
        if not await admin_only(cb, role):
            return
        iid = int(cb.data.split(":")[1])
        inv, c = db.invoice(iid), payments.claim(db, iid)
        if not inv or not c or inv["status"] != "review":
            await cb.answer("Уже обработано", show_alert=True)
            return await cb.message.edit_reply_markup(reply_markup=None)
        dealer = db.dealer(inv["dealer_id"])
        if cb.data.startswith("pvok:"):
            if db.txid_used(c["txid"]):
                return await cb.answer("Эта транзакция уже засчитана по другому счёту", show_alert=True)
            await payments.credit(bot, db, cfg, inv, c["txid"])
            note = "✅ Засчитано"
        else:
            db.set_invoice_status(iid, "cancelled")
            if dealer and dealer["tg_id"]:
                await services.safe_send(bot, dealer["tg_id"],
                                         f"❌ <b>Оплата по счёту №{iid} отклонена</b> администратором.\n"
                                         "Если это ошибка — напишите администратору.")
            note = "❌ Отклонено"
        db.set_setting(f"claim_{iid}", "")
        await cb.answer(note)
        await cb.message.edit_text(f"{cb.message.html_text}\n\n<b>{note}</b>", reply_markup=None)

    @r.callback_query(F.data.startswith("byx:"))
    async def cb_buy_cancel(cb: CallbackQuery, db: DB, role: str, dealer):
        inv = own_invoice(db, dealer, int(cb.data[4:]))
        if not inv or inv["status"] != "pending":
            return await cb.answer("Этот счёт уже нельзя отменить", show_alert=True)
        db.set_invoice_status(inv["id"], "cancelled")
        await cb.answer("Счёт отменён")
        await show(cb, *buy_screen(db, dealer, top="✖️ Счёт отменён"))

    # ---------------- 📧 ключ на email (админ и диллер) ----------------
    @r.callback_query(F.data.startswith("km:"))
    async def cb_key_email(cb: CallbackQuery, state: FSMContext, db: DB, role: str, dealer):
        _, cid, requested = cb.data.split(":")
        scope, _ = resolve_scope(role, dealer, requested)
        c = db.get(int(cid))
        if not can_manage(role, dealer, c):
            return await cb.answer("Ключ не найден", show_alert=True)
        if not mailer.configured(db):
            return await cb.answer("Почта не настроена: ⚙️ Настройки → 📧 Email" if role == "admin" else
                                   "Отправка на email не настроена администратором", show_alert=True)
        await cb.answer()
        await state.set_state(KeyEmail.value)
        await state.update_data(cid=c["id"], scope=scope)
        current = f"\nСейчас: <b>{esc(c['email'])}</b>" if c["email"] else ""
        await show(cb, screen(f"📧 Ключ {c['name']} на email",
                              f"Напишите email клиента, например <code>client@gmail.com</code>{current}",
                              hint="Если IP сервера сменится, новый файл тоже придёт на этот email"),
                   ikb(nav(f"k:{c['id']}:{scope}")))

    @r.message(KeyEmail.value, F.text)
    async def key_email(m: Message, state: FSMContext, db: DB, bot_username: str, role: str, dealer):
        data = await state.get_data()
        c = db.get(data["cid"])
        email = m.text.strip()
        if not can_manage(role, dealer, c):
            await state.clear()
            return await show(m, screen("🔑 Ключ не найден"), ikb(nav()))
        if not mailer.EMAIL_RE.match(email):
            return await show(m, screen(f"📧 Ключ {c['name']} на email", "⚠️ Это не похоже на email. Пример: client@gmail.com"),
                              ikb(nav(f"k:{c['id']}:{data['scope']}")))
        await state.clear()
        db.set_email(c["id"], email)
        c = db.get(c["id"])
        panel = await show(m, screen(f"📧 Ключ {c['name']}", f"⏳ Отправляю на {esc(email)}…"))
        try:
            await mailer.send_key(db, email, c["name"], c["filename"], bytes(c["value"] or b""))
            top = f"📧 Ключ отправлен на {esc(email)}"
        except mailer.MailError as e:
            top = f"⚠️ {esc(str(e))}"
        text, kb = key_screen(db, c, bot_username, data["scope"], role == "admin", top=top)
        await panel.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

    return r
