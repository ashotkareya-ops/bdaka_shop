from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text

from config.settings import settings
from database.engine import engine, init_db, SessionLocal
from services import partner_order_worker as worker, shop_settings, supplier_price_scheduler as scheduler


async def test_settings_cold_read_one_query():
    shop_settings.clear_cache()
    calls = []
    def record(*args):
        calls.append(args[2])
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with SessionLocal() as db:
            for _ in range(2):
                for key in shop_settings.DEFAULTS:
                    assert await shop_settings.get_shop_setting(db, key) == shop_settings.DEFAULTS[key]
            assert len(calls) == 1
            await shop_settings.set_shop_setting(db, "shop_news_url", "https://t.me/updated")
            assert await shop_settings.get_shop_setting(db, "shop_news_url") == "https://t.me/updated"
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
        shop_settings.clear_cache()


async def test_old_orders_gain_quantity_exactly_once():
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE orders DROP COLUMN quantity"))
        await conn.execute(text("INSERT INTO orders(id,user_id,product_id,price,status,created_at) VALUES (9,1,1,5,'PAID',CURRENT_TIMESTAMP)"))
    await init_db()
    await init_db()
    async with SessionLocal() as db:
        assert await db.scalar(text("SELECT quantity FROM orders WHERE id=9")) == 1


async def test_worker_stops_when_queue_absent(monkeypatch):
    monkeypatch.setattr(settings, "partner_worker_enabled", True)
    check = AsyncMock(return_value=False)
    claim = AsyncMock()
    monkeypatch.setattr(worker, "_jobs_table_exists", check)
    monkeypatch.setattr(worker, "_claim_job", claim)
    import asyncio
    await asyncio.wait_for(worker.partner_order_worker(None), timeout=1)
    check.assert_awaited_once()
    claim.assert_not_awaited()


async def test_worker_disabled_does_not_query(monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr(settings, "partner_worker_enabled", False)
    monkeypatch.setattr(worker, "_jobs_table_exists", check)
    await worker.partner_order_worker(None)
    check.assert_not_awaited()


async def test_supplier_schedule_uses_env(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setattr(settings, "supplier_sync_interval_seconds", 7200)
    monkeypatch.setattr(type(settings), "sandromania_enabled", property(lambda _: False))
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(scheduler, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await scheduler.supplier_price_sync_loop()
    sleep.assert_awaited_once_with(7200)


@pytest.mark.parametrize("auto", [True, False])
async def test_auto_publish_only_applies_to_new_rows(monkeypatch, auto):
    from database.models.product import Product
    from services.supplier_sync import sync_sandromania_catalog
    from suppliers.sandromania.client import SandromaniaClient
    from sqlalchemy import select
    monkeypatch.setattr(settings, "supplier_auto_publish", auto)
    monkeypatch.setattr(SandromaniaClient, "get_products", AsyncMock(
        return_value=[dict(id=123, name="Fixture", price=10, stock=5, category="Demo")]))
    async with SessionLocal() as db:
        await sync_sandromania_catalog(db)
        product = await db.scalar(select(Product))
        assert product.is_active is auto
        product.is_active = not auto
        product.price = product.manual_price = 17
        await db.commit()
        await sync_sandromania_catalog(db)
        await db.refresh(product)
        assert product.is_active == (not auto)
        assert product.manual_price == product.price == 17
