"""Simulated Telegram only. No live bot, payment or channel calls."""
from datetime import datetime
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy import select, text

from bot.handlers.admin.positions import positions, panel
from bot.handlers.admin.publications import publications
from bot.handlers.admin.products import change_category
from bot.handlers.admin.dashboard import _category_actions_keyboard
from bot.handlers.admin.activations import actions
from bot.keyboards.products import products_keyboard
from database.engine import SessionLocal, init_db, engine
from database.models import Product, Category, Order, DigitalKey, PurchaseNotice
from services.catalog import get_products
from services import payment_service, review_publisher as publisher, supplier_sync
from services.order_delivery import send_order_delivery
from suppliers.sandromania.client import SandromaniaClient
from tests.conftest import ADMIN_TG, BUYER_TG, FakeBot, confirmed, seed_order

CHANNEL = "@bdaka_reviews"


def callback(data, bot=None, user=ADMIN_TG, chat=None):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), answer=AsyncMock(),
                           bot=bot or FakeBot(), message=SimpleNamespace(
                               chat=SimpleNamespace(id=chat or user), edit_text=AsyncMock()))


async def run(handler, data, **kwargs):
    call = callback(data, **kwargs)
    async with SessionLocal() as db:
        await handler(call, db)
    return call


def buttons(markup):
    rows = [button for row in markup.inline_keyboard for button in row]
    assert all(len((b.callback_data or "").encode()) <= 64 for b in rows)
    return rows


def find(markup, label):
    return next(b.callback_data for b in buttons(markup) if label in b.text)


def screen(call):
    return call.message.edit_text.await_args.kwargs["reply_markup"]


async def populate():
    async with SessionLocal() as db:
        db.add_all([Category(name="Telegram Premium"), Category(name="ChatGPT")])
        await db.flush()
        for cid in (1, 2):
            for name in ("✈️ 12 мес.", "✈️ 3 мес.", "✈️ 6 мес."):
                db.add(Product(name=name, category_id=cid, price=95))
        await db.commit()
        return _category_actions_keyboard(await db.get(Category, 1), 3)


async def names(cid):
    async with SessionLocal() as db:
        return [p.id for p in await get_products(db, cid)]


async def test_phone_position_buttons_and_buyer_order_survive_restart():
    keyboard = await populate()
    listing = await run(positions, find(keyboard, "Порядок товаров"))
    selected = await run(positions, find(screen(listing), "12 мес."))
    command = find(screen(selected), "В конец")
    end = await run(positions, command)
    assert await names(1) == [2, 3, 1]
    assert await names(2) == [4, 5, 6]
    stale = await run(positions, command)
    assert "изменился" in stale.answer.await_args.args[0]
    assert await names(1) == [2, 3, 1]
    higher = await run(positions, find(screen(end), "Выше"))
    assert await names(1) == [2, 1, 3]
    first = await run(positions, find(screen(higher), "В начало"))
    assert await names(1) == [1, 2, 3]
    await run(positions, find(screen(first), "Ниже"))
    await init_db()
    async with SessionLocal() as db:
        kb = products_keyboard(await get_products(db, 1))
        assert [b.callback_data for b in buttons(kb)[:3]] == ["product:2", "product:1", "product:3"]


async def test_reorder_scoped_to_admin_private_chat_and_own_category():
    await populate()
    selected = await run(positions, "rank:pick:1:1")
    cmd = find(screen(selected), "В конец")
    for args in ({"user": BUYER_TG}, {"chat": -10022}):
        blocked = await run(positions, cmd, **args)
        blocked.message.edit_text.assert_not_awaited()
    await run(positions, cmd.replace("move:1:1:", "move:1:4:"))
    assert await names(1) == [1, 2, 3]
    assert await names(2) == [4, 5, 6]


async def test_transfer_reset_hidden_items_and_pagination():
    await populate()
    cmd = find(screen(await run(positions, "rank:pick:1:1")), "В конец")
    await run(positions, cmd)
    async with SessionLocal() as db:
        p = await db.get(Product, 2)
        p.is_active = False
        for i in range(10):
            db.add(Product(name=f"New {i}", category_id=1, price=20))
        await db.commit()
        await change_category(callback("edititem:set:1:2"), db, SimpleNamespace(clear=AsyncMock()))
        assert (await db.get(Product, 1)).catalog_position is None
    assert (await names(1))[0] == 3 and 2 not in await names(1)
    view = screen(await run(positions, "rank:list:1:0"))
    assert "⚫" in find_text(view, "3 мес.")
    more = await run(positions, find(view, "Дальше"))
    assert "2 из 2" in more.message.edit_text.await_args.args[0]
    assert find(screen(more), "Назад") == "rank:list:1:0"


def find_text(markup, label):
    return next(b.text for b in buttons(markup) if label in b.text)


async def test_supplier_sync_keeps_positions_only_in_same_category(monkeypatch):
    items = [dict(id=i, name=f"Item {i}", category="A", stock=2, price=120) for i in (1, 2)]
    monkeypatch.setattr(SandromaniaClient, "get_products", AsyncMock(return_value=items))
    async with SessionLocal() as db:
        await supplier_sync.sync_sandromania_catalog(db)
    selected = await run(positions, "rank:pick:1:1")
    await run(positions, find(screen(selected), "Ниже"))
    items[0]["name"] = "AAA"
    async with SessionLocal() as db:
        await supplier_sync.sync_sandromania_catalog(db)
        assert (await db.get(Product, 1)).catalog_position == 2
        items[0]["category"] = "B"
        await supplier_sync.sync_sandromania_catalog(db)
        assert (await db.get(Product, 1)).catalog_position is None


async def test_additive_migration_no_old_publications():
    await seed_order(order_status="COMPLETED")
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE purchase_notices"))
        await conn.execute(text("ALTER TABLE products DROP COLUMN catalog_position"))
    await init_db()
    await init_db()
    async with SessionLocal() as db:
        assert (await db.get(Product, 1)).catalog_position is None
        assert (await db.get(Order, 1)).status == "COMPLETED"
        assert not await db.scalar(select(PurchaseNotice))
    bot = FakeBot()
    assert not await publisher.publish_purchase_notice(bot, 1)
    assert not bot.sent


async def test_real_quantity_escaped_title_moscow_completion_and_single_post(monkeypatch):
    await seed_order(created_at=datetime(2024, 1, 1))
    async with SessionLocal() as db:
        (await db.get(Order, 1)).quantity = 2
        db.add(DigitalKey(product_id=1, code="SECRET-SECOND"))
        await db.commit()
    monkeypatch.setattr(publisher, "utcnow", lambda: datetime(2026, 12, 25, 22, 46))
    bot = FakeBot()
    for _ in range(2):
        await payment_service.process_platega_callback(confirmed(), bot)
    await send_order_delivery(bot, 1)
    assert not await publisher.publish_purchase_notice(bot, 1)
    posts = bot.to(CHANNEL)
    assert len(posts) == 1
    post = posts[0]
    assert post.startswith("<blockquote>📦 <b>New Purchase!</b>") and post.endswith("</blockquote>")
    assert re.search(r"ID: <code>[A-F0-9]{10}</code>", post)
    assert "Quantity: <b>2</b>" in post and "26-12-2026 01:46 MSK" in post
    assert "ChatGPT &lt;Go&gt;" in post
    assert all(private not in post for private in ["@buyer", "SECRET-SECOND", "ABCD-1234", "377.00"])


async def test_manual_no_post_until_admin_finishes_and_no_usernames():
    await seed_order(code=None)
    async with SessionLocal() as db:
        (await db.get(Category, 1)).name = "Telegram Premium"
        order = await db.get(Order, 1)
        order.activation_title, order.recipient_username = "✈️ 3 мес.", "some_private_recipient"
        await db.commit()
    bot = FakeBot()
    await payment_service.process_platega_callback(confirmed(), bot)
    for action in ("take", "confirm"):
        await run(actions, f"activate:{action}:1", bot=bot)
    assert not bot.to(CHANNEL)
    for _ in range(2):
        await run(actions, "activate:done:1", bot=bot)
    assert len(bot.to(CHANNEL)) == 1
    post = bot.to(CHANNEL)[0]
    assert "Telegram Premium · ✈️ 3 мес." in post and "some_private_recipient" not in post
    assert "@buyer" not in post and "ChatGPT" not in post


async def test_supplier_post_only_after_real_delivery(monkeypatch):
    await seed_order(code=None)
    async with SessionLocal() as db:
        product = await db.get(Product, 1)
        product.supplier_name, product.supplier_product_id = "sandromania", 1212
        await db.commit()
    monkeypatch.setattr(SandromaniaClient, "purchase_and_wait", AsyncMock(
        return_value={"order_id": "sup-private", "deliveries": ["key-secret"]}))
    monkeypatch.setattr(payment_service, "supplier_balance_watch", AsyncMock())
    bot = FakeBot()
    await payment_service.process_platega_callback(confirmed(), bot)
    assert len(bot.to(CHANNEL)) == 1
    assert "key-secret" not in bot.to(CHANNEL)[0] and "sup-private" not in bot.to(CHANNEL)[0]


@pytest.mark.parametrize("with_order", [True, False])
async def test_no_post_for_topup_or_paid_but_missing_key(with_order):
    await seed_order(with_order=with_order, code=None)
    bot = FakeBot()
    await payment_service.process_platega_callback(confirmed(), bot)
    assert not bot.to(CHANNEL)
    async with SessionLocal() as db:
        assert not await db.scalar(select(PurchaseNotice))


async def test_permissions_check_and_retry(monkeypatch):
    class RejectBot(FakeBot):
        async def send_message(self, chat_id, text, **kwargs):
            if chat_id == CHANNEL:
                raise TelegramForbiddenError(method=SendMessage(chat_id=CHANNEL, text=text), message="denied")
            return await super().send_message(chat_id, text, **kwargs)
    await seed_order()
    denied = RejectBot()
    await payment_service.process_platega_callback(confirmed(), denied)
    assert any("Публикации покупок" in message for message in denied.to(ADMIN_TG))
    async with SessionLocal() as db:
        assert (await db.get(Order, 1)).status == "COMPLETED"
        assert (await db.get(PurchaseNotice, 1)).state == "FAILED"
    bot = FakeBot()
    bot.id = 42
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator", can_post_messages=True))
    result = await run(publications, "notices:rights", bot=bot)
    assert "может" in result.answer.await_args.args[0]
    bot.get_chat_member.assert_awaited_once_with(chat_id=CHANNEL, user_id=42)
    assert not bot.sent
    listing = await run(publications, "notices:list:0", bot=bot)
    details = await run(publications, find(screen(listing), "#1"), bot=bot)
    retry = find(screen(details), "Отправить в канал")
    await run(publications, retry, bot=bot, user=BUYER_TG)
    assert not bot.sent
    for _ in range(2):
        await run(publications, retry, bot=bot)
    assert len(bot.to(CHANNEL)) == 1 and not bot.to(BUYER_TG)


async def test_unknown_status_requires_manual_decision():
    await seed_order()
    bot = FakeBot(fail_for={CHANNEL})
    await payment_service.process_platega_callback(confirmed(), bot)
    bot.fail_for.clear()
    assert not await publisher.publish_purchase_notice(bot, 1)
    preview = await run(publications, "notices:open:1", bot=bot)
    await run(publications, find(screen(preview), "Пост уже есть"), bot=bot)
    await run(publications, "notices:send:1:1", bot=bot)
    assert not bot.to(CHANNEL)


async def test_restart_recovers_only_unattempted_notices():
    await seed_order(order_status="COMPLETED")
    async with SessionLocal() as db:
        order = await db.get(Order, 1)
        await publisher.queue_notice(db, order, await db.get(Product, 1))
        await db.commit()
    bot = FakeBot()
    await publisher.resume_pending_notices(bot)
    await publisher.resume_pending_notices(bot)
    assert len(bot.to(CHANNEL)) == 1
