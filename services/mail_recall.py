"""Recall confirmed outgoing copies by the shop's existing delivery receipts.

Always lock the mailing before its recipients. Mail.due is the next wake-up or
the expiry of the in-flight delete lease. Delivery.changed stays the original
send time throughout retries. No SQL lock survives the call to Telegram.
"""
from datetime import timedelta
import logging

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
                                TelegramRetryAfter, TelegramAPIError)
from sqlalchemy import select, update, delete, func
from database.models.mailing import MailRecall
from services import mailing as mail
from services.mailing import Mail, Delivery
from utils.timeutil import utcnow

log = logging.getLogger(__name__)
WINDOW = timedelta(hours=48)
STALE = timedelta(minutes=3)
FIRST = ("queued", "paused", "stopped", "done")
VISIBLE = (*FIRST, "recalling", "recalled")
MAX_ATTEMPTS = 4


async def visible(db, uid, mid, version=None, *, lock=False):
    if not mail.admin(uid) or not 0 < mid < 2**31:
        raise PermissionError()
    m = await db.get(Mail, mid, with_for_update=lock, populate_existing=True)
    if not m or m.bot_id != mail.bot_id() or m.state not in VISIBLE:
        raise PermissionError()
    if version is not None and m.version != version:
        raise ValueError("Статус изменился. Открой рассылку заново через /broadcast.")
    return m


async def start(db, uid, mid, version):
    """Called only after the open private confirmation is checked by the handler."""
    if not mail.admin(uid):
        raise PermissionError()
    if not mail.owner(uid):
        # Also validate the delegated role in the database, even if a process
        # cached an older roster. Older releases without teams only have owners.
        from database.models.shop_admin import ShopAdmin
        permission = await db.get(ShopAdmin, (mail.bot_id(), uid), populate_existing=True,
                                  with_for_update=True)
        if permission is None:
            raise PermissionError()
    m = await visible(db, uid, mid, version, lock=True)
    now = utcnow()
    if m.state == "recalled":
        job = await db.get(MailRecall, mid, populate_existing=True, with_for_update=True)
        if not job:
            raise ValueError("Нет записи об отзыве.")
        # An explicit retry may touch failed deletions only. Successfully
        # removed, absent, unconfirmed and expired copies stay terminal.
        changed = await db.execute(update(Delivery).where(
            Delivery.mail_id == mid, Delivery.state == "del_failed",
            Delivery.changed > now - WINDOW, Delivery.message_id > 0
        ).values(state="sent").returning(Delivery.telegram_id))
        if changed.first() is None:
            raise ValueError("Нет доступных сообщений для повторного удаления.")
        job.requested_by, job.requested_at = uid, now
        job.finished_at, job.attempts = None, 0
        job.generation += 1
    elif m.state in FIRST:
        db.add(MailRecall(mail_id=mid, requested_by=uid, requested_at=now))
    else:
        raise ValueError("Отзыв уже идёт.")
    # A claim already in flight will be handled when its receipt arrives.
    # No new send can be claimed or resumed after this transition.
    m.state, m.due, m.note = "recalling", now, ""
    m.version += 1
    await db.commit()
    return m


async def claim(db, m, now):
    job = await db.get(MailRecall, m.id, populate_existing=True, with_for_update=True)
    if job is None:
        raise RuntimeError("Missing recall job")
    # At most one outstanding delete per campaign. Reclaim a stale lease or
    # retry a temporary failure before moving to the next recipient.
    row = await db.scalar(select(Delivery).where(
        Delivery.mail_id == m.id, Delivery.state.in_(("deleting", "sent"))
    ).order_by(Delivery.state, Delivery.telegram_id).limit(1).with_for_update())
    if row:
        if not row.message_id or row.message_id <= 0 or row.telegram_id <= 0:
            row.state = "no_id"
        elif row.changed <= now - WINDOW:
            # Expire the rest in one pass for older completed campaigns.
            await db.execute(update(Delivery).where(Delivery.mail_id == m.id,
                Delivery.state.in_(("sent","deleting")), Delivery.changed <= now - WINDOW
            ).values(state="expired"))
        elif row.state == "deleting" and job.attempts >= MAX_ATTEMPTS:
            row.state = "del_failed"
        else:
            row.state = "deleting"
            m.due = now + STALE
            job.attempts += 1
            job.generation += 1
            task = ("remove", m.id, row.telegram_id, row.message_id, job.generation, job.attempts)
            await db.commit()
            return task
        job.attempts = 0
        m.due = now
        await db.commit()
        return ("skip",)
    await db.execute(update(Delivery).where(Delivery.mail_id == m.id,
        Delivery.state == "sending", Delivery.changed <= now - STALE
    ).values(state="unknown", changed=now))
    since = await db.scalar(select(func.min(Delivery.changed)).where(
        Delivery.mail_id == m.id, Delivery.state == "sending"))
    if since:
        m.due = since + STALE + timedelta(seconds=1)
        await db.commit()
        return ("skip",)
    m.state = "recalled"
    m.due = None
    m.version += 1
    m.finished = m.finished or now
    job.finished_at = now
    note = f"🧹 <b>Отзыв рассылки #{m.id} завершён</b>\n\n" + await mail.progress(db,m)
    targets = tuple(dict.fromkeys((job.requested_by, m.author)))
    # The worker holds this campaign's row lock. Only purge the campaign
    # currently being recalled, with a complete set of conclusive outcomes.
    # Preserve uncertain sends for late receipts and errors for manual retries.
    clear_states = ("removed", "absent", "waiting", "skip", "blocked", "failed")
    total, clear = (await db.execute(select(
        func.count(), func.count().filter(Delivery.state.in_(clear_states))
    ).select_from(Delivery).where(Delivery.mail_id == m.id))).one()
    if total == clear == m.total and m.bot_id == mail.bot_id():
        # Explicit child cleanup works even with SQLite foreign keys disabled.
        # All three deletions commit or roll back together, before notification.
        await db.execute(delete(Delivery).where(Delivery.mail_id == m.id))
        await db.delete(job)
        await db.flush()
        await db.delete(m)
        note += "\n\nРассылка и её служебные записи удалены из базы."
    else:
        note += "\n\nКарточка сохранена для проверки. Удаление подтверждено не для всех."
    await db.commit()
    return ("recalled", targets, note)


async def finish(db, mid, uid, message_id, generation, outcome, delay):
    m = await db.get(Mail, mid, populate_existing=True, with_for_update=True)
    if not m or m.bot_id != mail.bot_id() or m.state != "recalling":
        return
    job = await db.get(MailRecall, mid, populate_existing=True, with_for_update=True)
    if not job or job.generation != generation:
        return
    row = await db.get(Delivery, (mid, uid), with_for_update=True, populate_existing=True)
    if not row or row.state != "deleting" or row.message_id != message_id:
        return
    if outcome == "retry" and job.attempts < MAX_ATTEMPTS:
        m.due = utcnow() + timedelta(seconds=delay)
    else:
        row.state = "del_failed" if outcome == "retry" else outcome
        job.attempts = 0
        m.due = utcnow() + timedelta(seconds=delay if outcome == "retry" else 0)
    await db.commit()


async def remove(bot, uid, message_id, attempt):
    # Repeating deleteMessage for this exact private-chat message is safe.
    try:
        ok = await bot.delete_message(chat_id=uid, message_id=message_id)
        return ("removed" if ok is True else "del_failed", 0)
    except TelegramRetryAfter as exc:
        return "retry", max(1, int(exc.retry_after)+1)
    except (TelegramBadRequest, TelegramNotFound) as exc:
        if "message to delete not found" in str(exc).lower():
            return "absent", 0
        return "del_failed", 0
    except TelegramForbiddenError:
        return "del_failed", 0
    except (TelegramAPIError, TimeoutError, OSError):
        return "retry", min(30, 2 ** attempt)
    except Exception as exc:
        log.warning("Mail removal not confirmed (%s)", type(exc).__name__)
        return "del_failed", 0
