import logging
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from bot.middlewares.flood import MessageFloodMiddleware
from bot.utils import section_media
from config.settings import settings
from database.engine import SessionLocal
from database.models.category import Category
from database.models.order import Order
from database.models.product import Product
from database.models.user import User
from payments.providers import cryptobot
from payments.providers.platega import PlategaClient
from payments.webhook import create_payment_app
from services.balance_service import add_balance
from services.payment_service import verify_callback_headers
from services.supplier_sync import sync_sandromania_catalog
from suppliers.sandromania.client import SandromaniaClient
from tests.conftest import BUYER_TG, FakeBot, confirmed, seed_order
from utils.logger import RedactingFormatter

AUTH = {"X-MerchantId": "merchant-test", "X-Secret": "secret-test"}


# ---- authentication helpers must never crash on hostile input ----
def test_non_ascii_credentials_are_rejected_not_crashing():
    assert verify_callback_headers({"X-MerchantId": "é", "X-Secret": "ü"}) is False
    assert verify_callback_headers({}) is False
    assert verify_callback_headers(AUTH) is True
    assert cryptobot.verify_webhook_signature("token-token", b"{}", "é€") is False


# ---- a CONFIRMED callback is cross-checked with Platega's API ----
async def _post(bot, **json):
    client = TestClient(TestServer(create_payment_app(bot)))
    await client.start_server()
    try:
        return (await client.post(settings.platega_webhook_path, json=confirmed(**json), headers=AUTH)).status
    finally:
        await client.close()


async def test_forged_confirmed_callback_is_not_delivered(monkeypatch):
    ids = await seed_order()
    monkeypatch.setattr(settings, "platega_verify_callback", True)

    async def api_says_pending(self, external_id):
        return {"status": "PENDING"}

    monkeypatch.setattr(PlategaClient, "get_transaction", api_says_pending)
    bot = FakeBot()
    assert await _post(bot) == 503               # Platega will retry later
    async with SessionLocal() as s:
        assert (await s.get(Order, ids["order"])).status == "PENDING"
    assert bot.sent == []


@pytest.mark.parametrize("api", ["confirmed", "down", "unknown"])
async def test_genuine_callback_still_delivers(monkeypatch, api):
    ids = await seed_order()
    monkeypatch.setattr(settings, "platega_verify_callback", True)

    async def fake(self, external_id):
        if api == "down":
            raise RuntimeError("status endpoint unavailable")
        return {"status": "CONFIRMED"} if api == "confirmed" else {}

    monkeypatch.setattr(PlategaClient, "get_transaction", fake)
    bot = FakeBot()
    assert await _post(bot) == 200               # verified, or fail-open when it cannot be verified
    async with SessionLocal() as s:
        assert (await s.get(Order, ids["order"])).status == "COMPLETED"
    assert any("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG))


# ---- logs must not leak credentials ----
def test_log_formatter_masks_secrets():
    fmt = RedactingFormatter("%(message)s", secrets=["super-secret-value"])
    record = logging.LogRecord("x", logging.ERROR, "f", 1, "key=%s db=%s bot=%s", (
        "super-secret-value", "postgresql+asyncpg://user:p4ss@host/db",
        "123456789:AAH" + "x" * 32), None)
    out = fmt.format(record)
    assert "super-secret-value" not in out and "p4ss" not in out and "AAHxxx" not in out
    assert "user:***@host" in out


# ---- flood control ----
def _msg(uid, payment=False):
    return SimpleNamespace(from_user=SimpleNamespace(id=uid), successful_payment=object() if payment else None)


async def test_flood_control_limits_users_but_never_payments_or_admins():
    mw = MessageFloodMiddleware(limit=3, window=60)
    seen = []

    async def handler(event, data):
        seen.append(event)
        return "ok"

    for _ in range(5):
        await mw(handler, _msg(42), {})
    assert len(seen) == 3                              # 4th and 5th dropped
    assert await mw(handler, _msg(42, payment=True), {}) == "ok"   # paid orders are never dropped
    for _ in range(10):                                 # admin id is 1 (see conftest)
        assert await mw(handler, _msg(1), {}) == "ok"


# ---- banner upload happens once, then the cached file_id is used ----
async def test_banner_is_uploaded_once_then_file_id_is_reused(monkeypatch, tmp_path):
    monkeypatch.setattr(section_media, "_FILE_IDS", {})
    path = tmp_path / "b.webp"
    path.write_bytes(b"webp")
    sent = []

    async def call(photo):
        sent.append(photo)
        return SimpleNamespace(photo=[SimpleNamespace(file_id="TG-FILE-ID")])

    await section_media._with_photo("b.webp", path, call)
    await section_media._with_photo("b.webp", path, call)
    assert type(sent[0]).__name__ == "FSInputFile" and sent[1:] == ["TG-FILE-ID"]


async def test_stale_file_id_falls_back_to_fresh_upload(monkeypatch, tmp_path):
    monkeypatch.setattr(section_media, "_FILE_IDS", {"b.webp": "STALE"})
    path = tmp_path / "b.webp"
    path.write_bytes(b"webp")

    async def call(photo):
        if photo == "STALE":
            raise TelegramBadRequest(method=SimpleNamespace(), message="Bad Request: wrong file identifier")
        return SimpleNamespace(photo=[SimpleNamespace(file_id="NEW")])

    await section_media._with_photo("b.webp", path, call)
    assert section_media._FILE_IDS["b.webp"] == "NEW"


# ---- money & catalog sync ----
async def test_balance_arithmetic_does_not_drift():
    async with SessionLocal() as s:
        user = User(telegram_id=9, username="u", full_name="U", balance=0.1)
        s.add(user)
        await s.flush()
        await add_balance(s, user, 0.2, "x")
        assert user.balance == 0.3              # plain float math gives 0.30000000000000004


async def test_catalog_sync_creates_then_updates_without_duplicates(monkeypatch):
    rows = [{"id": 1, "name": "A", "price": 100, "stock": 5, "category": "AI"},
            {"id": 2, "name": "B", "price": 50, "stock": 3, "category": "AI"}]

    async def fake_products(self):
        return rows

    monkeypatch.setattr(SandromaniaClient, "get_products", fake_products)
    async with SessionLocal() as s:
        first = await sync_sandromania_catalog(s)
    rows[0]["price"] = 120
    async with SessionLocal() as s:
        second = await sync_sandromania_catalog(s)
    assert (first["created"], first["updated"]) == (2, 0)
    assert (second["created"], second["updated"]) == (0, 2)
    async with SessionLocal() as s:
        assert len((await s.scalars(select(Product))).all()) == 2
        assert len((await s.scalars(select(Category))).all()) == 1
        product = await s.scalar(select(Product).where(Product.supplier_product_id == 1))
        assert product.price == 120.0           # imported at cost: no implicit markup
