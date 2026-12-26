from datetime import datetime
from html import escape

from aiogram.types import InlineKeyboardMarkup, BufferedInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from services.shop_settings import get_shop_setting
from database.engine import SessionLocal
from database.models.order import Order
from database.models.product import Product
from database.models.delivery_issue import DeliveryIssue
from services.delivery_data import sold_items
from database.models.user import User


def _is_url(value: str) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("https://", "http://"))


def _date_text(value):
    if not value:
        return "не указана"
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M:%S")
    return str(value)


def _receipt_text(order, product):
    return (
        f"🧾 <b>Заказ #{order.id}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Товар:</b> {escape(product.name)}\n"
        f"🔢 <b>Количество:</b> {order.quantity or 1}\n"
        f"💰 <b>Сумма:</b> {order.price:.2f} ₽\n"
        f"📊 <b>Статус:</b> ✅ Выполнен\n"
        f"🕒 <b>Дата:</b> {_date_text(order.created_at)}"
    )


def _delivery_keyboard(order_id: int, delivery: str, support_url: str = "") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if _is_url(delivery):
        kb.button(text="🌐 Открыть активацию", url=delivery)
    else:
        kb.button(text="🌐 Открыть активацию", callback_data=f"order:activate:{order_id}")
    kb.button(text="📋 Скопировать код / данные", callback_data=f"order:copy:{order_id}")
    kb.button(text="📄 Скачать TXT", callback_data=f"order:txt:{order_id}")
    if support_url:
        kb.button(text=f"🆘 Помощь по заказу #{order_id}", url=support_url)
    kb.adjust(1)
    return kb.as_markup()


async def send_order_delivery(bot, order_id: int):
    """Send a consistent two-message receipt + delivery for completed orders."""
    async with SessionLocal() as session:
        row = await session.execute(
            select(Order, Product, User)
            .join(Product, Order.product_id == Product.id)
            .join(User, Order.user_id == User.id)
            .where(Order.id == order_id)
        )
        result = row.first()
        if not result:
            return False
        order, product, user = result
        if order.recipient_username:
            if order.status != "COMPLETED":
                return False
            from services.activations import completed_receipt
            await session.commit()
            return await completed_receipt(bot, order, user.telegram_id)
        if order.status != "COMPLETED":
            return False
        deliveries = await sold_items(session, order)
        if not deliveries:
            issue = await session.get(DeliveryIssue, order.id)
            if not issue or issue.state != "RESOLVED":
                return False
            support = await get_shop_setting(session, "shop_support_url")
            kb = InlineKeyboardBuilder()
            if support:
                kb.button(text="🆘 Помощь по заказу", url=support)
            await session.commit()
            await bot.send_message(user.telegram_id, _receipt_text(order, product)
                                   + "\n\nТовар передан лично администратором.",
                                   reply_markup=kb.as_markup() if support else None)
            return True
        delivery = deliveries[0]
        receipt = _receipt_text(order, product)
        is_link = all(_is_url(item) for item in deliveries)
        intro = ("🔑 <b>Данные по заказу " f"#{order.id}</b>\n\n")
        if len(deliveries) > 1:
            delivery_text = intro + "\n".join(
                f"{index}. " + (escape(item) if _is_url(item) else f"<code>{escape(item)}</code>")
                for index, item in enumerate(deliveries, 1)
            )
        else:
            delivery_text = intro + (escape(delivery) if is_link else f"<code>{escape(delivery)}</code>")
        support_url = (await get_shop_setting(session, "shop_support_url") or "").strip()
        keyboard = _delivery_keyboard(order.id, delivery, support_url)
        telegram_id = user.telegram_id

    await bot.send_message(telegram_id, receipt)
    await bot.send_message(telegram_id, delivery_text, reply_markup=keyboard, disable_web_page_preview=True)
    return True


async def send_order_txt(bot, order_id: int, telegram_id: int):
    async with SessionLocal() as session:
        row = await session.execute(
            select(Order, Product, User)
            .join(Product, Order.product_id == Product.id)
            .join(User, Order.user_id == User.id)
            .where(Order.id == order_id, User.telegram_id == telegram_id)
        )
        result = row.first()
        if not result:
            return False
        order, product, user = result
        deliveries = await sold_items(session, order)
        if not deliveries:
            return False
        content = (
            f"Заказ #{order.id}\n"
            f"Товар: {product.name}\n"
            f"Описание: {product.description or 'не указано'}\n"
            f"Количество: {order.quantity or 1}\n"
            f"Сумма: {order.price:.2f} RUB\n"
            f"Статус: Выполнен\n"
            f"Дата: {_date_text(order.created_at)}\n\n"
            f"Коды / ссылки активации:\n" + "\n".join(deliveries) + "\n"
        )
        filename = f"order_{order.id}.txt"
    document = BufferedInputFile(content.encode("utf-8"), filename=filename)
    await bot.send_document(telegram_id, document, caption=f"📄 Данные заказа #{order_id}")
    return True
