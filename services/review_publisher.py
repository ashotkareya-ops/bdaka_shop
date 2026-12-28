"""Publish real completed purchases only. No recurring scans and no historical backfill."""
from datetime import timedelta, timezone
from html import escape
import logging
import re

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
                                TelegramRetryAfter)
from sqlalchemy import and_, or_, select, update

from config.settings import FORUM_CHAT, REVIEWS_THREAD_ID, REVIEWS_URL, settings
from database.engine import SessionLocal
from database.models.category import Category
from database.models.order import Order
from database.models.product import Product
from database.models.purchase_notice import PurchaseNotice
from utils.timeutil import utcnow

log = logging.getLogger(__name__)
# Kept for older imports. All public posts explicitly target the reviews topic.
CHANNEL = FORUM_CHAT
MSK = timezone(timedelta(hours=3), "MSK")
STALE_AFTER = timedelta(minutes=5)
_DURATION = re.compile(r"^[^\w]*\d+\s*(?:мес(?:яц(?:а|ев)?)?|дн(?:я|ей)?|год[а]?|лет|mo(?:nths?)?|days?|years?)\.?\s*$", re.I)


async def queue_notice(session, order, product=None):
    """Call once in the same transaction that changes a locked order to COMPLETED."""
    if order.status != "COMPLETED":
        raise ValueError("Cannot queue an unfulfilled order")
    title = order.activation_title or (product.name if product else "")
    if not title or _DURATION.fullmatch(title.strip()):
        row = (await session.execute(
            select(Product.name, Category.name).join(Category, Product.category_id == Category.id)
            .where(Product.id == order.product_id)
        )).first()
        if row:
            title = title or row[0]
            if _DURATION.fullmatch(title.strip()):
                title = f"{row[1]} · {title}"
    session.add(PurchaseNotice(order_id=order.id, title=(title or "Товар")[:320],
                               quantity=order.quantity or 1, completed_at=utcnow()))


def render_notice(notice):
    # The DB stores naive UTC values. UTC+3 also works on Windows without IANA tzdata.
    when = notice.completed_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(MSK)
    title = escape(" ".join(notice.title.split()))
    return (
        "<blockquote>📦 <b>New Purchase!</b>\n\n"
        f"👤 ID: <code>{escape(notice.public_id)}</code>\n"
        f"🛍 Product: <b>{title}</b>\n"
        f"🟢 Quantity: <b>{notice.quantity}</b>\n"
        f"⏳ Time: <b>{when:%d-%m-%Y %H:%M} MSK</b></blockquote>"
    )


def retryable():
    return or_(PurchaseNotice.state.in_(("PENDING", "FAILED", "UNKNOWN")),
               and_(PurchaseNotice.state == "SENDING",
                    PurchaseNotice.attempted_at < utcnow() - STALE_AFTER))


async def _claim(order_id, retry_attempt):
    """Atomic across retries and multiple bot processes. Never hold a DB lock during HTTP."""
    condition = (PurchaseNotice.state == "PENDING" if retry_attempt is None
                 else and_(retryable(), PurchaseNotice.attempts == retry_attempt))
    async with SessionLocal() as db:
        item = await db.scalar(
            update(PurchaseNotice)
            .where(PurchaseNotice.order_id == order_id, condition,
                   select(Order.id).where(Order.id == order_id, Order.status == "COMPLETED").exists())
            .values(state="SENDING", attempted_at=utcnow(), attempts=PurchaseNotice.attempts + 1)
            .returning(PurchaseNotice)
        )
        await db.commit()
        return item


async def _record(notice, state, message_id=None):
    async with SessionLocal() as db:
        await db.execute(
            update(PurchaseNotice)
            .where(PurchaseNotice.order_id == notice.order_id, PurchaseNotice.state == "SENDING",
                   PurchaseNotice.attempts == notice.attempts)
            .values(state=state, message_id=message_id)
        )
        await db.commit()


async def _warn_admins(bot, order_id, problem):
    for admin in settings.admins:
        try:
            await bot.send_message(
                admin, f"⚠️ Публикация заказа #{order_id} в теме reviews\n{REVIEWS_URL}\n{problem}\n"
                "Заказ уже выполнен. Открой /admin → Публикации покупок."
            )
        except Exception:
            log.warning("Could not send purchase log warning to an administrator")


def _rejection_message(exc):
    if isinstance(exc, TelegramRetryAfter):
        return f"Повтори через {exc.retry_after} сек."
    reason = str(exc).casefold().replace("_", " ")
    if "topic closed" in reason or "topic is closed" in reason or "thread is closed" in reason:
        return "Тема reviews закрыта для бота. Проверь права бота или возобнови тему и повтори отправку."
    if "thread not found" in reason or "topic deleted" in reason or "topic not found" in reason:
        return f"Telegram не нашёл тему reviews №{REVIEWS_THREAD_ID}. Проверь ссылку и номер темы."
    return f"Telegram отклонил публикацию. Проверь права администратора у бота в {FORUM_CHAT} и доступ к теме reviews."


async def publish_purchase_notice(bot, order_id: int, *, retry_attempt=None) -> bool:
    """Never re-send an uncertain Telegram request automatically or undo a completed sale."""
    try:
        item = await _claim(order_id, retry_attempt)
        if item is None:
            return False
        try:
            # No fallback to General, even on a closed or deleted topic.
            result = await bot.send_message(
                chat_id=FORUM_CHAT, message_thread_id=REVIEWS_THREAD_ID, text=render_notice(item),
                parse_mode="HTML", disable_web_page_preview=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter) as exc:
            await _record(item, "FAILED")
            log.warning("Reviews topic rejected order %s (%s)", order_id, type(exc).__name__)
            await _warn_admins(bot, order_id, _rejection_message(exc))
            return False
        except Exception as exc:
            await _record(item, "UNKNOWN")
            log.warning("Uncertain Telegram delivery for order %s (%s)", order_id, type(exc).__name__)
            await _warn_admins(bot, order_id, f"Нет подтверждения от Telegram. Сначала проверь ID {item.public_id} в теме reviews.")
            return False
        await _record(item, "SENT", getattr(result, "message_id", None))
        log.info("Purchase notice published for order %s", order_id)
        return True
    except Exception:
        log.exception("Could not persist publication status for order %s", order_id)
        await _warn_admins(bot, order_id, "Не удалось проверить статус. Сверь публикацию в теме reviews.")
        return False


async def resume_pending_notices(bot):
    """One startup read for crashes between commit and send. Never replay a sent or uncertain post."""
    async with SessionLocal() as db:
        ids = (await db.scalars(
            select(PurchaseNotice.order_id).join(Order, Order.id == PurchaseNotice.order_id)
            .where(PurchaseNotice.state == "PENDING", Order.status == "COMPLETED")
            .order_by(PurchaseNotice.completed_at)
        )).all()
    for order_id in ids:
        await publish_purchase_notice(bot, order_id)
