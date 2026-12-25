"""Admin tools for the one thing that must never silently fail: a paid order that was not delivered."""
import logging
from html import escape

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import select

from admin.permissions import is_admin_id
from config.constants import OrderStatus
from database.models.order import Order
from database.models.payment import Payment
from database.models.product import Product
from database.models.user import User

router = Router()
log = logging.getLogger(__name__)


def _order_id(message: Message) -> int | None:
    parts = (message.text or "").split()
    if len(parts) == 2 and parts[1].lstrip("#").isdigit():
        return int(parts[1].lstrip("#"))
    return None


@router.message(Command("stuck"))
async def stuck_orders(message: Message, session):
    if not message.from_user or not is_admin_id(message.from_user.id):
        return
    rows = (await session.execute(
        select(Order.id, Order.status, Order.created_at, Product.name, User.telegram_id)
        .join(Product, Product.id == Order.product_id).join(User, User.id == Order.user_id)
        .where(Order.status.in_([OrderStatus.PAID.value, OrderStatus.PROCESSING.value]),
               (Order.recipient_username.is_(None)) | (Order.status == OrderStatus.PAID.value))
        .order_by(Order.id.desc()).limit(30)
    )).all()
    if not rows:
        await message.answer("✅ Зависших оплаченных заказов нет. Ручная выдача — в /admin → Оплаченные активации.")
        return
    lines = [f"#{oid} · {status} · {escape(name[:30])} · tg {tg} · {created:%d.%m %H:%M}"
             for oid, status, created, name, tg in rows]
    await message.answer("<b>Оплачены, но не выданы:</b>\n" + "\n".join(lines)
                         + "\n\nPAID ожидают автоматической обработки.\n"
                           "PROCESSING требует ручной проверки (поставщик/склад).")


@router.message(Command("resend"))
async def resend_delivery(message: Message, session):
    if not message.from_user or not is_admin_id(message.from_user.id):
        return
    order_id = _order_id(message)
    if order_id is None:
        await message.answer("Формат: /resend ORDER_ID")
        return
    order = await session.get(Order, order_id)
    if not order or order.status != OrderStatus.COMPLETED.value:
        await message.answer("Заказ не найден или не в статусе COMPLETED (нечего отправлять).")
        return
    from services.order_delivery import send_order_delivery
    try:
        ok = await send_order_delivery(message.bot, order_id)
    except Exception as exc:
        log.exception("Resend failed for order %s", order_id)
        await message.answer(f"Не удалось отправить: {escape(str(exc)[:300])}")
        return
    await message.answer("✅ Данные заказа отправлены покупателю." if ok
                         else "Не удалось отправить: у заказа нет данных или покупатель заблокировал бота.")


@router.message(Command("checkpay"))
async def check_payment_admin(message: Message, session):
    if not message.from_user or not is_admin_id(message.from_user.id):
        return
    order_id = _order_id(message)
    if order_id is None:
        await message.answer("Формат: /checkpay ORDER_ID")
        return
    payment = await session.scalar(select(Payment).where(Payment.order_id == order_id))
    order = await session.get(Order, order_id)
    if not payment or not order:
        await message.answer("Заказ или платёж не найдены.")
        return
    provider, external_id = payment.provider, payment.external_id
    before = f"заказ {order.status}, платёж {payment.status}"
    await session.rollback()
    try:
        if provider == "platega" and external_id:
            from payments.providers.platega import PlategaClient
            from services.payment_service import apply_platega_state
            state = await PlategaClient().get_transaction(external_id)
            remote = await apply_platega_state(state, external_id, message.bot)
        elif provider == "cryptobot" and external_id:
            from payments.providers.cryptobot import CryptoBotClient
            from services.payment_service import process_cryptobot_invoice
            invoice = await CryptoBotClient().get_invoice(external_id)
            remote = str((invoice or {}).get("status") or "?")
            if invoice:
                await process_cryptobot_invoice(invoice, message.bot)
        else:
            remote = "проверка недоступна для этого способа"
    except Exception as exc:
        log.exception("Admin payment check failed for order %s", order_id)
        await message.answer(f"Ошибка проверки: {escape(str(exc)[:400])}")
        return
    fresh = await session.get(Order, order_id, populate_existing=True)
    await message.answer(
        f"Заказ #{order_id} ({provider})\nДо проверки: {before}\n"
        f"Статус у провайдера: <b>{escape(str(remote))}</b>\nСейчас: заказ <b>{fresh.status}</b>")
