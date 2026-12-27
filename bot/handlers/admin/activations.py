"""Private, persistent queue of paid manual orders."""
from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select, update

from admin.permissions import is_admin_id
from config.settings import settings
from database.models.order import Order
from database.models.payment import Payment
from database.models.user import User
from services.activations import admin_card, completed_receipt, load_card
from services.review_publisher import publish_purchase_notice, queue_notice

router = Router()
PAGE = 8


async def _queue(callback, session, page):
    orders = (await session.scalars(
        select(Order).join(Payment, Payment.order_id == Order.id)
        .where(Order.recipient_username.is_not(None), Order.status == "PROCESSING",
               Payment.status == "CONFIRMED")
        .order_by(Order.id).offset(PAGE * page).limit(PAGE + 1)
    )).all()
    if page and not orders:
        return await _queue(callback, session, 0)
    kb = InlineKeyboardBuilder()
    for order in orders[:PAGE]:
        icon = "🛠" if order.activation_by else "🟢"
        count = f"{order.quantity} ⭐ · " if (order.quantity or 1) > 1 else ""
        kb.button(text=f"{icon} #{order.id} · {count}@{order.recipient_username} · {order.activation_title[:22]}",
                  callback_data=f"activate:open:{order.id}")
    if page:
        kb.button(text="⬅️ Предыдущие", callback_data=f"activate:list:{page-1}")
    if len(orders) > PAGE:
        kb.button(text="Следующие ➡️", callback_data=f"activate:list:{page+1}")
    kb.button(text="⬅️ В админку", callback_data="admin:home")
    kb.adjust(1)
    text = "⭐ <b>Оплаченные активации</b>\n\n"
    text += "🟢 Ожидает · 🛠 В работе" if orders else "Все оплаченные заявки обработаны."
    await callback.message.edit_text(text, reply_markup=kb.as_markup())
    await callback.answer()


@router.callback_query(F.data.startswith("activate:"))
async def actions(callback: CallbackQuery, session):
    admin = callback.from_user.id
    if not is_admin_id(admin) or not callback.message or callback.message.chat.id != admin:
        return await callback.answer("Только для администратора в личном чате.", show_alert=True)
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdecimal() or len(parts[2]) > 9:
        return await callback.answer("Некорректная команда", show_alert=True)
    action, number = parts[1], int(parts[2])
    if action == "list":
        return await _queue(callback, session, number)
    data = await load_card(session, number, lock=True)
    if not data:
        return await callback.answer("Нет такой оплаченной заявки. Проверь платёж.", show_alert=True)
    order, buyer, payment = data
    if order.status == "COMPLETED":
        return await callback.answer("Этот заказ уже выполнен.", show_alert=True)
    if action == "take":
        if order.activation_by and order.activation_by in settings.admins:
            return await callback.answer("Заказ уже взят. Открой его в очереди.", show_alert=True)
        order.activation_by = admin
    elif action in {"confirm", "done", "release"}:
        if order.activation_by != admin:
            return await callback.answer("Заказ должен быть в работе у тебя.", show_alert=True)
        if action == "done":
            order.status = "COMPLETED"
            await queue_notice(session, order)
            await session.execute(update(User).where(User.id == order.user_id)
                                  .values(purchase_count=User.purchase_count + 1))
        elif action == "release":
            order.activation_by = None
    elif action != "open":
        return await callback.answer("Неизвестная команда", show_alert=True)
    text, markup = admin_card(order, buyer, payment, confirm=action == "confirm", viewer=admin)
    await session.commit()
    if action == "done":
        await callback.answer("Выдача подтверждена")
        if not await completed_receipt(callback.bot, order, buyer.telegram_id):
            text += f"\n⚠️ Покупателю не доставлено. Повторить командой /resend {order.id}"
        await publish_purchase_notice(callback.bot, order.id)
    await callback.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    if action != "done":
        await callback.answer()
