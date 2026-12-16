from types import SimpleNamespace

import pytest
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, Message, User as TgUser
from sqlalchemy import select, text

from bot.middlewares import subscription as sub_mw
from database.base import Base
from database.engine import SessionLocal, engine, init_db
from database.models.category import Category
from database.models.product import Product
from database.models.shop_setting import ShopSetting
from services import shop_settings, subscriptions
from services.shop_settings import normalize_telegram_url, set_shop_setting
from services.supplier_sync import sync_sandromania_catalog
from suppliers.sandromania.client import SandromaniaClient
from tests.conftest import ADMIN_TG, FakeBot


@pytest.fixture(autouse=True)
def clean_caches():
    shop_settings.clear_cache()
    subscriptions._MEMBER_OK.clear()
    subscriptions._LAST_ADMIN_ALERT.clear()
    yield
    shop_settings.clear_cache()


class GateBot(FakeBot):
    """FakeBot + get_chat_member with scripted answers."""

    def __init__(self, status=ChatMemberStatus.MEMBER, error=False):
        super().__init__()
        self.status, self.error, self.member_calls = status, error, 0

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls += 1
        if self.error:
            raise TelegramBadRequest(method=SimpleNamespace(), message="Bad Request: chat not found")
        return SimpleNamespace(status=self.status, is_member=False)


async def _configure(chat_id="-100123"):
    async with SessionLocal() as s:
        await set_shop_setting(s, "shop_news_url", "https://t.me/bdaka_store")
        await set_shop_setting(s, "shop_chat_url", "https://t.me/+PrivateInvite")
        if chat_id:
            await set_shop_setting(s, "required_chat_id", chat_id)


# ---------------- subscription logic ----------------
async def test_member_passes_and_is_cached_until_forced():
    await _configure()
    bot = GateBot()
    async with SessionLocal() as s:
        assert (await subscriptions.check_required_subscriptions(bot, s, 7))[0] is True
        calls_after_first = bot.member_calls
        assert (await subscriptions.check_required_subscriptions(bot, s, 7))[0] is True
        assert bot.member_calls == calls_after_first                      # cached: no API calls
        await subscriptions.check_required_subscriptions(bot, s, 7, use_cache=False)
        assert bot.member_calls > calls_after_first                       # button / /start re-check


async def test_non_member_is_blocked_with_the_missing_titles():
    await _configure()
    async with SessionLocal() as s:
        ok, missing, api_error, _ = await subscriptions.check_required_subscriptions(
            GateBot(status=ChatMemberStatus.LEFT), s, 7)
    assert ok is False and len(missing) == 2 and api_error is False


async def test_telegram_api_error_does_not_lock_the_shop_and_alerts_admin_once():
    await _configure()
    bot = GateBot(error=True)
    async with SessionLocal() as s:
        for uid in (7, 8, 9):
            ok, missing, api_error, _ = await subscriptions.check_required_subscriptions(bot, s, uid)
            assert ok is True and api_error is True and missing == []
    alerts = [t for t in bot.to(ADMIN_TG) if "Не удаётся проверить подписку" in t]
    assert 1 <= len(alerts) <= 2          # one per failing chat, never one per customer


async def test_unconfigured_private_chat_is_skipped_not_blocking():
    await _configure(chat_id=None)       # private invite link and /set_required_chat never run
    bot = GateBot()
    async with SessionLocal() as s:
        ok, missing, _, unconfigured = await subscriptions.check_required_subscriptions(bot, s, 7)
    assert ok is True and unconfigured is True and missing == []
    assert any("/set_required_chat" in t for t in bot.to(ADMIN_TG))


# ---------------- middleware ----------------
def _message(text=None, chat_type="private", payment=False, uid=555):
    data = {"message_id": 1, "date": 1700000000, "chat": Chat(id=uid if chat_type == "private" else -5, type=chat_type),
            "from_user": TgUser(id=uid, is_bot=False, first_name="B")}
    if text:
        data["text"] = text
    if payment:
        data["successful_payment"] = {"currency": "XTR", "total_amount": 100, "invoice_payload": "stars-order-1",
                                      "telegram_payment_charge_id": "c", "provider_payment_charge_id": "p"}
    return Message.model_validate(data)


@pytest.fixture
def blocked_gate(monkeypatch):
    async def not_subscribed(bot, session, user_id, use_cache=True):
        return False, ["📢 Новости магазина"], False, False

    async def targets(session):
        return [("📢 Новости магазина", "@bdaka_store", "https://t.me/bdaka_store")]

    answers = []

    async def fake_answer(self, text, **kwargs):
        answers.append(text)

    monkeypatch.setattr(sub_mw, "check_required_subscriptions", not_subscribed)
    monkeypatch.setattr(sub_mw, "required_targets", targets)
    monkeypatch.setattr(Message, "answer", fake_answer)
    return answers


async def _run(message):
    reached = []

    async def handler(event, data):
        reached.append(event)
        return "handled"

    result = await sub_mw.SubscriptionMiddleware()(handler, message, {"session": object()})
    return result, reached


async def test_gate_blocks_ordinary_message_from_non_subscriber(blocked_gate):
    result, reached = await _run(_message("каталог"))
    assert result is None and reached == [] and blocked_gate


async def test_gate_never_blocks_a_paid_stars_order(blocked_gate):
    result, reached = await _run(_message(payment=True))
    assert result == "handled" and len(reached) == 1       # losing this would lose a paid order


async def test_gate_ignores_group_chats_and_start(blocked_gate):
    assert (await _run(_message("hi", chat_type="supergroup")))[0] == "handled"
    assert (await _run(_message("/start")))[0] == "handled"
    assert blocked_gate == []


async def test_gate_lets_admins_through(blocked_gate):
    assert (await _run(_message("каталог", uid=ADMIN_TG)))[0] == "handled"


# ---------------- shop settings ----------------
async def test_settings_cache_is_refreshed_by_set():
    async with SessionLocal() as s:
        await set_shop_setting(s, "shop_support_url", "https://t.me/one_support")
        assert await shop_settings.get_shop_setting(s, "shop_support_url") == "https://t.me/one_support"
        await set_shop_setting(s, "shop_support_url", "https://t.me/two_support")
        assert await shop_settings.get_shop_setting(s, "shop_support_url") == "https://t.me/two_support"


def test_telegram_url_normalisation_rejects_markup_injection():
    assert normalize_telegram_url("@bdaka1") == "https://t.me/bdaka1"
    assert normalize_telegram_url("t.me/bdaka1/") == "https://t.me/bdaka1"
    assert normalize_telegram_url("https://t.me/+AbC_def-1") == "https://t.me/+AbC_def-1"
    for bad in ('https://t.me/x"><b>', "https://t.me/a b", "javascript:alert(1)", "https://evil.com/x", "<b>x</b>"):
        with pytest.raises(ValueError):
            normalize_telegram_url(bad)


# ---------------- startup migration must be one-time ----------------
async def _add_product(markup):
    async with SessionLocal() as s:
        cat = Category(name="C")
        s.add(cat)
        await s.flush()
        p = Product(category_id=cat.id, name="P", price=10.0, markup_percent=markup)
        s.add(p)
        await s.commit()
        return p.id


async def _markup(pid):
    async with SessionLocal() as s:
        return (await s.get(Product, pid)).markup_percent


async def test_startup_never_erases_a_deliberate_30_percent_markup():
    pid = await _add_product(30.0)
    await init_db()
    await init_db()
    assert await _markup(pid) == 30.0            # old code reset this to 0 on EVERY start


async def test_legacy_upgrade_resets_the_old_default_exactly_once():
    pid = await _add_product(30.0)
    async with engine.begin() as conn:           # emulate a database from before manual_price existed
        await conn.execute(text("DELETE FROM shop_settings"))
        await conn.execute(text("ALTER TABLE products DROP COLUMN manual_price"))
    await init_db()
    assert await _markup(pid) == 0.0             # one-time cleanup of the removed implicit default
    async with SessionLocal() as s:
        product = await s.get(Product, pid)
        product.markup_percent = 30.0            # admin chooses 30% on purpose afterwards
        await s.commit()
    await init_db()
    assert await _markup(pid) == 30.0


# ---------------- manual price pins the retail price ----------------
async def test_manual_price_survives_catalog_sync(monkeypatch):
    rows = [{"id": 1, "name": "A", "price": 100, "stock": 5, "category": "AI"}]

    async def fake_products(self):
        return rows

    monkeypatch.setattr(SandromaniaClient, "get_products", fake_products)
    async with SessionLocal() as s:
        await sync_sandromania_catalog(s)
    async with SessionLocal() as s:
        product = await s.scalar(select(Product))
        product.price = product.manual_price = 250.0
        await s.commit()
    rows[0]["price"] = 130                        # supplier changes the cost
    async with SessionLocal() as s:
        await sync_sandromania_catalog(s)
    async with SessionLocal() as s:
        product = await s.scalar(select(Product))
        assert product.price == 250.0 and product.supplier_cost == 130.0
