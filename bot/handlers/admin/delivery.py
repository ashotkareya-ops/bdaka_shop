"""Private queue for confirmed purchases with missing delivery."""
from html import escape
import secrets

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from admin.permissions import is_admin_id
from config.settings import settings
from database.models import DeliveryIssue, Order, Product
from services.delivery_data import good_batch
from services.delivery_issues import admin_card, load, payment_ok, resolve
from services.order_delivery import send_order_delivery
from services.review_publisher import publish_purchase_notice

router = Router()
PAGE = 8


class DeliveryDraft(StatesGroup):
    text = State()
    preview = State()


async def _edit(callback, text, markup):
    try:
        await callback.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        # Privacy restrictions can prevent opening a Telegram profile by numeric ID.
        if any(btn.url for row in markup.inline_keyboard for btn in row):
            markup.inline_keyboard = [row for row in markup.inline_keyboard if not row[0].url]
        await callback.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def _list(callback, db, page):
    rows = (await db.execute(select(DeliveryIssue, Product.name)
        .join(Order, Order.id == DeliveryIssue.order_id).join(Product, Order.product_id == Product.id)
        .where(DeliveryIssue.state.in_(["OPEN", "REVIEW"]), Order.status.in_(["PROCESSING", "COMPLETED"]))
        .order_by(DeliveryIssue.created_at, DeliveryIssue.order_id)
        .offset(page * PAGE).limit(PAGE + 1))).all()
    if not rows and page:
        return await _list(callback, db, 0)
    kb = InlineKeyboardBuilder()
    for issue, name in rows[:PAGE]:
        icon = "🔎" if issue.state == "REVIEW" else ("🛠" if issue.owner else "🔴")
        kb.button(text=f"{icon} #{issue.order_id} · {name[:34]}", callback_data=f"issue:open:{issue.order_id}")
    if page:
        kb.button(text="⬅️ Предыдущие", callback_data=f"issue:list:{page-1}")
    if len(rows) > PAGE:
        kb.button(text="Следующие ➡️", callback_data=f"issue:list:{page+1}")
    kb.button(text="⬅️ В админку", callback_data="admin:home")
    kb.adjust(1)
    text = "🚨 <b>Проблемы выдачи</b>\n\n" + (
        "🔴 Ждут проверки · 🛠 В работе · 🔎 Сверить оплату\nОткрой заказ, чтобы увидеть причину и связаться с покупателем."
        if rows else "Нет заказов, ожидающих проверки.")
    await callback.answer()
    await _edit(callback, text, kb.as_markup())


@router.message(DeliveryDraft.text, F.text)
async def draft(message: Message, session, state: FSMContext):
    admin = message.from_user.id
    if not is_admin_id(admin) or message.chat.id != admin:
        return
    if message.text.startswith("/"):
        await state.clear()
        return await message.answer("Ввод отменён. Очередь доступна в /admin.")
    info = await state.get_data()
    data = await load(session, info["oid"])
    if not data or data[1].state != "OPEN" or data[1].owner != admin:
        await state.clear()
        return await message.answer("Заказ уже закрыт или передан другому администратору.")
    order, issue, product, user, _ = data
    text = message.text.strip()
    if not text or len(text) > 2900:
        return await message.answer("Отправь текст длиной от 1 до 2900 символов.")
    issuing = info["action"] == "key"
    if issuing:
        codes = [value.strip() for value in text.splitlines() if value.strip()]
        if not good_batch(codes, order.quantity):
            return await message.answer(f"Нужно действительных кодов или ссылок — {order.quantity}. "
                                         "Каждый с новой строки. Повторы и шаблоны не подойдут.")
        text = "\n".join(codes)
    token = secrets.token_hex(6)
    await state.update_data(text=text, token=token)
    await state.set_state(DeliveryDraft.preview)
    kb = InlineKeyboardBuilder()
    label = "🔑 Выдать и закрыть заказ" if issuing else "✉️ Отправить сообщение"
    kb.button(text=label, callback_data=f"issue:send:{order.id}:{token}")
    kb.button(text="Отмена", callback_data=f"issue:open:{order.id}")
    kb.adjust(1)
    name = f"@{escape(user.username)}" if user.username else "без @username"
    await message.answer(f"<b>Заказ #{order.id} · {escape(product.name)}</b>\n"
                         f"Получатель — {name} · <code>{user.telegram_id}</code>\n\n"
                         f"{escape(text)}\n\n" + ("Проверь коды. После подтверждения заказ закроется."
                          if issuing else "Заказ останется в работе. Для выдачи кода используй отдельную кнопку."),
                         reply_markup=kb.as_markup(), disable_web_page_preview=True)


@router.message(DeliveryDraft.preview, F.text)
async def wait_preview(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        await state.clear()
        return await message.answer("Черновик удалён.")
    await message.answer("Подтверди отправку выше или нажми «Отмена».")


@router.callback_query(F.data.startswith("issue:"))
async def actions(callback: CallbackQuery, session, state: FSMContext):
    admin = callback.from_user.id
    if not is_admin_id(admin) or not callback.message or callback.message.chat.id != admin:
        return await callback.answer("Только для администратора в личном чате.", show_alert=True)
    parts = callback.data.split(":")
    if (len(parts) not in (3, 4) or not parts[2].isdecimal() or len(parts[2]) > 10
            or int(parts[2]) > 2147483647 or (len(parts) == 4) != (parts[1] == "send")):
        return await callback.answer("Некорректная команда.", show_alert=True)
    action, oid = parts[1], int(parts[2])
    if action != "send":
        await state.clear()
    if action == "list":
        return await _list(callback, session, oid)
    data = await load(session, oid, lock=True)
    if data and data[1].state == "REVIEW" and data[1].historical:
        if action == "archive":
            data[1].state = "ARCHIVED"
            data[1].owner = admin
            await session.commit()
            return await _list(callback, session, 0)
        if action == "open":
            text, markup = admin_card(data, admin)
            await session.commit()
            await callback.answer()
            return await _edit(callback, text, markup)
        return await callback.answer("Только ручная сверка.", show_alert=True)
    if not data or data[1].state != "OPEN" or data[0].status != "PROCESSING":
        return await callback.answer("Заявка закрыта или недоступна.", show_alert=True)
    order, issue, product, user, _ = data
    if action != "open" and (not issue.telegram or not payment_ok(data)):
        return await callback.answer("Сначала сверь платёж и источник заказа.", show_alert=True)
    if action == "take":
        if issue.owner in settings.admins and issue.owner != admin:
            return await callback.answer("Заказ уже в работе.", show_alert=True)
        issue.owner = admin
    elif action != "open" and issue.owner != admin:
        return await callback.answer("Сначала возьми заказ в работу.", show_alert=True)

    extra = ""
    if action == "release":
        issue.owner = None
    elif action in {"write", "key"}:
        await session.commit()
        await state.set_data({"oid": oid, "action": action})
        await state.set_state(DeliveryDraft.text)
        kb = InlineKeyboardBuilder()
        kb.button(text="Отмена", callback_data=f"issue:open:{oid}")
        prompt = (f"Отправь {order.quantity} кодов или ссылок, по одному на строку. "
                  "Убедись, что товар ещё не передан покупателю." if action == "key" else
                  "Напиши сообщение покупателю. Не включай коды. Для выдачи есть отдельная кнопка.")
        await callback.answer()
        return await callback.message.answer(f"<b>Заказ #{oid}</b>\n{prompt}\nПеред отправкой будет проверка.",
                                             reply_markup=kb.as_markup())
    elif action in {"send", "done"}:
        codes = None
        if action == "send":
            info = await state.get_data()
            if (await state.get_state() != DeliveryDraft.preview.state or info.get("oid") != oid
                    or info.get("token") != parts[3]):
                return await callback.answer("Черновик устарел. Открой заказ заново.", show_alert=True)
            if info.get("action") == "write":
                await state.clear()
                await session.commit()
                await callback.answer()
                try:
                    await callback.bot.send_message(user.telegram_id,
                        f"💬 <b>Поддержка магазина · заказ #{oid}</b>\n\n{escape(info['text'])}",
                        disable_web_page_preview=True)
                    extra = "\n\n✅ Сообщение отправлено. Заказ остаётся в работе."
                except Exception:
                    extra = "\n\n⚠️ Сообщение не доставлено. Свяжись с покупателем напрямую."
                text, markup = admin_card(data, admin)
                return await _edit(callback, text + extra, markup)
            codes = info["text"].splitlines()
        try:
            await resolve(session, data, admin, codes)
        except (IntegrityError, ValueError):
            await session.rollback()
            await state.clear()
            return await callback.answer("Проверь выдачу. Возможно, код уже есть в базе. Заказ не закрыт.",
                                         show_alert=True)
        await state.clear()
        await callback.answer("Выдача подтверждена.")
        try:
            sent = await send_order_delivery(callback.bot, oid)
        except Exception:
            sent = False
        if not sent:
            extra = f"\n⚠️ Telegram не доставил сообщение. Проверь чат и повтори отправку через /resend {oid}."
        await publish_purchase_notice(callback.bot, oid)
    elif action not in {"open", "take", "confirm"}:
        return await callback.answer("Неизвестная команда.", show_alert=True)
    await session.commit()
    if action not in {"send", "done"}:
        await callback.answer()
    text, markup = admin_card(data, admin, confirm=action == "confirm")
    await _edit(callback, text + extra, markup)
