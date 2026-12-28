"""One event-driven newsletter worker. Never hold a DB lock during Telegram I/O."""
import asyncio
import contextlib
from datetime import timedelta
import logging
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
                                TelegramRetryAfter, TelegramAPIError)
from sqlalchemy import select, func, update

from database.engine import SessionLocal
from services import mailing as service, mail_recall as recall
from services.mailing import Mail, Delivery
from utils.timeutil import utcnow

log=logging.getLogger(__name__)
INTERVAL=0.15
STALE=recall.STALE
ACTIVE=("queued", "recalling")
_signal=None
_task=None


def wake():
    if _signal is not None:
        _signal.set()


async def claim(db):
    now=utcnow()
    m=await db.scalar(select(Mail).where(Mail.bot_id==service.bot_id(),Mail.state.in_(ACTIVE),
        Mail.due<=now).order_by(Mail.due,Mail.id).limit(1).with_for_update(skip_locked=True))
    if not m:
        next_due=await db.scalar(select(func.min(Mail.due)).where(
            Mail.bot_id==service.bot_id(),Mail.state.in_(ACTIVE)))
        return ("wait",max(0.5,(next_due-now).total_seconds()) if next_due else None)
    if m.state=="recalling":
        return await recall.claim(db,m,now)
    if not service.owner(m.author):
        m.state="paused"
        m.note="Нет действующего владельца для этой рассылки."
        m.version+=1
        await db.commit()
        return ("skip",)
    recipient=await db.scalar(select(Delivery).where(Delivery.mail_id==m.id,
        Delivery.state=="waiting").order_by(Delivery.telegram_id).limit(1).with_for_update())
    if not recipient:
        # A terminated process may have sent a message without recording its reply.
        # We never replay an uncertain delivery.
        await db.execute(update(Delivery).where(Delivery.mail_id==m.id,
            Delivery.state=="sending",Delivery.changed<now-STALE).values(state="unknown",changed=now))
        earliest=await db.scalar(select(func.min(Delivery.changed)).where(
            Delivery.mail_id==m.id,Delivery.state=="sending"))
        if earliest:
            m.due=earliest+STALE+timedelta(seconds=1)
            await db.commit()
            return ("skip",)
        m.state="done"
        m.finished=now
        m.version+=1
        report=f"✅ <b>Рассылка #{m.id} завершена</b>\n\n"+await service.progress(db,m)
        await db.commit()
        return ("report",m.author,report)
    uid=recipient.telegram_id
    target=await db.scalar(service.audience(m).where(service.User.telegram_id==uid))
    recipient.changed=now
    if not target:
        recipient.state="skip"
        await db.commit()
        return ("skip",)
    recipient.state="sending"
    recipient.attempts+=1
    await db.commit()
    return ("send",m,uid,recipient.attempts)


async def finish(db,mid,uid,attempt,state,message_id=None,delay=0):
    m=await db.get(Mail,mid,with_for_update=True,populate_existing=True)
    row=await db.get(Delivery,(mid,uid),with_for_update=True,populate_existing=True)
    if not m or m.bot_id!=service.bot_id() or not row or row.attempts!=attempt:
        return None
    if row.state!="sending" and not (row.state=="unknown" and state=="sent"):
        return None
    row.state,row.changed,row.message_id=state,utcnow(),message_id
    if m.state in ("recalling","recalled"):
        # A concurrent send started before the recall. Capture its receipt and
        # wake a worker waiting for late replies, keeping delete leases intact.
        if m.state=="recalled" and state=="sent":
            m.state="recalling"
            m.version+=1
        if m.state=="recalling":
            busy=await db.scalar(select(Delivery.telegram_id).where(
                Delivery.mail_id==mid,Delivery.state=="deleting").limit(1))
            if not busy:
                m.due=utcnow()
        await db.commit()
        wake()
        return None
    if delay:
        m.due=utcnow()+timedelta(seconds=delay)
    m.errors=m.errors+1 if state in ("unknown","failed") else 0
    if m.errors>=3 and m.state=="queued":
        m.state="paused"
        m.version+=1
        m.note="Автопауза после трёх ошибок подряд. Проверь доступность Telegram и содержимое."
    await db.commit()
    return m.note if m.state=="paused" and m.errors==3 else None


async def notify(bot,uid,text):
    try:
        await bot.send_message(uid,text)
    except Exception as exc:
        log.warning("Newsletter report unavailable (%s)",type(exc).__name__)


async def tick(bot):
    async with SessionLocal() as db:
        work=await claim(db)
    if work[0]=="wait":
        return work[1]
    if work[0]=="remove":
        _,mid,uid,message_id,generation,attempt=work
        result,delay=await recall.remove(bot,uid,message_id,attempt)
        async with SessionLocal() as db:
            await recall.finish(db,mid,uid,message_id,generation,result,delay)
        return INTERVAL
    if work[0]=="recalled":
        for uid in work[1]:
            if service.admin(uid):
                await notify(bot,uid,work[2])
        return INTERVAL
    if work[0]=="report":
        await notify(bot,work[1],work[2])
        return INTERVAL
    if work[0]=="skip":
        return 0
    _,m,uid,attempt=work
    message_id=None
    delay=0
    try:
        sent=await service.deliver(bot,m,uid)
        message_id=sent.message_id
        result="sent"
    except TelegramRetryAfter as exc:
        # A 429 is an explicit refusal, so this is safe to retry.
        delay=max(1,int(exc.retry_after)+1)
        result="waiting" if attempt<4 else "failed"
    except (TelegramForbiddenError,TelegramNotFound):
        result="blocked"
    except TelegramBadRequest as exc:
        result="blocked" if "chat not found" in str(exc).lower() else "failed"
    except (TelegramAPIError,TimeoutError,OSError):
        result="unknown"
    except Exception as exc:
        log.warning("Mail #%s delivery indeterminate (%s)",m.id,type(exc).__name__)
        result="unknown"
    async with SessionLocal() as db:
        warning=await finish(db,m.id,uid,attempt,result,message_id,delay)
    if warning:
        await notify(bot,m.author,f"⏸ Рассылка #{m.id}. {warning}")
    return max(INTERVAL,delay)


async def run(bot,signal):
    while True:
        signal.clear()
        try:
            delay=await tick(bot)
            if delay==0:
                await asyncio.sleep(0)
            elif delay==INTERVAL:
                await asyncio.sleep(INTERVAL)
            elif delay is None:
                await signal.wait()
            else:
                try:
                    await asyncio.wait_for(signal.wait(),timeout=delay)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Mail worker retry (%s)",type(exc).__name__)
            await asyncio.sleep(20)


async def start(bot):
    global _signal,_task
    if _task is None or _task.done():
        _signal=asyncio.Event()
        _task=asyncio.create_task(run(bot,_signal), name="shop-newsletters")


async def stop():
    global _signal,_task
    if _task is not None:
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _task
    _task=None
    _signal=None
