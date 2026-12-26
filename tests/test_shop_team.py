from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from admin.permissions import is_admin_id
from bot.handlers.admin import team as handler
from bot.handlers.admin.dashboard import _is_admin_callback
from bot.keyboards.admin import admin_keyboard
from config.settings import settings
from database.engine import SessionLocal, init_db
from database.models import DeliveryIssue, Order, ShopAdmin
from services import delivery_issues, team
from services.payment_service import notify_admins
from tests.conftest import FakeBot, seed_order


@pytest.fixture(autouse=True)
def reset():
    previous = settings._shop_admins
    settings.set_shop_admins(frozenset())
    yield
    settings.set_shop_admins(previous)


def memory():
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=123456, chat_id=1, user_id=1))


def message(uid=1, text="", bot=None):
    bot = bot or Obj(get_chat=AsyncMock(return_value=Obj(type="private", id=9876543210,
            first_name="<Саша>", last_name="Админ", username="example")),
            send_message=AsyncMock(), set_my_commands=AsyncMock(), delete_my_commands=AsyncMock())
    return Obj(from_user=Obj(id=uid), chat=Obj(type="private",id=uid), bot=bot,
               text=text, answer=AsyncMock(), edit_text=AsyncMock())


async def action(db, state, data, uid=1, *, group=False, bot=None):
    msg = message(uid, bot=bot)
    if group:
        msg.chat = Obj(type="group", id=-5)
    cb = Obj(data="team:"+data, from_user=msg.from_user, message=msg, bot=msg.bot, answer=AsyncMock())
    await handler.manage(cb, db, state)
    return cb


def first(markup):
    return markup.inline_keyboard[0][0].callback_data.removeprefix("team:")


async def test_owner_grant_and_remove():
    state = memory()
    uid = 9876543210
    async with SessionLocal() as db:
        await action(db, state, "add")
        msg=message(text=str(uid))
        await handler.candidate(msg, db, state)
        assert "&lt;Саша&gt;" in msg.answer.await_args.args[0]
        confirmation = first(msg.answer.await_args.kwargs["reply_markup"])
        assert not is_admin_id(uid)
        cb = await action(db, state, confirmation, bot=msg.bot)
        assert is_admin_id(uid) and uid not in settings.owner_ids
        assert msg.bot.set_my_commands.await_count == 1
        assert msg.bot.send_message.await_count == 1
        await action(db, state, confirmation, bot=msg.bot)
        assert msg.bot.send_message.await_count == 1
    settings.set_shop_admins(frozenset())
    await init_db()
    assert is_admin_id(uid)
    bot = FakeBot()
    await notify_admins(bot, "alert")
    assert bot.to(uid) == bot.to(1) == ["alert"]
    async with SessionLocal() as db:
        preview = await action(db, state, f"remove:{uid}")
        assert is_admin_id(uid)
        confirmation = first(preview.message.edit_text.await_args.kwargs["reply_markup"])
        cb = await action(db, state, confirmation, bot=msg.bot)
        assert not is_admin_id(uid)
        assert msg.bot.delete_my_commands.await_count == 1
        assert not await team.lookup(db, uid)
        assert settings.admins == {1}
        stale = await action(db, state, "list:0", uid=uid)
        assert not _is_admin_callback(stale)
    await init_db()
    assert settings.admins == {1}


async def test_stale_confirmation_cannot_add():
    async with SessionLocal() as db:
        state = memory()
        _, markup = await handler.preview(state, 1, 70, "Person", grant=True)
        await action(db, state, "list:0")
        await action(db, state, first(markup))
        assert not is_admin_id(70)
        _, markup = await handler.preview(state, 1, 70, "Person", grant=True)
        await state.update_data(expires=0)
        await action(db, state, first(markup))
        assert not is_admin_id(70)


async def test_owner_only_and_private():
    state = memory()
    async with SessionLocal() as db:
        await team.change(db, 1, 55, grant=True, label="User")
        assert is_admin_id(55)
        for uid in [55, 999, 1]:
            _, markup = await handler.preview(state, 1, 70, "Person", grant=True)
            cb = await action(db, state, first(markup), uid=uid, group=uid==1)
            assert cb.answer.await_args.kwargs["show_alert"]
            assert not is_admin_id(70)
        with pytest.raises(PermissionError):
            await team.change(db, 55, 40, grant=True)
        with pytest.raises(PermissionError):
            await team.change(db, 1, 1, grant=False)
        assert settings.admins == {1,55}
        for owner in [True,False]:
            keyboard=admin_keyboard(owner=owner)
            assert any(b.callback_data.startswith("team:") for r in keyboard.inline_keyboard for b in r)==owner


async def test_revoke_returns_open_orders_without_touching_closed():
    await seed_order(order_status="PROCESSING",payment_status="CONFIRMED")
    async with SessionLocal() as db:
        await team.change(db,1,9,grant=True,label="Helper")
        row = await team.lookup(db, 9)
        version = row.version
        db.add(DeliveryIssue(order_id=1,state="OPEN",owner=9,reason="stock"))
        db.add(Order(id=2,product_id=1,user_id=1,status="PROCESSING",price=10,
                     recipient_username="pending",activation_by=9))
        db.add(Order(id=3,product_id=1,user_id=1,status="COMPLETED",price=10,
                     recipient_username="completed",activation_by=9))
        await db.commit()
        bot=FakeBot()
        await delivery_issues.notify(bot,1)
        assert bot.to(9) and bot.to(1)
        await team.change(db,1,9,grant=False,expected=version)
        assert (await db.get(Order,2)).activation_by is None
        assert (await db.get(Order,3)).activation_by == 9
        assert (await db.get(DeliveryIssue,1)).owner is None
        bot=FakeBot()
        await delivery_issues.notify(bot,1)
        assert bot.to(1) and not bot.to(9)
        await team.change(db,1,9,grant=True,label="Again")
        with pytest.raises(ValueError):
            await team.change(db,1,9,grant=False,expected=version)
        assert is_admin_id(9)


@pytest.mark.parametrize("raw", ["@example","0","-1","12 13","9999999999999999","Текст"])
def test_disallow_uncertain_identity(raw):
    assert handler.candidate_id(message(text=raw)) is None


def test_forward_requires_explicit_sender():
    msg=message(text="77")
    msg.forward_origin=Obj(type="hidden_user")
    assert handler.candidate_id(msg) is None
    msg.forward_origin=Obj(sender_user=Obj(id=42,is_bot=False))
    assert handler.candidate_id(msg)==42


async def test_menu_failure_and_scope(monkeypatch):
    state=memory()
    async with SessionLocal() as db:
        _, markup=await handler.preview(state,1,98,"Person",grant=True)
        bot=message().bot
        bot.set_my_commands.side_effect=RuntimeError("cannot reach telegram")
        bot.send_message.side_effect=RuntimeError("unreachable")
        await action(db,state,first(markup),bot=bot)
        assert 98 in settings.admins
        monkeypatch.setattr(settings,"bot_token","765432:OTHER")
        await team.reload_team(db)
        assert 98 not in settings.admins
