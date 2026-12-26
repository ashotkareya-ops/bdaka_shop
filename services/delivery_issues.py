"""Paid order exceptions. No method in this module ever purchases a product."""
import logging
from datetime import timedelta
from html import escape

from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select, update

from config.settings import settings
from database.engine import SessionLocal
from database.models import DeliveryIssue, DigitalKey, Order, Payment, Product, PurchaseNotice, User
from services.activations import PROVIDER_NAMES, star_amount
from services.delivery_data import good_batch
from services.shop_settings import get_shop_setting, normalize_telegram_url
from utils.timeutil import utcnow

log = logging.getLogger(__name__)
REASONS = {
    "old_template": "Ранее вместо товара выдан шаблон. Проверь историю переписки и закупок.",
    "balance": "Недостаточно средств на балансе поставщика.",
    "stock": "Поставщик сообщил, что товара не хватает.",
    "rejected": "Поставщик отклонил заказ. Сверь статус в личном кабинете.",
    "auth": "Поставщик не принял авторизацию. Проверь настройки доступа к API.",
    "limit": "Поставщик временно ограничил запросы.",
    "unknown": "Нет подтверждения от поставщика. Возможно, деньги уже списаны.",
    "waiting": "Поставщик принял заявку, но пока не подтвердил выдачу.",
    "invalid": "Вместо товара получена заглушка или некорректные данные.",
    "incomplete": "Количество кодов не совпало с заказом или часть данных отсутствует.",
    "duplicate": "Один из кодов уже есть в базе. Проверь, кому он принадлежит.",
    "local": "На локальном складе не хватает действительных ключей.",
    "mapping": "Нарушена привязка к поставщику. Проверь товар в каталоге.",
    "storage": "Не удалось сохранить ответ. Проверь списание и полученные данные у поставщика.",
    "supplier_error": "Поставщик вернул ошибку. Сверь статус закупки в личном кабинете.",
    "interrupted": "Бот перезапустился во время закупки. Результат нужно сверить у поставщика.",
}


async def buyer_card(db, order):
    try:
        support = normalize_telegram_url(await get_shop_setting(db, "shop_support_url"))
    except ValueError:
        support = ""
    kb = InlineKeyboardBuilder()
    if support:
        kb.button(text="🆘 Написать в поддержку", url=support)
    kb.button(text="📦 Мои покупки", callback_data="profile:purchases")
    kb.adjust(1)
    how = (f"Напишите в поддержку и укажите номер заказа <b>#{order.id}</b>. "
           "Мы проверим заказ и выдадим товар вручную." if support else
           "Заказ передан на ручную проверку. Администратор свяжется с вами в Telegram.")
    text = (f"✅ <b>Оплата заказа #{order.id} прошла успешно.</b>\n\n"
            "Извините, нам не удалось выдать товар автоматически. "
            f"{how}\n\n<b>Повторно оплачивать заказ не нужно.</b> Спасибо за терпение!")
    return text, kb.as_markup()


async def load(db, oid, *, lock=False):
    # Lock in the same order as the payment callback. Do not hold locks during Telegram requests.
    pq = select(Payment).where(Payment.order_id == oid).order_by(Payment.id.desc())
    payment = await db.scalar(pq.with_for_update() if lock else pq)
    order = await db.get(Order, oid, with_for_update=lock, populate_existing=lock)
    issue = await db.get(DeliveryIssue, oid, with_for_update=lock, populate_existing=lock)
    if not issue or not order or order.recipient_username:
        return None
    product = await db.get(Product, order.product_id)
    user = await db.get(User, order.user_id)
    if not product or not user:
        return None
    return order, issue, product, user, payment


def payment_ok(data):
    order, issue, _, _, payment = data
    # Internal wallet purchases in the original bot have a PURCHASE transaction only.
    if issue.state in {"REVIEW", "ARCHIVED"}:
        return False
    return payment is None or (payment.status == "CONFIRMED" and payment.user_id == order.user_id
                                and round(payment.amount, 2) == round(order.price, 2))


def admin_card(data, viewer, *, confirm=False):
    order, issue, product, user, payment = data
    oid = order.id
    kb = InlineKeyboardBuilder()
    def button(text, action):
        kb.button(text=text, callback_data=f"issue:{action}:{oid}")
    method = (PROVIDER_NAMES.get(payment.provider, "Платёж") if payment else
              ("Баланс магазина" if issue.telegram else "Партнёрский API"))
    amount = (f"{star_amount(order.price)} ⭐" if payment and payment.provider == "telegram_stars"
              else f"{order.price:.2f} ₽")
    paid = "Оплачено" if payment_ok(data) else "Нужна проверка оплаты"
    text = (f"🚨 <b>Проблема с выдачей · заказ #{oid}</b>\n"
            f"{paid} · {method} · {amount}\n"
            f"📦 {escape(product.name)} × {order.quantity}\n"
            f"Причина — <b>{REASONS.get(issue.reason, REASONS['unknown'])}</b>\n")
    if product.supplier_name:
        text += f"Поставщик — {escape(product.supplier_name)} · товар {product.supplier_product_id}\n"
    if order.supplier_order_id:
        text += f"Заказ поставщика — <code>{escape(order.supplier_order_id)}</code>\n"
    elif issue.historical and not order.idempotency_key:
        text += "Данные взяты с локального склада. Запроса на закупку в этом заказе нет.\n"
    if issue.telegram:
        name = f"@{escape(user.username)}" if user.username else "без @username"
        text += f"👤 {name} · Telegram ID <code>{user.telegram_id}</code>\n"
        kb.button(text="👤 Открыть профиль покупателя", url=f"tg://user?id={user.telegram_id}")
    if issue.state == "REVIEW":
        text += "\nСтарый заказ. Нет однозначной привязки оплаты. Сверь транзакции и переписку вручную. " \
                "Бот не будет закупать или отправлять товар."
        button("Сверил вручную · убрать из списка", "archive")
    elif issue.state == "RESOLVED":
        text += "\n✅ Заказ выполнен. Повторная выдача заблокирована."
    elif not issue.telegram:
        text += "\nСверь заказ в партнёрском API. Автоповтор отключён."
    elif not payment_ok(data):
        text += "\nПроверка платежа не пройдена. Выдача заблокирована."
    elif not issue.owner or issue.owner not in settings.admins:
        text += "\nСначала проверь списание и статус у поставщика. Бот не повторит закупку."
        button("🙋 Взять в работу", "take")
    elif issue.owner != viewer:
        text += f"\n🛠 Уже в работе у администратора <code>{issue.owner}</code>."
    elif confirm:
        text += "\nТовар уже передан покупателю лично? Бот закроет заказ без отправки кода."
        button("✅ Да, товар передан лично", "done")
        button("⬅️ Назад", "open")
    else:
        text += "\n🛠 В работе у вас. Перед ручной выдачей проверьте списание у поставщика."
        button("✉️ Написать через бота", "write")
        button("🔑 Выдать код или ссылку", "key")
        button("✅ Я уже выдал лично", "confirm")
        button("↩️ Вернуть в очередь", "release")
    kb.button(text="📋 Проблемы выдачи", callback_data="issue:list:0")
    kb.adjust(1)
    return text, kb.as_markup()


async def notify(bot, oid, *, buyer=True):
    async with SessionLocal() as db:
        data = await load(db, oid)
        if not data or data[1].state != "OPEN":
            return
        order, issue, *_ = data
        user_card = await buyer_card(db, order) if buyer and issue.telegram and not issue.historical else None
        await db.commit()
    if user_card:
        try:
            await bot.send_message(data[3].telegram_id, user_card[0], reply_markup=user_card[1])
        except Exception:
            log.warning("Buyer notification failed on order %s", oid)
            unreachable = True
        else:
            unreachable = False
    else:
        unreachable = False
    sent = False
    for admin in settings.admins:
        text, markup = admin_card(data, admin)
        if unreachable:
            text += "\n⚠️ Telegram не доставил сообщение покупателю."
        try:
            await bot.send_message(admin, text, reply_markup=markup, disable_web_page_preview=True)
            sent = True
        except Exception:
            # Some accounts disallow tg://user links. Queue and bot relay remain usable.
            try:
                await bot.send_message(admin, text + "\nОткрой /admin → Проблемы выдачи.")
                sent = True
            except Exception:
                log.warning("Admin notification failed on order %s", oid)
    if sent:
        async with SessionLocal() as db:
            await db.execute(update(DeliveryIssue).where(DeliveryIssue.order_id == oid).values(notified=True))
            await db.commit()


async def flag(bot, oid, reason, supplier_ref=None):
    async with SessionLocal() as db:
        order = await db.get(Order, oid, with_for_update=True)
        issue = await db.get(DeliveryIssue, oid, with_for_update=True)
        if not order or order.status != "PROCESSING" or not issue or issue.state != "WAITING":
            return
        if supplier_ref:
            order.supplier_order_id = str(supplier_ref)[:120]
        issue.state, issue.reason = "OPEN", reason
        await db.commit()
    await notify(bot, oid)


async def resume(bot):
    # Startup only. A separate worker may still be polling a recent purchase.
    async with SessionLocal() as db:
        rows = (await db.execute(select(DeliveryIssue.order_id, DeliveryIssue.state, DeliveryIssue.created_at)
                .where(DeliveryIssue.state.in_(["WAITING", "OPEN"]), DeliveryIssue.notified.is_(False))
                .order_by(DeliveryIssue.order_id))).all()
    for oid, state, since in rows:
        if state == "OPEN":
            await notify(bot, oid, buyer=False)
        elif since <= utcnow() - timedelta(minutes=5):
            await flag(bot, oid, "interrupted")
        else:
            # One delayed check after a restart. No periodic database polling.
            import asyncio
            delay = (since + timedelta(minutes=5) - utcnow()).total_seconds()
            asyncio.get_running_loop().call_later(max(delay, 0), lambda num=oid:
                asyncio.create_task(flag(bot, num, "interrupted")))


async def resolve(db, data, admin, codes=None):
    """Call after load(lock=True). Commit once, before receipts or sales-channel messages."""
    order, issue, product, user, payment = data
    if (not issue.telegram or issue.owner != admin or admin not in settings.admins
            or issue.state != "OPEN" or order.status != "PROCESSING" or not payment_ok(data)):
        raise ValueError("Заявка закрыта, не взята в работу или платёж требует проверки.")
    if codes is not None:
        if not good_batch(codes, order.quantity):
            raise ValueError("Проверь количество и формат кодов.")
        if await db.scalar(select(DigitalKey.id).where(DigitalKey.code.in_(codes))):
            raise ValueError("Один из кодов уже есть в базе.")
        if await db.scalar(select(DigitalKey.id).where(DigitalKey.order_id == order.id, DigitalKey.status == "SOLD")):
            raise ValueError("У заказа уже есть выданные данные. Сверь комплект и передай товар лично.")
        db.add_all([DigitalKey(order_id=order.id, product_id=product.id, code=v, status="SOLD") for v in codes])
    issue.state, issue.resolved_at = "RESOLVED", utcnow()
    order.status = "COMPLETED"
    if not issue.historical:
        await db.execute(update(User).where(User.id == user.id).values(purchase_count=User.purchase_count + 1))
    from services.review_publisher import queue_notice
    if not issue.historical and not await db.get(PurchaseNotice, order.id):
        await queue_notice(db, order, product)
    await db.commit()
