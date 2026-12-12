from aiohttp.test_utils import TestClient, TestServer

from config.settings import settings
from database.engine import SessionLocal
from database.models.order import Order
from payments.webhook import create_payment_app
from tests.conftest import BUYER_TG, FakeBot, confirmed, seed_order

AUTH = {"X-MerchantId": "merchant-test", "X-Secret": "secret-test"}


async def _client(bot):
    client = TestClient(TestServer(create_payment_app(bot)))
    await client.start_server()
    return client


async def test_webhook_rejects_wrong_secret():
    client = await _client(FakeBot())
    try:
        r = await client.post(settings.platega_webhook_path, json=confirmed(),
                              headers={"X-MerchantId": "merchant-test", "X-Secret": "nope"})
        assert r.status == 401
    finally:
        await client.close()


async def test_webhook_confirms_and_delivers():
    ids = await seed_order()
    bot = FakeBot()
    client = await _client(bot)
    try:
        r = await client.post(settings.platega_webhook_path, json=confirmed(), headers=AUTH)
        assert r.status == 200
    finally:
        await client.close()
    async with SessionLocal() as s:
        assert (await s.get(Order, ids["order"])).status == "COMPLETED"
    assert any("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG))


async def test_webhook_probe_and_foreign_transactions_get_200():
    client = await _client(FakeBot())
    try:
        assert (await client.post(settings.platega_webhook_path, data="", headers=AUTH)).status == 200
        assert (await client.post(settings.platega_webhook_path, json=confirmed(id="other"),
                                  headers=AUTH)).status == 200
    finally:
        await client.close()


async def test_webhook_amount_mismatch_is_400():
    await seed_order()
    client = await _client(FakeBot())
    try:
        r = await client.post(settings.platega_webhook_path, json=confirmed(amount=5), headers=AUTH)
        assert r.status == 400
    finally:
        await client.close()
