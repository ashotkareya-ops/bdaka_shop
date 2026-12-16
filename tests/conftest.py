import os
import sys
import tempfile
from pathlib import Path

# Must happen before the project is imported: tests never touch the real database/provider.
_TMP = tempfile.mkdtemp()
os.environ.update({
    "BOT_TOKEN": "123456:TEST", "ADMIN_IDS": "1",
    "DATABASE_URL": f"sqlite+aiosqlite:///{_TMP}/test.db",
    "PLATEGA_MERCHANT_ID": "merchant-test", "PLATEGA_SECRET": "secret-test",
    "CURRENCY": "RUB", "PLATEGA_VERIFY_CALLBACK": "false",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest_asyncio  # noqa: E402

from database.base import Base  # noqa: E402
from database.engine import SessionLocal, engine  # noqa: E402
from database.models.category import Category  # noqa: E402
from database.models.digital_key import DigitalKey  # noqa: E402
from database.models.order import Order  # noqa: E402
from database.models.payment import Payment  # noqa: E402
from database.models.product import Product  # noqa: E402
from database.models.user import User  # noqa: E402
import database.models  # noqa: E402,F401

BUYER_TG = 555
ADMIN_TG = 1


class FakeBot:
    """Records every message; can simulate a buyer who blocked the bot."""

    def __init__(self, fail_for: set[int] | None = None):
        self.sent: list[tuple[int, str]] = []
        self.fail_for = fail_for or set()

    async def send_message(self, chat_id, text, **kwargs):
        if chat_id in self.fail_for:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text))

    async def send_document(self, chat_id, *args, **kwargs):
        self.sent.append((chat_id, "<document>"))

    def to(self, chat_id):
        return [text for cid, text in self.sent if cid == chat_id]


@pytest_asyncio.fixture(autouse=True)
async def fresh_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


async def seed_order(*, code="ABCD-1234-EFGH", order_status="PENDING", payment_status="PENDING",
                     with_order=True, price=377.0, created_at=None):
    """Create buyer + product with one key + (order) + Platega payment. Returns ids."""
    async with SessionLocal() as s:
        user = User(telegram_id=BUYER_TG, username="buyer", full_name="Buyer")
        category = Category(name="AI")
        s.add_all([user, category])
        await s.flush()
        product = Product(category_id=category.id, name="ChatGPT <Go> 1 мес", price=price)
        s.add(product)
        await s.flush()
        if code:
            s.add(DigitalKey(product_id=product.id, code=code, status="AVAILABLE"))
        order = None
        if with_order:
            order = Order(user_id=user.id, product_id=product.id, price=price, quantity=1,
                          status=order_status)
            if created_at:
                order.created_at = created_at
            s.add(order)
            await s.flush()
        payment = Payment(user_id=user.id, order_id=order.id if order else None, amount=price,
                          provider="platega", status=payment_status, external_id="tx-1",
                          payload=f"order-{order.id}" if order else "topup-1")
        s.add(payment)
        await s.commit()
        return {"user": user.id, "product": product.id, "order": order.id if order else None}


def confirmed(amount=377, payload=None, **extra):
    data = {"id": "tx-1", "amount": amount, "currency": "RUB", "status": "CONFIRMED"}
    if payload:
        data["payload"] = payload
    data.update(extra)
    return data
