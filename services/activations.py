"""One Telegram recipient per paid order. No background polling or automatic gifting."""
import logging
import math
from decimal import Decimal, ROUND_CEILING
import re
from html import escape

from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from config.settings import settings
from database.models.category import Category
from database.models.order import Order
from database.models.payment import Payment
from database.models.user import User

log = logging.getLogger(__name__)
RUB_PER_STAR = 0.95
MIN_UNITS, MAX_UNITS = 50, 1_000_000
PACKS = (50, 100, 250, 500, 1000)
UNITS_PROMPT = "Пришлите @username получателя звёзд."
DEFAULT_PROMPT = (
    "Введите @username получателя Telegram Premium. Можно указать себя или друга. "
    "Проверьте имя перед оплатой. После оплаты администратор активирует подписку вручную."
)
SHOP_PROMPT = "Введите @username получателя. Проверьте имя перед оплатой. Заказ обработает администратор."
PROVIDER_NAMES = {"balance": "Баланс магазина", "telegram_stars": "Telegram Stars",
                  "platega": "Карта / СБП", "cryptobot": "Crypto Bot"}


def star_amount(rubles):
    return math.ceil(float(rubles) / RUB_PER_STAR)


def username(value):
    """Only accept one handle, never an arbitrary URL, phone number or access code."""
    name = value.strip().removeprefix("@")
    if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{2,30}[a-zA-Z0-9]", name):
        return name
    return None


def valid_quantity(product, quantity):
    if type(quantity) is not int:
        return False
    return MIN_UNITS <= quantity <= MAX_UNITS if product.activation_quantity else quantity == 1


def pack_total(rate, quantity):
    """The rate is per 1,000 units. Round only the final quote upwards to a whole rouble."""
    if type(quantity) is not int or not MIN_UNITS <= quantity <= MAX_UNITS:
        raise ValueError("Invalid number of Stars")
    return int((Decimal(str(rate)) * quantity / 1000).to_integral_value(rounding=ROUND_CEILING))


def activation_total(product, quantity):
    if not valid_quantity(product, quantity):
        raise ValueError("Invalid quantity for this product")
    return pack_total(product.price, quantity) if product.activation_quantity else product.price


def activation_price(product, quantity=1):
    total = activation_total(product, quantity)
    if product.activation_stars_only:
        return f"{star_amount(total)} ⭐"
    return f"{total} ₽" if product.activation_quantity else f"{total:.2f} ₽"


def quantity_line(order):
    return f"Количество: <b>{order.quantity} ⭐</b>\n" if (order.quantity or 1) > 1 else ""


def snapshot(product):
    return dict(product_id=product.id, category_id=product.category_id, name=product.name,
                price=product.price, prompt=product.activation_prompt, stars=product.activation_stars_only,
                quantity_enabled=bool(product.activation_quantity))


async def available(session, product):
    if (not product or not product.activation_prompt or not product.is_active
            or product.supplier_name or not 0 < product.price < float("inf") or not settings.admins):
        return False
    return bool(await session.scalar(select(Category.is_active).where(Category.id == product.category_id)))


def payment_valid(payment, order):
    return bool(payment and payment.status == "CONFIRMED" and payment.user_id == order.user_id
                and payment.order_id == order.id and payment.provider in PROVIDER_NAMES
                and round(payment.amount, 2) == round(order.price, 2))


async def load_card(session, order_id, *, lock=False):
    # Same lock order as the provider callbacks. Never wait for Telegram under a row lock.
    q = select(Payment).where(Payment.order_id == order_id)
    oq = select(Order).where(Order.id == order_id, Order.recipient_username.is_not(None))
    if lock:
        q, oq = q.with_for_update(), oq.with_for_update()
    payment = await session.scalar(q)
    order = await session.scalar(oq)
    if not order or order.status not in {"PROCESSING", "COMPLETED"} or not payment_valid(payment, order):
        return None
    buyer = await session.get(User, order.user_id)
    return (order, buyer, payment) if buyer else None


def admin_card(order, buyer, payment, *, confirm=False, viewer=None):
    who = f"@{escape(buyer.username)}" if buyer.username else escape(buyer.full_name or "Без username")
    amount = f"{order.price:.2f} ₽"
    if payment.provider == "telegram_stars":
        amount = f"{star_amount(order.price)} ⭐"
    text = (
        f"⭐ <b>Активация · заказ #{order.id}</b>\n"
        f"✅ Оплачено · {amount} · {PROVIDER_NAMES[payment.provider]}\n"
        f"Товар: <b>{escape(order.activation_title or 'Подписка')}</b>\n\n"
        f"{quantity_line(order)}"
        f"🎁 Получатель: <code>@{escape(order.recipient_username)}</code>\n"
        f"Покупатель: {who} · <code>{buyer.telegram_id}</code>\n"
    )
    bulk = (order.quantity or 1) > 1
    kb = InlineKeyboardBuilder()
    if order.status == "COMPLETED":
        text += "\n✅ Выполнено."
    elif not order.activation_by or order.activation_by not in settings.admins:
        text += ("\nВозьми заказ в работу. Перед отправкой сверь количество и получателя." if bulk
                 else "\nВозьми заказ в работу перед активацией. Сверь получателя в Telegram.")
        kb.button(text="🙋 Взять в работу", callback_data=f"activate:take:{order.id}")
    elif viewer != order.activation_by:
        text += f"\nУже в работе у администратора <code>{order.activation_by}</code>. Не активируй повторно."
    elif confirm:
        text += (f"\nВы уже отправили {order.quantity} ⭐ получателю? Бот только подтвердит выдачу." if bulk
                 else "\nПодписка уже активирована вручную? Бот только отметит заказ выполненным и сообщит покупателю.")
        kb.button(text="✅ Да, подтвердить выдачу", callback_data=f"activate:done:{order.id}")
        kb.button(text="⬅️ Назад", callback_data=f"activate:open:{order.id}")
    else:
        text += f"\nВ работе у администратора <code>{order.activation_by}</code>."
        kb.button(text="👤 Открыть получателя", url=f"https://t.me/{order.recipient_username}")
        kb.button(text="✅ Звёзды отправлены" if bulk else "✅ Я активировал", callback_data=f"activate:confirm:{order.id}")
        kb.button(text="↩️ Вернуть в очередь", callback_data=f"activate:release:{order.id}")
    kb.button(text="📋 К активациям", callback_data="activate:list:0")
    kb.adjust(1)
    return text, kb.as_markup()


async def _send(bot, chat_id, text, **kwargs):
    try:
        await bot.send_message(chat_id, text, disable_web_page_preview=True, **kwargs)
        return True
    except Exception:
        log.warning("Activation message not delivered to chat %s", chat_id)
        return False


async def queue_paid(session, order, buyer, bot):
    """Called under the PAID order lock. A retry finds PROCESSING and skips this branch."""
    payment = await session.scalar(select(Payment).where(Payment.order_id == order.id))
    if not payment_valid(payment, order):
        log.warning("Activation #%s waiting for verified payment", order.id)
        return
    order.status = "PROCESSING"
    text, markup = admin_card(order, buyer, payment)
    await session.commit()
    for admin in settings.admins:
        await _send(bot, admin, text, reply_markup=markup)
    await _send(bot, buyer.telegram_id,
                f"✅ <b>Заказ #{order.id} оплачен</b>\n{escape(order.activation_title)}\n"
                f"{quantity_line(order)}Получатель: <code>@{escape(order.recipient_username)}</code>\n\n"
                "Заказ передан администратору. Сообщим в этом чате о выполнении заказа. "
                "Статус доступен в /purchases.")


async def completed_receipt(bot, order, telegram_id):
    if (order.quantity or 1) > 1:
        return await _send(bot, telegram_id,
                           f"✅ <b>Выдача подтверждена · заказ #{order.id}</b>\n"
                           f"{escape(order.activation_title or 'Telegram Stars')}\n{quantity_line(order)}"
                           f"Получатель: <code>@{escape(order.recipient_username)}</code>\n\n"
                           "Проверьте баланс звёзд у получателя. Вопросы по оплате — /paysupport.")
    return await _send(bot, telegram_id,
                       f"✅ <b>Активация выполнена · заказ #{order.id}</b>\n"
                       f"{escape(order.activation_title or 'Подписка')}\n"
                       f"{quantity_line(order)}Получатель: <code>@{escape(order.recipient_username)}</code>\n\n"
                       "Проверьте подписку у получателя. Вопросы по оплате — /paysupport.")
