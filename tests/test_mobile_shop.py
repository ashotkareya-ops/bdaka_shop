"""Offline shop regression tests. No real Telegram or payment provider calls."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from sqlalchemy import func, select, text

from bot.handlers.admin import activations as queue
from bot.handlers.admin.products import change_category
from bot.handlers.orders import (create_balance_order, create_crypto_order, create_platega_order,
                                 _prepare_checkout)
from config.settings import settings
from database.engine import engine, init_db, SessionLocal
from database.models import Category, DigitalKey, Order, Payment, Product, User
from payments.providers.cryptobot import CryptoBotClient
from payments.providers.platega import PlategaClient
from services import activations, payment_service, payment_watch, supplier_sync
from suppliers.sandromania.client import SandromaniaClient
from tests.conftest import FakeBot

BUYER = 555
ADMIN = 1


async def seed(stars=True):
    async with SessionLocal() as db:
        cat = Category(name="Услуги")
        buyer = User(telegram_id=BUYER, balance=1000, username="purchaser")
        db.add_all([cat, buyer])
        await db.flush()
        item = Product(category_id=cat.id, price=95, name="Тест", activation_prompt="Выберите @username",
                       activation_stars_only=stars)
        db.add(item)
        await db.commit()
        return dict(owner=BUYER, offer=activations.snapshot(item), token="try-once", recipient="recipient")


def cb(bot, data="", who=BUYER):
    return SimpleNamespace(bot=bot, from_user=SimpleNamespace(id=who), data=data, answer=AsyncMock(),
                           message=SimpleNamespace(chat=SimpleNamespace(id=who), answer=AsyncMock(),
                                                   edit_text=AsyncMock()))


async def action(bot, data, who=ADMIN):
    call = cb(bot, data, who)
    async with SessionLocal() as db:
        await queue.actions(call, db)
    return call


@pytest.mark.parametrize("value", ["", "@@name", "https://t.me/durov", "123456", "ab",
                                   " ivan name", "@имя", "<b>x</b>", "@name_", "a"*33])
def test_bad_names(value):
    assert activations.username(value) is None


async def test_migration_for_existing_shop():
    async with engine.begin() as conn:
        for field in ("activation_stars_only", "category_locked", "activation_prompt"):
            await conn.execute(text("ALTER TABLE products DROP COLUMN " + field))
        for field in ("activation_by", "activation_title", "recipient_username"):
            await conn.execute(text("ALTER TABLE orders DROP COLUMN " + field))
        await conn.execute(text("INSERT INTO products(id,category_id,name,price,description,is_active,"
                                "markup_percent,supplier_available) VALUES (9,1,'legacy',233,'',1,12,1)"))
    await init_db()
    await init_db()
    async with SessionLocal() as db:
        product = await db.get(Product, 9)
        assert not product.category_locked and not product.activation_prompt and product.activation_stars_only
        assert product.price == 233 and product.markup_percent == 12


async def test_single_product_binding_survives_supplier_sync(monkeypatch):
    items = [dict(id=i, name=f"test{i}", price=10, stock=5, category="Demo") for i in [1, 2]]
    monkeypatch.setattr(SandromaniaClient, "get_products", AsyncMock(return_value=items))
    async with SessionLocal() as db:
        await supplier_sync.sync_sandromania_catalog(db)
        target = Category(name="Другая")
        db.add(target)
        await db.commit()
        ctx = SimpleNamespace(clear=AsyncMock())
        callback = cb(FakeBot(), f"edititem:set:1:{target.id}", BUYER)
        await change_category(callback, db, ctx)
        assert (await db.get(Product, 1)).category_id != target.id
        callback.from_user.id = callback.message.chat.id = ADMIN
        await change_category(callback, db, ctx)
        items[0]["category"] = "New"
        items[0]["price"] = 20
        await supplier_sync.sync_sandromania_catalog(db)
        assert (await db.get(Product, 1)).category_id == target.id
        assert (await db.get(Product, 1)).price == 20
        assert (await db.get(Product, 2)).category_id != target.id
        assert not await db.scalar(select(Category).where(Category.name == "New"))


@pytest.mark.parametrize("change", ["owner", "price", "hidden", "quantity", "legacy", "stars", "switch"])
async def test_no_payment_on_invalid_checkout(change):
    data = await seed()
    bot = FakeBot()
    async with SessionLocal() as s:
        if change == "price":
            (await s.get(Product, 1)).price = 500
        if change == "hidden":
            (await s.get(Category, 1)).is_active = False
        if change == "switch":
            (await s.get(Product, 1)).activation_prompt = None
        if change == "owner":
            data["owner"] = 2
        await s.commit()
        assert await _prepare_checkout(cb(bot), s, 1, 2 if change == "quantity" else 1,
                                       activation=None if change == "legacy" else data,
                                       method="balance" if change == "stars" else "stars") is None
        assert not await s.scalar(select(Order.id))


@pytest.mark.parametrize("provider", ["platega", "crypto", "balance"])
async def test_shop_payments_are_manual_only_after_confirmation(monkeypatch, provider):
    data = await seed(stars=False)
    bot = FakeBot()
    payment_watch.clear()
    monkeypatch.setattr(settings, "crypto_pay_token", "test")
    monkeypatch.setattr(PlategaClient, "create_invoice", AsyncMock(
        return_value={"external_id": "tx_2", "url": "https://example.org/invoice"}))
    monkeypatch.setattr(CryptoBotClient, "create_invoice", AsyncMock(
        return_value={"invoice_id": 25, "bot_invoice_url": "https://example.org/invoice"}))
    create = {"balance": create_balance_order, "platega": create_platega_order,
              "crypto": create_crypto_order}[provider]
    async with SessionLocal() as s:
        await create(cb(bot), s, 1, activation=data)
    async with SessionLocal() as s:
        await create(cb(bot), s, 1, activation=data)
        assert await s.scalar(select(func.count(Order.id))) == 1
        buyer = await s.get(User, 1)
        assert buyer.balance == (905 if provider == "balance" else 1000)
        if provider != "balance":
            assert not bot.sent
            assert (await s.get(Order, 1)).status == "PENDING"
            # A change in the catalog must not change an existing invoice.
            p = await s.get(Product, 1)
            p.name, p.activation_prompt = "updated", None
            s.add(DigitalKey(product_id=1, code="UNTOUCHED"))
            await s.commit()
    if provider == "platega":
        event = dict(id="tx_2", payload="order-1", status="CONFIRMED", amount=95)
        with pytest.raises(ValueError):
            await payment_service.process_platega_callback(dict(event, amount=9), bot)
        assert not bot.sent
        for _ in range(2):
            await payment_service.process_platega_callback(event, bot)
    if provider == "crypto":
        event = dict(invoice_id=25, status="paid", payload="crypto-order-1", fiat="RUB", amount=95)
        with pytest.raises(ValueError):
            await payment_service.process_cryptobot_invoice(dict(event, amount=1), bot)
        assert not bot.sent
        for _ in range(2):
            await payment_service.process_cryptobot_invoice(event, bot)
    await payment_service.fulfill_paid_order(1, bot)
    assert len(bot.to(ADMIN)) == len(bot.to(BUYER)) == 1
    assert "@recipient" in bot.to(ADMIN)[0] and "@purchaser" in bot.to(ADMIN)[0]
    assert "Тест" in bot.to(ADMIN)[0]
    async with SessionLocal() as s:
        assert (await s.get(Order, 1)).status == "PROCESSING"
        assert not await s.scalar(select(DigitalKey).where(DigitalKey.status == "SOLD"))
    payment_watch.clear()


async def test_queue_recovers_lost_dm_and_only_assignee_can_complete(monkeypatch):
    data = await seed(False)
    bot = FakeBot(fail_for={ADMIN})
    monkeypatch.setattr(queue, "publish_purchase_notice", AsyncMock())
    async with SessionLocal() as db:
        await create_balance_order(cb(bot), db, 1, activation=data)
    assert not bot.to(ADMIN)
    call = await action(bot, "activate:list:0")
    assert "@recipient" in str(call.message.edit_text.await_args.kwargs["reply_markup"])
    await action(bot, "activate:take:1", BUYER)
    await action(bot, "activate:done:1")
    assert len(bot.to(BUYER)) == 1
    await action(bot, "activate:take:1")
    monkeypatch.setattr(settings, "admin_ids", "1,2")
    await action(bot, "activate:take:1", 2)
    await action(bot, "activate:done:1", 2)
    assert len(bot.to(BUYER)) == 1
    await action(bot, "activate:confirm:1")
    for _ in range(2):
        await action(bot, "activate:done:1")
    assert len(bot.to(BUYER)) == 2 and "@recipient" in bot.to(BUYER)[1]
    queue.publish_purchase_notice.assert_awaited_once()
    async with SessionLocal() as db:
        assert (await db.get(User, 1)).purchase_count == 1
        assert (await db.get(Order, 1)).status == "COMPLETED"


async def test_refunded_order_is_not_actionable():
    data = await seed(False)
    bot = FakeBot()
    async with SessionLocal() as db:
        await create_balance_order(cb(bot), db, 1, activation=data)
        pay = await db.get(Payment, 1)
        pay.status = "CHARGEBACKED"
        await db.commit()
    result = await action(bot, "activate:take:1")
    result.message.edit_text.assert_not_awaited()
    async with SessionLocal() as db:
        assert not (await db.get(Order, 1)).activation_by


async def test_real_router_from_admin_creation_to_stars_completion(monkeypatch):
    """Drive the production dispatcher with synthetic Telegram updates and capture outgoing methods."""
    from aiogram import Bot
    from bot import loader
    from bot.middlewares import subscription
    from bot.utils import section_media
    from bot.middlewares.throttling import CallbackThrottlingMiddleware

    monkeypatch.setattr(subscription, "check_required_subscriptions", AsyncMock(return_value=(True, [], False, False)))
    monkeypatch.setattr(loader, "CallbackThrottlingMiddleware", lambda: CallbackThrottlingMiddleware(0))
    monkeypatch.setattr(section_media, "_ACTIVE_SCREENS", {})
    sent = []

    class LocalBot(Bot):
        async def __call__(self, method, **kwargs):
            sent.append(method)
            return SimpleNamespace(message_id=99)

    bot = LocalBot("123456:TEST")
    dp = loader.create_dispatcher()
    async with SessionLocal() as db:
        db.add(User(telegram_id=BUYER, username="purchaser"))
        await db.commit()

    def last(method):
        return next(x for x in reversed(sent) if x.__class__.__name__ == method)

    def button(prefix):
        for method in reversed(sent):
            markup = getattr(method, "reply_markup", None)
            if markup:
                choices = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
                assert all(len(x.encode()) <= 64 for x in choices)
                assert any(x.startswith(prefix) for x in choices), (prefix, choices)
                return next(x for x in choices if x.startswith(prefix))
        raise AssertionError("Keyboard missing")

    async def send(who, *, text=None, click=None, payment=None, pre=None):
        sender = {"id": who, "is_bot": False, "first_name": "A", "username": "purchaser"}
        msg = {"chat": {"id": who, "type": "private"}, "date": 1700000000, "message_id": 88}
        update = {"update_id": len(sent) + 1}
        if click:
            msg["from"] = {"id": bot.id, "first_name": "Bot", "is_bot": True}
            update["callback_query"] = {"id": "test", "from": sender, "message": msg,
                                        "data": click, "chat_instance": "shop"}
        elif pre:
            update["pre_checkout_query"] = {"id": "pc", "from": sender, **pre}
        else:
            update["message"] = {**msg, "from": sender, "text": text, "successful_payment": payment}
        size = len(sent)
        await dp.feed_update(bot, Update.model_validate(update, context={"bot": bot}))
        assert len(sent) > size, (text, click, pre)
        assert not any("Что-то пошло" in str(getattr(x, "text", "")) for x in sent[size:])

    await send(ADMIN, text="/admin")
    await send(ADMIN, click=button("admin:categories"))
    await send(ADMIN, click=button("admin:category:create"))
    await send(ADMIN, text="Telegram")
    await send(ADMIN, click=button("admin:category:manage:"))
    await send(ADMIN, click=button("edititem:new:"))
    await send(ADMIN, text="Telegram Premium на 3 месяца")
    await send(ADMIN, text="95")
    await send(ADMIN, click=button("edititem:stars:"))
    await send(ADMIN, text="Введите имя <получателя> & проверьте его")
    await send(ADMIN, click=button("edititem:save:"))
    await send(ADMIN, click=button("edititem:mode:"))
    await send(ADMIN, click=button("edititem:stars:"))
    await send(ADMIN, text="Свой текст <получателя> & проверка")
    await send(ADMIN, click=button("edititem:save:"))
    await send(BUYER, text="/catalog")
    await send(BUYER, click=button("cat:"))
    await send(BUYER, click=button("product:"))
    assert "Свой текст &lt;получателя&gt; &amp;" in last("SendMessage").text
    await send(BUYER, text="11111")
    assert "Введите одно имя" in last("SendMessage").text
    await send(BUYER, text="@wrong_name")
    old_pay = button("actpay:stars:")
    await send(BUYER, click=button("product:"))
    await send(BUYER, text="@true_recipient")
    correct = button("actpay:stars:")
    assert "platega" not in str(last("SendMessage").reply_markup)
    await send(BUYER, click=button("legal:agreement"))
    assert "СОГЛАШЕНИЕ" in last("SendMessage").text
    await send(BUYER, click=old_pay)
    assert "устарела" in last("AnswerCallbackQuery").text
    sent.clear()
    await send(BUYER, click=correct)
    invoice = last("SendInvoice")
    assert invoice.currency == "XTR" and invoice.prices[0].amount == 100
    assert "@true_recipient" in invoice.description
    facts = dict(currency="XTR", total_amount=100, invoice_payload=invoice.payload)
    await send(777, pre=facts)
    assert not last("AnswerPreCheckoutQuery").ok
    await send(BUYER, pre=facts)
    assert last("AnswerPreCheckoutQuery").ok
    assert not any(getattr(x, "chat_id", None) == ADMIN for x in sent)
    # A payment may arrive after the buyer has started a different purchase.
    await send(BUYER, click="product:1")
    payment = dict(**facts, telegram_payment_charge_id="charge-42", provider_payment_charge_id="")
    await send(BUYER, payment=payment)
    await send(BUYER, payment=payment)
    notifications = [x for x in sent if getattr(x, "chat_id", None) == ADMIN]
    assert len(notifications) == 1 and "@true_recipient" in notifications[0].text
    assert "@wrong_name" not in notifications[0].text
    await send(ADMIN, click=button("activate:take:"))
    await send(ADMIN, click=button("activate:confirm:"))
    assert not [m for m in sent if getattr(m, "chat_id", None) == "@bdaka_reviews"]
    await send(ADMIN, click=button("activate:done:"))
    assert any("Активация выполнена" in (getattr(m, "text", "") or "") for m in sent)
    posts = [m for m in sent if getattr(m, "chat_id", None) == "@bdaka_reviews"]
    assert len(posts) == 1 and posts[0].parse_mode == "HTML"
    assert "Telegram Premium" in posts[0].text and "@true_recipient" not in posts[0].text
    await send(BUYER, text="/purchases")
    await send(BUYER, click=button("order:open:"))
    assert "@true_recipient" in last("SendMessage").text
    await send(ADMIN, text="/admin")
    await send(ADMIN, click=button("notices:list:"))
    await send(ADMIN, click=button("admin:home"))
    await send(ADMIN, click=button("admin:categories"))
    await send(ADMIN, click=button("admin:category:manage:"))
    async with SessionLocal() as db:
        db.add(Product(category_id=1, name="Telegram Premium на 6 месяцев", price=190))
        await db.commit()
    await send(ADMIN, click=button("rank:list:"))
    await send(ADMIN, click=button("rank:pick:1:1"))
    await send(ADMIN, click=button("rank:move:1:1:1:"))
    await send(BUYER, click="cat:1")
    assert button("product:") == "product:2"
    await bot.session.close()
