import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select,func
from aiogram.exceptions import TelegramForbiddenError,TelegramNetworkError,TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import MessageEntity
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey

from database.engine import SessionLocal,init_db
from database.models import User
from services import mailing as s, mailing_worker as w
from services.mailing import Delivery,Mail,Pref
from bot.handlers.admin import mailing as ui
from bot.keyboards.admin import admin_keyboard
from utils.timeutil import utcnow


def body(media="text"):
    msg=NS(text="1 < 2 & 3", caption=None, entities=[MessageEntity(type="bold",offset=0,length=1)],
           caption_entities=[],photo=[],video=None,media_group_id=None)
    if media!="text":
        msg.text=None
        msg.caption="Новинка"
        msg.caption_entities=msg.entities
        if media=="photo":
            msg.photo=[NS(file_id="small"),NS(file_id="large")]
        if media=="video":
            msg.video=NS(file_id="vid")
    return s.collect(msg)


def mkbot():
    return NS(send_message=AsyncMock(return_value=NS(message_id=98)),
              send_photo=AsyncMock(return_value=NS(message_id=97)),
              send_video=AsyncMock(return_value=NS(message_id=96)))


async def seed(db,n=3):
    db.add_all([User(telegram_id=100+i,purchase_count=i%2) for i in range(n)])
    db.add(User(telegram_id=1))
    await db.commit()


async def approved(db,kind="news",n=3,scheduled=False):
    await seed(db,n)
    m=await s.draft(db,1,kind,body())
    if scheduled:
        await s.edit(db,1,m.id,m.version,"planned",utcnow()+timedelta(days=1))
    await s.test_copy(db,mkbot(),1,m.id,m.version)
    return await s.schedule(db,1,m.id,m.version,(await s.fingerprint(db,m))[1])


def buttons(k):
    return [b.callback_data for row in k.inline_keyboard for b in row]


async def test_private_owner_menu_and_consent():
    st=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=10,chat_id=1,user_id=1))
    assert not ui.private(NS(chat=NS(type='group',id=-200)),1)
    bot=mkbot()
    async with SessionLocal() as db:
        await seed(db)
        with pytest.raises(PermissionError):
            await ui.menu(db,st,bot,999,'bc:home')
        with pytest.raises(PermissionError):
            await s.draft(db,999,'news',body())
        m=await s.draft(db,1,"news",body())
        assert await s.count(db,m)==3
        with pytest.raises(ValueError):
            await ui.menu(db,st,bot,1,'bc:ask:1:1')
        await ui.menu(db,st,bot,1,'bc:test:1:1')
        assert bot.send_message.await_args.kwargs['chat_id']==1
        view=await ui.menu(db,st,bot,1,'bc:ask:1:1')
        token=buttons(view[1])[0]
        await s.set_preference(db,100,'news',False)
        with pytest.raises(ValueError,match='изменился'):
            await ui.menu(db,st,bot,1,token)
        assert not await db.scalar(select(func.count()).select_from(Delivery))
        view=await ui.menu(db,st,bot,1,'bc:ask:1:1')
        token=buttons(view[1])[0]
        await ui.menu(db,st,bot,1,token)
        with pytest.raises(ValueError):
            await ui.menu(db,st,bot,1,token)
        assert await db.scalar(select(func.count()).select_from(Delivery))==2
        assert bot.send_message.await_count==1


async def test_preview_required_after_each_change():
    async with SessionLocal() as db:
        await seed(db)
        m=await s.draft(db,1,"promo",body())
        await s.test_copy(db,mkbot(),1,m.id,m.version)
        await s.edit(db,1,m.id,m.version,"url","https://t.me/test")
        with pytest.raises(ValueError,match="тест"):
            s.ready(m)
        with pytest.raises(ValueError):
            await s.edit(db,1,m.id,1,"segment","new")
        with pytest.raises(PermissionError):
            await s.test_copy(db,mkbot(),44,m.id,m.version)


async def test_subscriptions_and_leaving_gate():
    async with SessionLocal() as db:
        await seed(db)
        await s.set_preference(db,100,"promo",False)
        await s.set_preference(db,101,"promo",True)
        a=await s.draft(db,1,"promo",body())
        b=await s.draft(db,1,"news",body())
        assert await s.count(db,a)==2
        assert await s.count(db,b)==3
        for segment,expected in [("new",[102]),("buyers",[101]),("optin",[101])]:
            await s.edit(db,1,a.id,a.version,"segment",segment)
            assert (await s.fingerprint(db,a))[0]==expected
        await s.set_preference(db,101,"all",False)
        assert await s.count(db,a)==0 and await s.count(db,b)==2
        await s.set_preference(db,100,"news",True)
        assert (await db.get(Pref,(s.bot_id(),100))).promo is False


@pytest.mark.parametrize('content',["text","photo","video"])
async def test_media_and_entities(content):
    bot=mkbot()
    async with SessionLocal() as db:
        m=await s.draft(db,1,"news",body(content))
        m=await s.edit(db,1,m.id,m.version,"button","both")
        await s.deliver(bot,m,100)
        kwargs={"text":bot.send_message,"photo":bot.send_photo,"video":bot.send_video}[content].await_args.kwargs
        if content=="text":
            assert kwargs['text']=="1 < 2 & 3" and kwargs['entities'][0].type=="bold"
        else:
            assert kwargs[content] in ("large","vid") and kwargs["caption_entities"][0].type=="bold"
        assert kwargs['parse_mode'] is None
        assert buttons(kwargs['reply_markup'])==["menu:catalog","balance:topup","mailpref:off:news"]


async def test_no_send_while_paused_and_restart():
    bot=mkbot()
    async with SessionLocal() as db:
        m=await approved(db)
        await s.control(db,1,m.id,m.version,"pause")
        assert await w.tick(bot) is None
        await s.control(db,1,m.id,m.version,"resume")
        await s.set_preference(db,101,"all",False)
        db.add(User(telegram_id=199))
        await db.commit()
    await w.tick(bot)
    await init_db()
    for _ in range(5):
        await w.tick(bot)
    assert [a.kwargs.get("chat_id") for a in bot.send_message.await_args_list]==[100,102,None]
    async with SessionLocal() as db:
        assert (await db.get(Mail,1)).state=="done"
        assert (await db.get(Delivery,(1,101))).state=="skip"
        assert (await db.get(Delivery,(1,199))) is None
        assert (await db.get(Delivery,(1,100))).message_id==98


async def test_schedule_and_stop():
    bot=mkbot()
    async with SessionLocal() as db:
        m=await approved(db,scheduled=True)
        assert await w.tick(bot)>80000
        assert not bot.send_message.called
        m.due=utcnow()-timedelta(seconds=5)
        await db.commit()
        await w.tick(bot)
        await s.control(db,1,m.id,m.version,"stop")
        assert await w.tick(bot) is None
        assert bot.send_message.await_count==1
        with pytest.raises(ValueError):
            await s.control(db,1,m.id,m.version,"resume")


async def test_backoff_blocked_and_ambiguous():
    bot=mkbot()
    method=SendMessage(chat_id=100,text="test")
    bot.send_message.side_effect=[TelegramRetryAfter(method=method,message='wait',retry_after=5),
        NS(message_id=1),TelegramForbiddenError(method=method,message="blocked"),
        TelegramNetworkError(method=method,message="network"),NS(message_id=2)]
    async with SessionLocal() as db:
        m=await approved(db)
    assert await w.tick(bot)>=5
    async with SessionLocal() as db:
        assert (await db.get(Delivery,(1,100))).state=="waiting"
        m=await db.get(Mail,1)
        m.due=utcnow()
        await db.commit()
    for i in range(5):
        await w.tick(bot)
    async with SessionLocal() as db:
        assert (await db.get(Delivery,(1,100))).attempts==2
        assert (await db.get(Delivery,(1,101))).state=="blocked"
        assert (await db.get(Delivery,(1,102))).state=="unknown"
        assert (await db.get(Mail,1)).state=="done"


async def test_crash_recovery_doesnt_repeat():
    bot=mkbot()
    async with SessionLocal() as db:
        await approved(db,n=1)
        assert (await w.claim(db))[0]=="send"
        d=await db.get(Delivery,(1,100))
        d.changed=utcnow()-timedelta(minutes=10)
        await db.commit()
    await w.tick(bot)
    async with SessionLocal() as db:
        assert (await db.get(Delivery,(1,100))).state=="unknown"
        assert (await db.get(Mail,1)).state=="done"
    assert bot.send_message.await_count==1
    assert bot.send_message.await_args.args[0]==1


async def test_repeated_errors_pause():
    bot=mkbot()
    bot.send_message.side_effect=TimeoutError()
    async with SessionLocal() as db:
        await approved(db,n=4)
    for i in range(4):
        await w.tick(bot)
    async with SessionLocal() as db:
        assert (await db.get(Mail,1)).state=="paused"
        assert (await db.get(Delivery,(1,103))).state=="waiting"


@pytest.mark.parametrize("text",["tg://user?id=1","http://test","https://","https://user@domain",
                                 "https://x\\y","https://a\nb","not-a-link"])
def test_invalid_urls(text):
    with pytest.raises(ValueError):
        s.url(text)


async def test_empty_idle_worker():
    bot=mkbot()
    await w.start(bot)
    try:
        await asyncio.sleep(.2)
        assert not w._task.done() and bot.send_message.await_count==0
        async with SessionLocal() as db:
            await approved(db,n=1)
        w.wake()
        for i in range(100):
            await asyncio.sleep(.05)
            if bot.send_message.await_count>=2:
                break
        assert bot.send_message.await_count==2
    finally:
        await w.stop()
