from types import SimpleNamespace

import httpx
import pytest

from config.settings import settings
from database.engine import SessionLocal
from database.models.category import Category
from database.models.product import Product
from database.models.user import User
from payments.providers import platega as platega_mod
from payments.providers.platega import PlategaClient, PlategaError
from services.supplier_sync import _markup


def test_zero_markup_is_not_replaced_by_default_30():
    assert _markup(SimpleNamespace(markup_percent=0.0)) == 0.0
    assert _markup(SimpleNamespace(markup_percent=None)) == 0.0
    assert _markup(SimpleNamespace(markup_percent=45)) == 45.0


class FakeCallback:
    def __init__(self):
        self.from_user = SimpleNamespace(id=555)
        self.alerts = []

    async def answer(self, text="", show_alert=False):
        self.alerts.append(text)


async def test_checkout_refuses_to_charge_a_different_price(monkeypatch):
    """Screen showed 21.00, supplier repricing says 27.30 -> do not create an order silently."""
    from bot.handlers import orders
    import services.supplier_sync as sync

    async with SessionLocal() as s:
        s.add(User(telegram_id=555, username="b", full_name="B"))
        cat = Category(name="Adobe")
        s.add(cat)
        await s.flush()
        product = Product(category_id=cat.id, name="adobe", price=21.0, supplier_name="sandromania",
                          supplier_product_id="1", supplier_stock=5, supplier_available=True)
        s.add(product)
        await s.commit()
        pid = product.id

    async def fake_refresh(session, product, max_age=0.0):
        product.price = 27.30
        product.supplier_stock = 5
        product.supplier_available = True
        return {"ok": True}

    monkeypatch.setattr(sync, "refresh_supplier_product_stock", fake_refresh)
    monkeypatch.setattr(type(settings), "sandromania_enabled", property(lambda self: True))
    cb = FakeCallback()
    async with SessionLocal() as session:
        assert await orders._prepare_checkout(cb, session, pid, 1) is None
    assert any("27.30" in a for a in cb.alerts)


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(platega_mod.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_status_check_falls_back_to_official_host(monkeypatch):
    monkeypatch.setattr(settings, "platega_base_url", "https://api.payplatform.cc")

    def handler(request):
        if request.url.host == "app.platega.io":
            return httpx.Response(200, json={"status": "PENDING"})
        return httpx.Response(404, text="no such route")

    _mock_http(monkeypatch, handler)
    assert (await PlategaClient().get_transaction("tx-1"))["status"] == "PENDING"


async def test_status_check_error_explains_itself(monkeypatch):
    monkeypatch.setattr(settings, "platega_base_url", "https://api.payplatform.cc")
    _mock_http(monkeypatch, lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(PlategaError, match="HTTP 500"):
        await PlategaClient().get_transaction("tx-1")


async def test_wrong_credentials_do_not_try_other_hosts(monkeypatch):
    monkeypatch.setattr(settings, "platega_base_url", "https://api.payplatform.cc")
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(401, text="bad secret")

    _mock_http(monkeypatch, handler)
    with pytest.raises(PlategaError, match="401"):
        await PlategaClient().get_transaction("tx-1")
    assert hosts == ["api.payplatform.cc"]
