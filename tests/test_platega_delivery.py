from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from database.engine import SessionLocal
from database.models.digital_key import DigitalKey
from database.models.order import Order
from database.models.payment import Payment
from database.models.user import User
from services.payment_service import (
    UnknownTransaction, apply_platega_state, process_platega_callback, recover_stuck_paid_orders,
)
from tests.conftest import ADMIN_TG, BUYER_TG, FakeBot, confirmed, seed_order


async def _order(order_id):
    async with SessionLocal() as s:
        return await s.get(Order, order_id)


async def test_confirmed_payment_delivers_the_code():
    """Regression: paid via Platega -> buyer used to get NOTHING (NameError: escape)."""
    ids = await seed_order()
    bot = FakeBot()
    await process_platega_callback(confirmed(payload=f"order-{ids['order']}"), bot)

    assert (await _order(ids["order"])).status == "COMPLETED"
    texts = "\n".join(bot.to(BUYER_TG))
    assert "ABCD-1234-EFGH" in texts
    assert "ChatGPT &lt;Go&gt;" in texts          # product name is HTML-escaped
    async with SessionLocal() as s:
        key = await s.scalar(select(DigitalKey))
        assert key.status == "SOLD" and key.order_id == ids["order"]




async def test_confirmed_payment_with_payer_commission_is_accepted():
    """Platega may report the order amount plus its separately disclosed payer fee."""
    ids = await seed_order(price=10.0)
    bot = FakeBot()
    await process_platega_callback({
        "id": "tx-1", "status": "CONFIRMED", "payload": f"order-{ids['order']}",
        "paymentDetails": {"amount": 10.8, "currency": "RUB"},
        "comission": 0.8, "comissionType": 0,
    }, bot)
    assert (await _order(ids["order"])).status == "COMPLETED"
    assert any("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG))


async def test_webhook_retry_does_not_duplicate_delivery():
    ids = await seed_order()
    bot = FakeBot()
    for _ in range(3):
        await process_platega_callback(confirmed(), bot)
    assert sum("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG)) == 1
    assert (await _order(ids["order"])).status == "COMPLETED"


async def test_amount_mismatch_is_rejected_and_nothing_delivered():
    ids = await seed_order()
    bot = FakeBot()
    with pytest.raises(ValueError):
        await process_platega_callback(confirmed(amount=1), bot)
    assert (await _order(ids["order"])).status == "PENDING"
    assert bot.sent == []


async def test_unknown_transaction_is_flagged_separately():
    await seed_order()
    with pytest.raises(UnknownTransaction):
        await process_platega_callback(confirmed(id="not-ours"), FakeBot())


async def test_failed_telegram_delivery_is_never_silent():
    """If the buyer can't be messaged, the order stays COMPLETED but admins are told how to resend."""
    ids = await seed_order()
    bot = FakeBot(fail_for={BUYER_TG})
    await process_platega_callback(confirmed(), bot)
    assert (await _order(ids["order"])).status == "COMPLETED"
    assert any(f"/resend {ids['order']}" in t for t in bot.to(ADMIN_TG))


async def test_paying_a_cancelled_order_still_delivers():
    ids = await seed_order(order_status="CANCELLED")
    bot = FakeBot()
    await process_platega_callback(confirmed(), bot)
    assert (await _order(ids["order"])).status == "COMPLETED"
    assert any("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG))


async def test_topup_credited_once_and_notified_once():
    await seed_order(with_order=False, price=500.0)
    bot = FakeBot()
    for _ in range(2):
        await process_platega_callback(confirmed(amount=500), bot)
    async with SessionLocal() as s:
        user = await s.scalar(select(User))
        assert user.balance == 500
    assert len(bot.to(BUYER_TG)) == 1


async def test_status_poll_response_goes_through_same_path():
    """The background poller / "check payment" button feed API responses to the same logic."""
    ids = await seed_order()
    bot = FakeBot()
    state = {"transactionId": "tx-1", "status": "CONFIRMED", "payload": f"order-{ids['order']}",
             "paymentDetails": {"amount": 377, "currency": "RUB"}}
    assert await apply_platega_state(state, "tx-1", bot) == "CONFIRMED"
    assert (await _order(ids["order"])).status == "COMPLETED"
    assert await apply_platega_state({"status": "PENDING"}, "tx-1", bot) == "PENDING"


async def test_paid_but_unclaimed_order_is_recovered():
    ids = await seed_order(order_status="PAID", payment_status="CONFIRMED",
                           created_at=datetime.utcnow() - timedelta(minutes=10))
    bot = FakeBot()
    await recover_stuck_paid_orders(bot)
    assert (await _order(ids["order"])).status == "COMPLETED"
    assert any("ABCD-1234-EFGH" in t for t in bot.to(BUYER_TG))


async def test_canceled_by_provider_cancels_pending_order():
    ids = await seed_order()
    await process_platega_callback({"id": "tx-1", "status": "CANCELED"}, FakeBot())
    assert (await _order(ids["order"])).status == "CANCELLED"
    async with SessionLocal() as s:
        assert (await s.scalar(select(Payment))).status == "CANCELED"
