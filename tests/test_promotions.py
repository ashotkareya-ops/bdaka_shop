from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select, func
from bot.handlers.admin import promotions as ui
from bot.keyboards.admin import admin_keyboard
from config.settings import settings
from database.engine import SessionLocal, init_db
from database.models import Payment, User, Transaction
from services import promotions as s, first_topup
from services.promotions import Promo, Offer, Change, ZERO
from utils.timeutil import utcnow


async def seed(db,tg=555):
    user=User(telegram_id=tg)
    db.add(user)
    await db.commit()
    return user


async def issue(db,u,amount=500,provider="platega"):
    p=Payment(provider=provider,user_id=u.id,amount=amount,status="PENDING")
    db.add(p)
    await db.flush()
    preview=await s.issue(db,p)
    await db.commit()
    return p,preview


async def settle(db,p):
    r=await first_topup.credit(db,p)
    await db.commit()
    return r


async def mutate(db,p,action="edit",field=None,value=None):
    return await s.change(db,1,p.id,p.version,action,field,value)


async def template(db,name="gift",**fields):
    p=await s.create(db,1,name)
    for name,value in fields.items():
        await mutate(db,p,"edit",name,value)
    return await mutate(db,p,"live")


def state():
    return FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=10,chat_id=1,user_id=1))


def buttons(markup):
    rows=[b for row in markup.inline_keyboard for b in row]
    assert all(0<len(b.callback_data.encode())<=64 for b in rows)
    return rows


async def test_default_and_restart():
    async with SessionLocal() as db:
        p=await s.fetch(db,1)
        assert s.rate(p)=="10%" and p.status=="live"
        await mutate(db,p,"pause")
        await init_db()
        assert (await s.fetch(db,1)).status=="paused"
        assert await db.scalar(select(func.count()).select_from(Promo))==1


async def test_best_per_user_first_once_repeat_and_lifetime():
    async with SessionLocal() as db:
        u=await seed(db)
        once=await template(db,"gift")
        loyal=await template(db,"loyal",per_user=1)
        a,text=await issue(db,u)
        assert '575.00' in text
        await settle(db,a)
        assert not await settle(db,a)
        assert u.balance==575
        b,text=await issue(db,u,5000)
        assert '150.00' in text
        await settle(db,b)
        assert u.balance==5725
        c,text=await issue(db,u)
        assert 'бонусом' not in text
        await settle(db,c)
        assert u.balance==6225
        assert not await s.banner(db,u.id)
        metrics=await s.metrics(db,[once.id,loyal.id])
        assert metrics[once.id]==(1,1,50000,7500,0,0)
        assert metrics[loyal.id]==(1,1,500000,15000,0,0)


async def test_budget_reserve_second_user_cancel_and_audit():
    async with SessionLocal() as db:
        await mutate(db,await s.fetch(db,1),"close")
        u,v=await seed(db),await seed(db,556)
        gift=await template(db,budget=7500)
        a,_=await issue(db,u)
        assert (await s.metrics(db,[gift.id]))[gift.id][4:]==(7500,1)
        b,text=await issue(db,v)
        assert "575.00" not in text
        a.status="CANCELLED"
        await db.commit()
        c,text=await issue(db,v)
        assert "575.00" in text
        await settle(db,b)
        await settle(db,c)
        await settle(db,a)
        assert v.balance==1075 and u.balance==500
        t=(await s.metrics(db,[gift.id]))[gift.id]
        assert s.status(gift,t)=="spent" and t[3]==7500
        assert (await db.get(Offer,a.id)).outcome=="budget"
        assert await db.scalar(select(func.count()).select_from(Change).where(Change.promo_id==gift.id))==3


async def test_reserves_pause_edit_archive_expiry(monkeypatch):
    async with SessionLocal() as db:
        u=await seed(db)
        gift=await template(db,budget=15000)
        a,_=await issue(db,u)
        await mutate(db,gift,"pause")
        with pytest.raises(ValueError,match="резерв"):
            await mutate(db,gift,"edit","name","changed")
        await settle(db,a)
        assert u.balance==575
        await mutate(db,gift,"edit","name","changed")
        await mutate(db,gift,"live")
        other=await seed(db,556)
        b,_=await issue(db,other)
        await mutate(db,gift,"close")
        now=utcnow()
        monkeypatch.setattr(s,"utcnow",lambda:now+timedelta(minutes=31))
        await settle(db,b)
        assert other.balance==500
        assert (await db.get(Offer,b.id)).outcome=="expired"
        assert (await s.metrics(db,[gift.id]))[gift.id][3]==7500
        with pytest.raises(ValueError):
            await mutate(db,gift,"live")


async def test_paid_after_pause_within_30_min():
    async with SessionLocal() as db:
        u=await seed(db)
        a,_=await issue(db,u)
        await mutate(db,await s.fetch(db,1),"pause")
        b,preview=await issue(db,u)
        assert "550.00" not in preview
        await settle(db,a)
        await settle(db,b)
        assert u.balance==1050


async def test_locked_first_only_for_first_success():
    async with SessionLocal() as db:
        u=await seed(db)
        a,_=await issue(db,u)
        b,_=await issue(db,u,1000)
        await settle(db,b)
        await settle(db,a)
        assert u.balance==1600 and (await db.get(Offer,a.id)).outcome=="limit"
        assert (await db.get(Offer,b.id)).awarded==10000


async def test_calendar_boundaries_and_tie(monkeypatch):
    async with SessionLocal() as db:
        u=await seed(db)
        now=utcnow()
        start=now+timedelta(days=1)
        campaign=await template(db,"week",value=1000,starts=start)
        assert campaign.ends==start+timedelta(days=7)
        assert s.status(campaign)=="later"
        monkeypatch.setattr(s,"utcnow",lambda:start)
        a,_=await issue(db,u,1000)
        assert (await db.get(Offer,a.id)).promo_id==campaign.id
        assert s.moment(s.msk(start))==start.replace(second=0,microsecond=0)
        monkeypatch.setattr(s,"utcnow",lambda:campaign.ends)
        assert s.status(campaign)=="ended"
        assert (await s.candidates(db,u.id))[0][0].id==1
        await settle(db,a)
        assert u.balance==1000


async def test_eligibility_filters_method_and_repeat():
    async with SessionLocal() as db:
        u=await seed(db)
        await mutate(db,await s.fetch(db,1),"pause")
        p=await template(db,methods=2)
        assert not await s.candidates(db,u.id,provider="platega")
        a,_=await issue(db,u,400,"cryptobot")
        await settle(db,a)
        b,_=await issue(db,u,500,"cryptobot")
        await settle(db,b)
        assert u.balance==975
        assert (await db.get(Offer,b.id)).promo_id==p.id


async def test_current_terms_after_30min_but_no_unadvertised_bonus(monkeypatch):
    async with SessionLocal() as db:
        u=await seed(db)
        p=await s.fetch(db,1)
        a,_=await issue(db,u)
        now=utcnow()
        monkeypatch.setattr(s,"utcnow",lambda:now+timedelta(minutes=40))
        await settle(db,a)
        assert u.balance==550
        b,_=await issue(db,u)
        await template(db)
        await settle(db,b)
        assert u.balance==1050


async def test_admin_controls_stale_and_readonly(monkeypatch):
    async with SessionLocal() as db:
        f=state()
        assert "pr:home" in [b.callback_data for b in buttons(admin_keyboard())]
        assert not ui.private(NS(chat=NS(id=-1,type='group')),1)
        with pytest.raises(PermissionError):
            await ui.panel(db,f,987,"pr:home")
        if hasattr(settings,"set_shop_admins"):
            prev=settings.admins-settings.owner_ids
            try:
                settings.set_shop_admins(frozenset({45}))
                assert "просмотр" in (await ui.panel(db,f,45,"pr:home"))[0]
                with pytest.raises(PermissionError):
                    await ui.panel(db,f,45,"pr:ask:1:1:pause")
            finally:
                settings.set_shop_admins(frozenset(prev))
        p=await s.fetch(db,1)
        _,k=await ui.panel(db,f,1,"pr:ask:1:1:pause")
        ok=buttons(k)[0].callback_data
        await ui.panel(db,f,1,ok)
        with pytest.raises(ValueError):
            await ui.panel(db,f,1,ok)
        assert p.status=="paused"
        await ui.panel(db,f,1,"pr:set:1:2:value:12")
        p=await s.fetch(db,1)
        assert p.value==1200
        _,k=await ui.panel(db,f,1,f"pr:ask:1:{p.version}:live")
        await ui.panel(db,f,1,buttons(k)[0].callback_data)
        u=await seed(db)
        a,_=await issue(db,u)
        await settle(db,a)
        assert u.balance==560


async def test_draft_mobile_wizard_input_preview_launch_copy_archive():
    async with SessionLocal() as db:
        f=state()
        async def panel(key):
            text,k=await ui.panel(db,f,1,"pr:"+key)
            assert len(text)<4096
            return text,buttons(k)
        _,buttons1=await panel("new")
        await panel(buttons1[2].callback_data[3:])
        p=await s.fetch(db,2)
        assert p.status=="draft"
        await panel("f:2:1:name")
        m=NS(from_user=NS(id=1),chat=NS(id=1,type='private'),answer=AsyncMock(),text="<test&>")
        await ui.typed(m,db,f)
        assert "&lt;test&amp;&gt;" in m.answer.await_args.args[0]
        await panel("f:2:2:value")
        m.text="85,50"
        await ui.typed(m,db,f)
        assert p.value==8550 and await f.get_state() is None
        view,_=await panel("preview:2")
        assert "585.50" in view
        for key in ["card:2","edit:2","help","stats:2","log:2","list:work:0","test:2"]:
            await panel(key)
        for field in ("starts","ends","budget","audience","methods","minimum","mode"):
            await panel("f:2:3:"+field)
        _,k=await panel("ask:2:3:live")
        await panel(k[0].callback_data[3:])
        assert p.status=="live"
        _,k=await panel("ask:2:4:copy")
        await panel(k[0].callback_data[3:])
        assert (await s.fetch(db,3)).status=="draft"
        _,k=await panel("ask:2:4:close")
        await panel(k[0].callback_data[3:])
        assert p.status=="closed"
        _,k=await panel("list:archive:0")
        assert any("card:2" in b.callback_data for b in k)


@pytest.mark.parametrize("value",["nan","∞","-15","1.999","e3","1,5,2","", "5000000000"])
def test_bad_input(value):
    with pytest.raises(ValueError):
        s.number(value)


async def test_invalid_budget_minimum_percent_and_empty_methods():
    for field,val in [("budget",100),("minimum",100),("methods",0),("per_user",10)]:
        async with SessionLocal() as db:
            p=await s.create(db,1,"gift")
            with pytest.raises(ValueError):
                await mutate(db,p,"edit",field,val)
                await mutate(db,p,"live")
    async with SessionLocal() as db:
        p=await s.create(db,1,"first")
        with pytest.raises(ValueError):
            await mutate(db,p,"edit","value",10001)
    assert s.number("7,50")==750
