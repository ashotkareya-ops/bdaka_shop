"""The bot must not wake a serverless database (Neon) when there is nothing to do."""
import pytest

from database.engine import SessionLocal
from database.models.order import Order
from payments.providers.platega import PlategaClient
from services import payment_service, payment_watch
from tests.conftest import BUYER_TG, FakeBot, seed_order


@pytest.fixture(autouse=True)
def clean_watch():
    payment_watch.clear()
    yield
    payment_watch.clear()


@pytest.fixture
def forbid_db(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("database was touched while idle")
    monkeypatch.setattr(payment_service, "SessionLocal", boom)


async def test_idle_cycle_makes_no_database_calls(forbid_db):
    await payment_service.poll_watched_payments(FakeBot())  # nothing watched


async def test_pending_payment_is_polled_via_api_only(forbid_db, monkeypatch):
    calls = []

    async def fake_get(self, external_id):
        calls.append(external_id)
        return {"status": "PENDING"}

    monkeypatch.setattr(PlategaClient, "get_transaction", fake_get)
    payment_watch.watch("platega", "tx-1")
    await payment_service.poll_watched_payments(FakeBot())
    await payment_service.poll_watched_payments(FakeBot())
    assert calls == ["tx-1", "tx-1"]
    assert payment_watch.items() == [("platega", "tx-1")]   # still waiting


async def test_confirmed_payment_is_processed_then_forgotten(monkeypatch):
    ids = await seed_order()

    async def fake_get(self, external_id):
        return {"status": "CONFIRMED", "payload": f"order-{ids['order']}",
                "paymentDetails": {"amount": 377, "currency": "RUB"}}

    monkeypatch.setattr(PlategaClient, "get_transaction", fake_get)
    payment_watch.watch("platega", "tx-1")
    bot = FakeBot()
    await payment_service.poll_watched_payments(bot)
    async with SessionLocal() as s:
        assert (await s.get(Order, ids["order"])).status == "COMPLETED"
    assert any("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG))
    assert payment_watch.items() == []


async def test_webhook_path_also_forgets_the_payment():
    await seed_order()
    payment_watch.watch("platega", "tx-1")
    await payment_service.process_platega_callback(
        {"id": "tx-1", "amount": 377, "currency": "RUB", "status": "CONFIRMED"}, FakeBot())
    assert payment_watch.items() == []


def test_watch_entries_expire():
    payment_watch.watch("platega", "old", ttl=-1)
    assert payment_watch.items() == []
