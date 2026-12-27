from aiogram import Router, F
from aiogram.types import CallbackQuery, Message
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select
from html import escape

from database.models.user import User
from database.models.order import Order
from database.models.product import Product
from database.models.delivery_issue import DeliveryIssue
from services.delivery_data import sold_items
from services.delivery_issues import buyer_card
from bot.utils.section_media import send_section
from services.order_delivery import send_order_delivery, send_order_txt, _is_url

router = Router()


async def _get_owned_order(session, telegram_id: int, order_id: int):
    return await session.scalar(
        select(Order)
        .join(User, Order.user_id == User.id)
        .where(Order.id == order_id, User.telegram_id == telegram_id)
    )


async def _manual_help(callback, session, order):
    if not order or order.status not in {"PROCESSING", "COMPLETED"} or order.recipient_username:
        return False
    issue = await session.get(DeliveryIssue, order.id)
    if not issue or issue.state not in {"OPEN", "REVIEW", "ARCHIVED"}:
        return False
    text, markup = await buyer_card(session, order)
    if issue.state != "OPEN":
        text = (f"🛟 <b>Заказ #{order.id}</b>\nИзвините, данные заказа требуют проверки. "
                "Обратитесь в поддержку и укажите номер заказа. Не оплачивайте повторно.")
    await callback.answer()
    await callback.bot.send_message(callback.from_user.id, text, reply_markup=markup)
    return True


@router.callback_query(F.data == "profile:purchases")
async def purchases(callback: CallbackQuery, session):
    user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id))
    if not user:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    rows = (await session.execute(
        select(Order, Product, DeliveryIssue.state).join(Product, Order.product_id == Product.id)
        .outerjoin(DeliveryIssue, DeliveryIssue.order_id == Order.id)
        .where(Order.user_id == user.id).order_by(Order.created_at.desc()).limit(15)
    )).all()

    kb = InlineKeyboardBuilder()
    for order, product, issue_state in rows:
        status = {
            "COMPLETED": "✅",
            "PROCESSING": "⚙️",
            "PAID": "💳",
            "PENDING": "🕓",
            "FAILED": "❌",
            "CANCELLED": "🚫",
        }.get(order.status, "📦")
        if issue_state in {"OPEN", "REVIEW", "ARCHIVED"}:
            status = "🛟"
        kb.button(
            text=f"{status} {(order.activation_title or product.name)[:32]} · #{order.id}",
            callback_data=f"order:open:{order.id}",
        )
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Вернуться в главное меню", callback_data="menu:home")
    kb.adjust(1)

    if not rows:
        text = "📦 <b>МОИ ПОКУПКИ</b>\n\nПокупок пока нет."
    else:
        text = (
            "📦 <b>МОИ ПОКУПКИ</b>\n\n"
            "Выберите заказ, чтобы открыть чек, ссылку или код активации."
        )
    await send_section(callback.message, "orders.webp", text, reply_markup=kb.as_markup())
    await callback.answer()


@router.message(Command("purchases"))
async def purchases_command(message: Message, session):
    user = await session.scalar(select(User).where(User.telegram_id == message.from_user.id))
    if not user:
        await message.answer("Сначала нажмите /start")
        return
    rows = (await session.execute(
        select(Order, Product, DeliveryIssue.state).join(Product, Order.product_id == Product.id)
        .outerjoin(DeliveryIssue, DeliveryIssue.order_id == Order.id)
        .where(Order.user_id == user.id).order_by(Order.created_at.desc()).limit(15)
    )).all()
    kb = InlineKeyboardBuilder()
    for order, product, issue_state in rows:
        status = {
            "COMPLETED": "✅",
            "PROCESSING": "⚙️",
            "PAID": "💳",
            "PENDING": "🕓",
            "FAILED": "❌",
            "CANCELLED": "🚫",
        }.get(order.status, "📦")
        if issue_state in {"OPEN", "REVIEW", "ARCHIVED"}:
            status = "🛟"
        kb.button(
            text=f"{status} {(order.activation_title or product.name)[:32]} · #{order.id}",
            callback_data=f"order:open:{order.id}",
        )
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Главное меню", callback_data="menu:home")
    kb.adjust(1)
    text = (
        "📦 <b>МОИ ПОКУПКИ</b>\n\nВыберите заказ, чтобы открыть его данные."
        if rows else "📦 <b>МОИ ПОКУПКИ</b>\n\nПокупок пока нет."
    )
    await send_section(message, "orders.webp", text, reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("order:open:"))
async def open_order_delivery(callback: CallbackQuery, session):
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return
    order = await _get_owned_order(session, callback.from_user.id, order_id)
    if await _manual_help(callback, session, order):
        return
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if order.recipient_username and order.status != "COMPLETED":
        status = {
            "PENDING": "Ожидает оплаты. Проверьте счёт в чате.",
            "CANCELLED": "Счёт отменён или истёк.",
            "FAILED": "Не удалось выставить счёт.",
            "PAID": "Оплачено. Передаём заказ администратору.",
            "PROCESSING": "Оплачено. Ждём ручной активации." if not order.activation_by
                          else "Оплачено. Администратор взял заказ в работу.",
        }.get(order.status, "Проверяем заказ.")
        amount = f"{order.quantity} ⭐ · " if (order.quantity or 1) > 1 else ""
        await callback.answer(f"Заказ #{order.id} · {amount}для @{order.recipient_username}\n{status}", show_alert=True)
        return
    if order.status != "COMPLETED":
        hints = {
            "PENDING": "⏳ Ожидает оплаты. Если вы уже оплатили — подождите минуту, товар придёт автоматически.",
            "PAID": "✅ Оплачен, товар выдаётся. Это займёт меньше минуты.",
            "PROCESSING": "⚙️ Заказ обрабатывается. Если ждёте дольше 15 минут — напишите в поддержку.",
            "FAILED": "❌ Заказ не был оплачен или не создан. Деньги не списаны.",
            "CANCELLED": "🚫 Заказ отменён.",
        }
        await callback.answer(hints.get(order.status, f"Статус заказа: {order.status}"), show_alert=True)
        return
    sent = await send_order_delivery(callback.bot, order_id)
    if sent:
        await callback.answer("Данные заказа отправлены")
    else:
        await callback.answer("Данные заказа пока недоступны. Напишите в поддержку.", show_alert=True)


@router.callback_query(F.data.startswith("order:copy:"))
async def copy_order_delivery(callback: CallbackQuery, session):
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return
    order = await _get_owned_order(session, callback.from_user.id, order_id)
    if await _manual_help(callback, session, order):
        return
    if not order or order.status != "COMPLETED":
        await callback.answer("Заказ не найден или ещё не выполнен", show_alert=True)
        return
    keys = await sold_items(session, order)
    if not keys:
        await callback.answer("Данные заказа не найдены", show_alert=True)
        return
    codes = "\n".join(f"{index}. <code>{escape(key)}</code>" for index, key in enumerate(keys, 1))
    await callback.message.answer(
        f"📋 <b>Данные для копирования · заказ #{order_id}</b>\n\n{codes}",
        disable_web_page_preview=True,
    )
    await callback.answer("Отправил данные отдельным сообщением")


@router.callback_query(F.data.startswith("order:activate:"))
async def activate_order(callback: CallbackQuery, session):
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return
    order = await _get_owned_order(session, callback.from_user.id, order_id)
    if await _manual_help(callback, session, order):
        return
    if not order or order.status != "COMPLETED":
        await callback.answer("Заказ не найден или ещё не выполнен", show_alert=True)
        return
    values = await sold_items(session, order)
    key = values[0] if values else None
    if not key:
        await callback.answer("Данные заказа не найдены", show_alert=True)
        return
    if _is_url(key):
        await callback.answer("Ссылка активации находится в сообщении выше")
    else:
        await callback.message.answer(
            f"🔑 <b>Код для заказа #{order_id}</b>\n\n"
            f"<code>{escape(key)}</code>\n\n"
            "Скопируйте код и вставьте его на странице активации продавца."
        )
        await callback.answer()


@router.callback_query(F.data.startswith("order:txt:"))
async def download_order_txt(callback: CallbackQuery, session):
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return
    order = await _get_owned_order(session, callback.from_user.id, order_id)
    if await _manual_help(callback, session, order):
        return
    if not order or order.status != "COMPLETED":
        await callback.answer("Заказ не найден или ещё не выполнен", show_alert=True)
        return
    sent = await send_order_txt(callback.bot, order_id, callback.from_user.id)
    await callback.answer("TXT-файл отправлен" if sent else "Не удалось подготовить файл",
                          show_alert=not sent)
