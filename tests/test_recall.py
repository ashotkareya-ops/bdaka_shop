from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
import pytest
from sqlalchemy import select
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import DeleteMessage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey
from database.engine import SessionLocal, init_db
from database.models.mailing import MailRecall
from services import mailing as s, mailing_worker as w, mail_recall as rec
from services.mailing import Mail, Delivery, Pref
from bot.handlers.admin import mailing as ui
from bot.keyboards.admin import admin_keyboard
from bot.utils.section_media import send_section, _ACTIVE_SCREENS
from config.settings import settings
from utils.timeutil import utcnow
from tests.test_mailing import body, approved, mkbot, buttons


def bot():
    b=mkbot()
    b.delete_message=AsyncMock(return_value=True)
    return b


def state(uid):
    return FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=s.bot_id(),chat_id=uid,user_id=uid))


async def run_until_idle(b):
    for _ in range(25):
        if await w.tick(b) is None:
            return
    pytest.fail("worker did not drain")


@pytest.mark.parametrize("kind",["news","promo"])
@pytest.mark.parametrize("media",["photo","text","video"])
async def test_close_only_copy_and_preview(kind,media):
    b=bot()
    async with SessionLocal() as db:
        m=await s.draft(db,1,kind,body(media))
        await s.set_preference(db,100,"news",False)
        await s.set_preference(db,100,"promo",True)
        sent=getattr(b,"send_message" if media=="text" else "send_"+media)
        await s.deliver(b,m,100)
        markup=sent.await_args.kwargs["reply_markup"]
        assert buttons(markup)==["balance:topup" if kind=="promo" else "menu:catalog","mailpref:close"]
        assert markup.inline_keyboard[-1][0].text=="✖️ Закрыть"
        await s.test_copy(db,b,1,m.id,m.version)
        assert markup==sent.await_args.kwargs["reply_markup"]
        msg=NS(chat=NS(type="private",id=100),from_user=NS(id=s.bot_id()),message_id=981,reply_markup=markup)
        cb=NS(message=msg,bot=b,from_user=NS(id=100),answer=AsyncMock())
        await ui.close_announcement(cb)
        b.delete_message.assert_awaited_once_with(chat_id=100,message_id=981)
        pref=await db.get(Pref,(s.bot_id(),100))
        assert pref.news is False and pref.promo is True
        msg.chat.id=101
        await ui.close_announcement(cb)
        msg.chat.id=100
        msg.from_user.id=22
        await ui.close_announcement(cb)
        msg.from_user.id=s.bot_id()
        msg.reply_markup=None
        await ui.close_announcement(cb)
        assert b.delete_message.await_count==1


async def test_announcement_navigation_keeps_original():
    b=bot()
    m=NS(button="topup")
    msg=NS(chat=NS(type="private",id=12000),bot=b,from_user=NS(is_bot=True),message_id=983,
           reply_markup=s.create_buttons(m))
    await send_section(msg,"no-such-file.webp","topup")
    b.send_message.assert_awaited_once()
    b.delete_message.assert_not_called()
    assert _ACTIVE_SCREENS.pop(12000)==98


async def test_delegated_recall_is_confirmed_and_reported():
    from services import team
    b=bot()
    try:
        async with SessionLocal() as db:
            m=await approved(db)
            await team.change(db,1,9,grant=True,label="Moderator")
            await s.draft(db,1,"news",body())
            st=state(9)
            assert "bc:home" in buttons(admin_keyboard(owner=False))
            commands=buttons((await ui.menu(db,st,b,9,"bc:home"))[1])
            assert "bc:card:1" in commands and "bc:card:2" not in commands and "bc:new:promo" not in commands
            for forbidden in ("bc:card:2","bc:new:promo","bc:copy:1:2","bc:pause:1:2","bc:stop:1:2","bc:recall:2:1"):
                with pytest.raises(PermissionError):
                    await ui.menu(db,st,b,9,forbidden)
        await run_until_idle(b)
        async with SessionLocal() as db:
            commands=buttons((await ui.menu(db,st,b,9,"bc:card:1"))[1])
            assert "bc:recall:1:3" in commands and "bc:copy:1:3" not in commands
            confirmation=await ui.menu(db,st,b,9,"bc:recall:1:3")
            assert "48" in confirmation[0]
            assert not b.delete_message.called
            await ui.menu(db,st,b,9,"bc:card:1")
            with pytest.raises(ValueError):
                await ui.menu(db,st,b,9,buttons(confirmation[1])[0])
            assert (await db.get(Mail,1)).state=="done"
            confirmation=await ui.menu(db,st,b,9,"bc:recall:1:3")
            token=buttons(confirmation[1])[0]
            await ui.menu(db,st,b,9,token)
            with pytest.raises(ValueError):
                await ui.menu(db,st,b,9,token)
            assert (await db.get(MailRecall,1)).requested_by==9
            assert not b.delete_message.called
        await run_until_idle(b)
        assert [x.kwargs for x in b.delete_message.await_args_list]==[
            {"chat_id":uid,"message_id":98} for uid in range(100,103)]
        assert set(c.args[0] for c in b.send_message.await_args_list if c.args and 'Отзыв' in c.args[1])=={1,9}
        async with SessionLocal() as db:
            report=await ui.menu(db,st,b,9,"bc:card:1")
            assert "уже нет в базе" in report[0] and "bc:card:1" not in buttons(report[1])
            assert any("Удалено — 3" in c.args[1] and "Принято Telegram — 3" in c.args[1]
                       for c in b.send_message.await_args_list if c.args)
            assert await db.get(Mail,1) is None and await db.get(MailRecall,1) is None
            assert not (await db.scalars(select(Delivery).where(Delivery.mail_id==1))).all()
            assert (await db.get(Mail,2)).state=="draft"
            assert not any(c.startswith("bc:recall:") for c in buttons(report[1]))
    finally:
        settings.set_shop_admins(frozenset())


async def test_access_revocation_other_bot_and_version():
    from services import team
    try:
        async with SessionLocal() as db:
            m=await approved(db)
            with pytest.raises(PermissionError):
                await rec.start(db,999,1,2)
            await team.change(db,1,9,grant=True,label="Moderator")
            st=state(9)
            token=buttons((await ui.menu(db,st,bot(),9,"bc:recall:1:2"))[1])[0]
            version=(await team.lookup(db,9)).version
            await team.change(db,1,9,grant=False,expected=version)
            with pytest.raises(PermissionError):
                await ui.menu(db,st,bot(),9,token)
            settings.set_shop_admins(frozenset({9}))
            with pytest.raises(PermissionError):
                await rec.start(db,9,1,2)
            with pytest.raises(ValueError):
                await rec.start(db,1,1,1)
            m.bot_id=54321
            await db.commit()
            with pytest.raises(PermissionError):
                await rec.start(db,1,1,2)
            assert not await db.get(MailRecall,1)
    finally:
        settings.set_shop_admins(frozenset())


@pytest.mark.parametrize("prior",["queued","stopped","paused","scheduled"])
async def test_stop_prevents_new_delivery_and_recall_pending(prior):
    b=bot()
    async with SessionLocal() as db:
        m=await approved(db,scheduled=prior=="scheduled")
        if prior!="scheduled":
            job=await w.claim(db)
            assert job[0]=="send"
        if prior in ("paused","stopped"):
            await s.control(db,1,1,m.version,"pause" if prior=="paused" else "stop")
        await rec.start(db,1,1,m.version)
        if prior!="scheduled":
            assert await w.tick(b)==0
            assert await w.tick(b)>1
            await w.finish(db,1,100,job[-1],"sent",784)
    await init_db()
    await run_until_idle(b)
    async with SessionLocal() as db:
        assert await db.get(Mail,1) is None
        assert await db.get(Delivery,(1,101)) is None
        assert await db.get(MailRecall,1) is None
        if prior=="scheduled":
            assert not b.delete_message.called
        else:
            b.delete_message.assert_awaited_once_with(chat_id=100,message_id=784)
        assert not any(c.kwargs.get('chat_id') for c in b.send_message.await_args_list)
        with pytest.raises(PermissionError):
            await s.control(db,1,1,3,"resume")


async def test_independent_expiration_missing_ids_and_retry():
    b=bot()
    method=DeleteMessage(chat_id=102,message_id=85)
    b.delete_message.side_effect=[
        TelegramBadRequest(method=method,message="Bad Request: message to delete not found"),
        TelegramForbiddenError(method=method,message="blocked"),True,True]
    async with SessionLocal() as db:
        m=await approved(db,n=7)
        for i in range(7):
            row=await db.get(Delivery,(1,100+i))
            row.state="sent" if i<6 else "unknown"
            row.message_id=[88,None,85,96,6,0,None][i]
            if i==0:
                row.changed=utcnow()-timedelta(hours=48)
        m.state="done"
        await db.commit()
        await rec.start(db,1,1,m.version)
    await run_until_idle(b)
    async with SessionLocal() as db:
        states=(await db.scalars(select(Delivery.state).order_by(Delivery.telegram_id))).all()
        assert states==["expired","no_id","absent","del_failed","removed","no_id","unknown"]
        assert (await db.get(Mail,1)).state=="recalled"
        report=await ui.menu(db,state(1),b,1,"bc:card:1")
        assert "Повторить" in str(report[1])
        await rec.start(db,1,1,(await db.get(Mail,1)).version)
    await run_until_idle(b)
    assert [a.kwargs['chat_id'] for a in b.delete_message.await_args_list]==[102,103,104,103]
    async with SessionLocal() as db:
        assert (await db.get(Delivery,(1,103))).state=="removed"


async def test_retry_after_lease_recovery_and_stale_result():
    b=bot()
    b.delete_message.side_effect=[TelegramRetryAfter(method=DeleteMessage(chat_id=100,message_id=98),
          message="slow",retry_after=7),TimeoutError(),True]
    async with SessionLocal() as db:
        await approved(db,n=1)
    await run_until_idle(b)
    async with SessionLocal() as db:
        await rec.start(db,1,1,3)
        first=await w.claim(db)
        assert first[0]=="remove"
    assert await w.tick(b)>60
    for wait in (6,1,0):
        async with SessionLocal() as db:
            m=await db.get(Mail,1)
            m.due=utcnow()-timedelta(seconds=1)
            await db.commit()
        await w.tick(b)
        async with SessionLocal() as db:
            await rec.finish(db,1,100,98,first[4],"absent",0)
        if wait:
            assert await w.tick(b)>wait
    await run_until_idle(b)
    assert b.delete_message.await_count==3
    async with SessionLocal() as db:
        assert await db.get(Delivery,(1,100)) is None
        assert await db.get(Mail,1) is None


async def test_late_confirmed_receipt_and_isolation():
    b=bot()
    async with SessionLocal() as db:
        m=await approved(db,n=1)
        other=await s.draft(db,1,"news",body())
        other.state="done"
        db.add(Delivery(mail_id=other.id,telegram_id=100,state="sent",message_id=777))
        await db.commit()
        job=await w.claim(db)
        row=await db.get(Delivery,(1,100))
        row.changed=utcnow()-timedelta(hours=1)
        await db.commit()
        await rec.start(db,1,1,m.version)
    await run_until_idle(b)
    assert not b.delete_message.called
    async with SessionLocal() as db:
        await w.finish(db,1,100,job[-1],"sent",888)
    await run_until_idle(b)
    b.delete_message.assert_awaited_once_with(chat_id=100,message_id=888)
    async with SessionLocal() as db:
        assert (await db.get(Delivery,(2,100))).state=="sent"
        assert await db.get(Mail,1) is None


async def test_old_announcement_button_cannot_change_preferences():
    async with SessionLocal() as db:
        message=NS(chat=NS(type="private",id=202),text="Старое объявление",answer=AsyncMock(),edit_text=AsyncMock())
        callback=NS(message=message,data="mailpref:off:promo",from_user=NS(id=202),answer=AsyncMock())
        await ui.preference_button(callback,db)
        assert not await db.get(Pref,(s.bot_id(),202))
        message.answer.assert_awaited_once()
        message.text="🔔 Сообщения магазина\n\n"
        await ui.preference_button(callback,db)
        assert (await db.get(Pref,(s.bot_id(),202))).promo is False


async def test_bounded_retries_after_telegram_outage():
    b=bot()
    b.delete_message.side_effect=TimeoutError()
    async with SessionLocal() as db:
        await approved(db,n=1)
    await run_until_idle(b)
    async with SessionLocal() as db:
        await rec.start(db,1,1,3)
    for _ in range(rec.MAX_ATTEMPTS+1):
        async with SessionLocal() as db:
            m=await db.get(Mail,1)
            m.due=utcnow()-timedelta(seconds=5)
            await db.commit()
        await w.tick(b)
    assert b.delete_message.await_count==rec.MAX_ATTEMPTS
    async with SessionLocal() as db:
        assert (await db.get(Delivery,(1,100))).state=="del_failed"
        assert (await db.get(Mail,1)).state=="recalled"


async def test_failed_delete_survives_until_success_and_preserves_settings():
    b=bot()
    b.delete_message.side_effect=[TelegramForbiddenError(
        method=DeleteMessage(chat_id=100,message_id=98),message="blocked"),True]
    async with SessionLocal() as db:
        await approved(db,n=1)
    await run_until_idle(b)
    async with SessionLocal() as db:
        await s.set_preference(db,100,"news",False)
        await rec.start(db,1,1,3)
    await run_until_idle(b)
    async with SessionLocal() as db:
        m=await db.get(Mail,1)
        assert m.state=="recalled" and (await db.get(Delivery,(1,100))).state=="del_failed"
        await rec.start(db,1,1,m.version)
    await run_until_idle(b)
    async with SessionLocal() as db:
        assert await db.get(Mail,1) is None and await db.get(MailRecall,1) is None
        assert await db.get(Delivery,(1,100)) is None
        assert (await db.get(Pref,(s.bot_id(),100))).news is False


@pytest.mark.parametrize("flag",["absent","unknown","missing","future"])
async def test_only_conclusive_recall_can_purge(flag):
    b=bot()
    async with SessionLocal() as db:
        m=await approved(db,n=1)
        d=await db.get(Delivery,(1,100))
        if flag=="missing":
            await db.delete(d)
        else:
            d.state=flag
        await db.commit()
        await rec.start(db,1,1,m.version)
    await run_until_idle(b)
    async with SessionLocal() as db:
        assert ((await db.get(Mail,1)) is None)==(flag=="absent")
        assert ((await db.get(MailRecall,1)) is None)==(flag=="absent")


async def test_cleanup_transaction_rolls_back_as_one():
    b=bot()
    async with SessionLocal() as db:
        await approved(db,n=1)
    await run_until_idle(b)
    async with SessionLocal() as db:
        await rec.start(db,1,1,3)
    await w.tick(b)
    async with SessionLocal() as db:
        with patch.object(db,"commit",side_effect=RuntimeError("test rollback")):
            with pytest.raises(RuntimeError):
                await w.claim(db)
        await db.rollback()
    async with SessionLocal() as db:
        assert (await db.get(Mail,1)).state=="recalling"
        assert await db.get(MailRecall,1)
        assert (await db.get(Delivery,(1,100))).state=="removed"
    await run_until_idle(b)
    assert b.delete_message.await_count==1
    async with SessionLocal() as db:
        assert await db.get(Mail,1) is None
