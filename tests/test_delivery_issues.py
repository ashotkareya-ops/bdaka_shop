"""Regression tests against a temporary database and fake Telegram/provider only."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select

from bot.handlers import orders, purchases
from bot.handlers.admin import delivery, dashboard
from config.settings import settings
from database.engine import init_db, SessionLocal
from database.models import DeliveryIssue, DigitalKey, Order, Payment, Product, PurchaseNotice, Transaction, User
from services import delivery_issues, payment_service, shop_settings, supplier_sync
from services.delivery_data import placeholder
from services.order_delivery import send_order_delivery, send_order_txt
from services.review_publisher import CHANNEL
from suppliers.sandromania.client import SandromaniaClient, SandromaniaAPIError
from tests.conftest import ADMIN_TG, BUYER_TG, FakeBot, confirmed, seed_order
from utils.timeutil import utcnow

DEMO = "ТВОЙ_CDK-КОД"


class Bot(FakeBot):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.buttons = {}

    async def send_message(self, chat_id, text, **kwargs):
        await super().send_message(chat_id, text, **kwargs)
        if kwargs.get("reply_markup"):
            self.buttons[chat_id] = [b for row in kwargs["reply_markup"].inline_keyboard for b in row]


def call(bot, data, who=ADMIN_TG):
    return SimpleNamespace(bot=bot, data=data, answer=AsyncMock(), from_user=SimpleNamespace(id=who),
                           message=SimpleNamespace(chat=SimpleNamespace(id=who), answer=AsyncMock(),
                                                   edit_text=AsyncMock()))


def memory():
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=88, chat_id=1, user_id=1))


async def admin(bot, data, state, who=ADMIN_TG):
    c = call(bot, "issue:" + data, who)
    async with SessionLocal() as db:
        await delivery.actions(c, db, state)
    return c


async def supplier(monkeypatch, response, qty=1):
    await seed_order(code=DEMO)
    async with SessionLocal() as db:
        p = await db.get(Product, 1)
        p.supplier_name, p.supplier_product_id, p.supplier_stock = "sandromania", 1039, 7
        (await db.get(Order, 1)).quantity = qty
        await shop_settings.set_shop_setting(db, "shop_support_url", "https://t.me/shop_help")
    post = AsyncMock(return_value=response)
    monkeypatch.setattr(SandromaniaClient, "create_order", post)
    monkeypatch.setattr(payment_service, "supplier_balance_watch", AsyncMock())
    monkeypatch.setattr(settings, "sandromania_poll_attempts", 0)
    return post


@pytest.mark.parametrize("code", [DEMO, "ТВОЙ_CDK_КОД", "your_cdk_code", "Твой СDK код", "XXXX-YYYY", "ВАШ_КЛЮЧ"])
def test_block_templates(code):
    assert placeholder(code)


@pytest.mark.parametrize("response,reason", [
    ({"status": "completed", "code": DEMO}, "invalid"),
    ({"status": "failed", "code": "ERROR_PAYMENT", "message": "Insufficient funds"}, "balance"),
    ({"ok": False, "error": {"code": "INSUFFICIENT_BALANCE"}}, "balance"),
    ({"status": "failed", "delivery": {"cdk": "NEVER-SEND"}}, "rejected"),
    ({"status": "processing", "delivery": {"code": "NEVER-SEND"}}, "waiting"),
    ({"status": "completed", "code": 200, "url": "https://example.com/support"}, "incomplete"),
    ({"status": "completed", "product": {"url": "https://example.com/item"}}, "incomplete"),
    ({"status": "completed", "code": "200", "delivery": {}}, "incomplete"),
    ({"status": "completed", "items": [{"code": DEMO}]}, "invalid"),
    ({"status": "completed", "data": {"status": "failed", "code": "NEVER-SEND"}}, "rejected"),
    ({"status": "completed", "data": {"deliveries": ["NEVER-SEND", "EXTRA"]}}, "incomplete"),
])
async def test_paid_but_not_delivered(monkeypatch, response, reason):
    response["order_id"] = "ref-123"
    post = await supplier(monkeypatch, response)
    bot = Bot()
    for _ in range(3):
        await payment_service.process_platega_callback(confirmed(), bot)
    assert post.await_count == 1
    assert len(post.await_args.args[2]) >= 16
    assert len(bot.to(ADMIN_TG)) == 1 and "ref-123" in bot.to(ADMIN_TG)[0]
    assert any(b.url == "https://t.me/shop_help" for b in bot.buttons[BUYER_TG])
    assert any(b.callback_data == "issue:take:1" for b in bot.buttons[ADMIN_TG])
    assert "Повторно" in bot.to(BUYER_TG)[-1]
    assert all("NEVER-SEND" not in text and DEMO not in text for _, text in bot.sent)
    assert not bot.to(CHANNEL)
    async with SessionLocal() as db:
        assert (await db.get(DeliveryIssue, 1)).reason == reason
        assert (await db.get(Order, 1)).status == "PROCESSING"
        assert (await db.get(Payment, 1)).status == "CONFIRMED"
        assert (await db.get(User, 1)).purchase_count == 0
        assert not await db.get(PurchaseNotice, 1)
        assert "Проблема с выдачей" in (await dashboard._get_detailed_orders(db))[0]
    assert not await send_order_delivery(bot, 1)
    assert not await send_order_txt(bot, 1, BUYER_TG)


async def test_linked_stock_never_wins_and_supplier_polls_read_only(monkeypatch):
    post = await supplier(monkeypatch, {"order_id": "ref123", "status": "processing"}, qty=2)
    get = AsyncMock(return_value={"ok": True, "data": {"status": "completed", "order_id": "ref123",
                    "deliveries": [{"code": "REAL-AAAA"}, {"code": "REAL-BBBB"}]}})
    monkeypatch.setattr(SandromaniaClient, "get_order", get)
    monkeypatch.setattr(settings, "sandromania_poll_attempts", 1)
    monkeypatch.setattr(settings, "sandromania_poll_interval", .001)
    bot = Bot()
    async with SessionLocal() as db:
        db.add(DigitalKey(product_id=1, code="STOCK-NOT-USED"))
        await db.commit()
        assert await orders._max_quantity(db, await db.get(Product, 1)) == 7
    await payment_service.process_platega_callback(confirmed(), bot)
    await payment_service.process_platega_callback(confirmed(), bot)
    assert post.await_count == get.await_count == 1
    assert "REAL-AAAA" in bot.to(BUYER_TG)[-1] and "REAL-BBBB" in bot.to(BUYER_TG)[-1]
    assert len(bot.to(CHANNEL)) == 1
    async with SessionLocal() as db:
        assert not await db.get(DeliveryIssue, 1)
        assert (await db.get(Order, 1)).supplier_order_id == "ref123"
        assert (await db.get(DigitalKey, 2)).status == "AVAILABLE"


async def test_timeout_does_not_trigger_new_external_charge(monkeypatch):
    post = await supplier(monkeypatch, None)
    post.side_effect = TimeoutError("DO-NOT-LEAK-PRIVATE-RESPONSE")
    bot = Bot()
    await payment_service.process_platega_callback(confirmed(), bot)
    await delivery_issues.resume(bot)
    await payment_service.recover_stuck_paid_orders(bot)
    assert post.await_count == len(bot.to(ADMIN_TG)) == 1
    assert not any("DO-NOT-LEAK" in t for _, t in bot.sent)
    assert "Возможно" in bot.to(ADMIN_TG)[0]


async def test_wallet_repeated_button(monkeypatch):
    post = await supplier(monkeypatch, {"status": "error", "error": "insufficient_balance"})
    monkeypatch.setattr(supplier_sync, "refresh_supplier_product_stock", AsyncMock(return_value={"stock": 7}))
    monkeypatch.setattr(type(settings), "sandromania_enabled", property(lambda self: True))
    bot = Bot()
    async with SessionLocal() as db:
        (await db.get(User, 1)).balance = 2000
        await db.commit()
    for _ in range(2):
        async with SessionLocal() as db:
            await orders.buy_product(call(bot, "buy:balance:1:1:" + "a"*24, BUYER_TG), db, memory())
    async with SessionLocal() as db:
        assert (await db.get(User, 1)).balance == 1623
        assert (await db.get(Order, 2)).status == "PROCESSING"
        assert (await db.get(DeliveryIssue, 2)).reason == "balance"
        assert len((await db.scalars(select(Transaction))).all()) == 1
        assert post.await_count == 1


async def test_local_warehouse_rejects_template():
    bot = Bot()
    await seed_order(code=DEMO)
    await payment_service.process_platega_callback(confirmed(), bot)
    async with SessionLocal() as db:
        assert (await db.get(DigitalKey, 1)).status == "INVALID"
        assert (await db.get(DeliveryIssue, 1)).reason == "invalid"
    assert not bot.to(CHANNEL)


async def test_history_and_manual_replacement():
    await seed_order(order_status="COMPLETED", code=DEMO)
    bot, state = Bot(), memory()
    async with SessionLocal() as db:
        key = await db.get(DigitalKey, 1)
        key.status, key.order_id = "SOLD", 1
        await db.delete(await db.get(Payment, 1))
        (await db.get(User, 1)).purchase_count = 1
        db.add(Transaction(user_id=1, type="PURCHASE", amount=-377, description="Покупка #1: Demo"))
        db.add(PurchaseNotice(order_id=1, title="Demo", quantity=1, state="SENT"))
        await db.commit()
    assert not await send_order_delivery(bot, 1)
    await init_db()
    await init_db()
    await delivery_issues.resume(bot)
    await delivery_issues.resume(bot)
    assert len(bot.to(ADMIN_TG)) == 1 and not bot.to(BUYER_TG)
    async with SessionLocal() as db:
        assert (await db.get(Order, 1)).status == "PROCESSING"
        for method in (purchases.open_order_delivery, purchases.activate_order,
                       purchases.copy_order_delivery, purchases.download_order_txt):
            await method(call(bot, "order:copy:1", BUYER_TG), db)
    assert len(bot.to(BUYER_TG)) == 4 and all("Повторно" in t for t in bot.to(BUYER_TG))
    await admin(bot, "take:1", state, who=BUYER_TG)
    async with SessionLocal() as db:
        assert (await db.get(DeliveryIssue, 1)).owner is None
    await admin(bot, "list:0", state)
    await admin(bot, "take:1", state)
    for action, value in (("write", "Проверяем заказ."), ("key", "NEW-REPLACEMENT-123")):
        await admin(bot, action + ":1", state)
        msg = SimpleNamespace(text=value, chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1), answer=AsyncMock())
        async with SessionLocal() as db:
            await delivery.draft(msg, db, state)
        token = (await state.get_data())["token"]
        for _ in range(2):
            await admin(bot, "send:1:" + token, state)
        assert sum(value in t for t in bot.to(BUYER_TG)) == 1
    await init_db()
    async with SessionLocal() as db:
        assert (await db.get(DeliveryIssue, 1)).state == "RESOLVED"
        assert (await db.get(User, 1)).purchase_count == 1
        assert (await db.get(Order, 1)).status == "COMPLETED"
        assert (await db.get(DigitalKey, 1)).status == "INVALID"
    assert not bot.to(CHANNEL)
    assert not any(DEMO in t for _, t in bot.sent)
    assert await send_order_txt(bot, 1, BUYER_TG)


async def test_manual_confirmation_and_blocked_buyer():
    await seed_order(code=None)
    bot, state = Bot(fail_for={BUYER_TG}), memory()
    await payment_service.process_platega_callback(confirmed(), bot)
    assert "не доставил" in bot.to(ADMIN_TG)[0]
    for step in ("take", "confirm", "done", "done"):
        await admin(bot, step + ":1", state)
    assert len(bot.to(CHANNEL)) == 1
    bot.fail_for.clear()
    assert await send_order_delivery(bot, 1)
    assert "лично" in bot.to(BUYER_TG)[0]


async def test_interrupted():
    await seed_order(code=None, order_status="PROCESSING", payment_status="CONFIRMED")
    async with SessionLocal() as db:
        db.add(DeliveryIssue(order_id=1, state="WAITING", reason="waiting",
                             created_at=utcnow()-timedelta(hours=1)))
        await db.commit()
    bot = Bot()
    await delivery_issues.resume(bot)
    assert "перезапустился" in bot.to(ADMIN_TG)[0]
    assert len(bot.to(BUYER_TG)) == 1


async def test_unverified_legacy_template_is_review_only():
    await seed_order(code=DEMO, order_status="COMPLETED")
    async with SessionLocal() as db:
        key = await db.get(DigitalKey, 1)
        key.status, key.order_id = "SOLD", 1
        await db.delete(await db.get(Payment, 1))
        await db.commit()
    await init_db()
    bot, state = Bot(), memory()
    await delivery_issues.resume(bot)
    assert not bot.sent
    await admin(bot, "open:1", state)
    await admin(bot, "take:1", state)
    async with SessionLocal() as db:
        issue = await db.get(DeliveryIssue, 1)
        assert issue.state == "REVIEW" and not issue.owner
        assert not await send_order_delivery(bot, 1)
        await purchases.open_order_delivery(call(bot, "order:open:1", BUYER_TG), db)
    assert "требуют проверки" in bot.to(BUYER_TG)[0]
    await admin(bot, "archive:1", state)
    assert not bot.to(CHANNEL)


async def test_duplicate_from_supplier_cannot_leak_previous_delivery(monkeypatch):
    post = await supplier(monkeypatch, {"status": "completed", "delivery": {"code": "PREVIOUS-SALE"}})
    async with SessionLocal() as db:
        db.add(DigitalKey(product_id=1, code="PREVIOUS-SALE", status="SOLD"))
        await db.commit()
    bot = Bot()
    for _ in range(2):
        await payment_service.process_platega_callback(confirmed(), bot)
    assert post.await_count == 1 and not any("PREVIOUS-SALE" in t for _, t in bot.sent)
    async with SessionLocal() as db:
        assert (await db.get(DeliveryIssue, 1)).reason == "duplicate"
        assert (await db.get(Order, 1)).status == "PROCESSING"
    assert not bot.to(CHANNEL)


async def test_no_request_for_unpaid_order(monkeypatch):
    post = await supplier(monkeypatch, {"status": "completed", "cdk": "REAL-TEST-KEY"})
    bot = Bot()
    await payment_service.fulfill_paid_order(1, bot)
    await payment_service.process_platega_callback({"id": "tx-1", "status": "CANCELED"}, bot)
    assert not post.await_count and not bot.sent


async def test_bad_http_balance(monkeypatch):
    import httpx
    bot = Bot()
    orig = httpx.AsyncClient
    def fake_request(request):
        assert request.method == "POST" and request.headers.get("Idempotency-Key")
        return httpx.Response(400, json={"detail": "insufficient_balance"})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig(transport=httpx.MockTransport(fake_request), **kw))
    monkeypatch.setattr(settings, "sandromania_api_key", "test")
    monkeypatch.setattr(settings, "sandromania_api_secret", "test")
    monkeypatch.setattr(settings, "sandromania_base_url", "https://example.org")
    await seed_order(code=None)
    async with SessionLocal() as db:
        p = await db.get(Product, 1)
        p.supplier_name, p.supplier_product_id = "sandromania", 1039
        await db.commit()
    await payment_service.process_platega_callback(confirmed(), bot)
    assert "Недостаточно средств" in bot.to(ADMIN_TG)[0]
    assert "Недостаточно средств" not in bot.to(BUYER_TG)[-1]
    assert not bot.to(CHANNEL)
