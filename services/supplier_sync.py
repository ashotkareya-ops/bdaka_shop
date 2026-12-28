from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models.category import Category
from database.models.product import Product
from config.settings import settings
from suppliers.sandromania.client import SandromaniaClient
from utils.timeutil import utcnow

log = logging.getLogger(__name__)

_CATALOG_CACHE: tuple[float, Any] | None = None
_BROWSE_LOCK = asyncio.Lock()


def _markup(product: Product) -> float:
    """Markup in percent. No markup is added unless the admin explicitly sets one."""
    return 0.0 if product.markup_percent is None else float(product.markup_percent)


async def _load_catalog():
    global _CATALOG_CACHE
    started = time.monotonic()
    payload = await SandromaniaClient().get_products()
    if not _CATALOG_CACHE or started >= _CATALOG_CACHE[0]:
        _CATALOG_CACHE = (started, payload)
    return payload


async def _get_catalog(max_age: float):
    """Only concurrent preview requests may reuse a snapshot. Checkout always refreshes."""
    if max_age <= 0:
        return await _load_catalog()
    async with _BROWSE_LOCK:
        if _CATALOG_CACHE and time.monotonic() - _CATALOG_CACHE[0] < max_age:
            return _CATALOG_CACHE[1]
        return await _load_catalog()


class CatalogFormatError(RuntimeError):
    pass


def _first(data: dict, names: tuple[str, ...], default=None):
    for name in names:
        value = data.get(name)
        if value not in (None, ""):
            return value
    return default


def _as_number(value, *, integer=False):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace(",", ".").replace(" ", ""))
        if not math.isfinite(result) or result < 0:
            return None
        return int(result) if integer else result
    except (TypeError, ValueError):
        return None


def _unwrap_catalog(payload: Any) -> list[dict]:
    """Accept common list wrappers; fail closed if provider schema is unfamiliar."""
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = None
        for key in ("products", "items", "data", "results", "catalog"):
            value = payload.get(key)
            if isinstance(value, list):
                rows = value
                break
            if isinstance(value, dict):
                for nested in ("products", "items", "results"):
                    if isinstance(value.get(nested), list):
                        rows = value[nested]
                        break
                if rows is not None:
                    break
        if rows is None:
            raise CatalogFormatError(
                "Ответ API не содержит узнаваемый список товаров "
                "(products/items/data/results/catalog). Сверьте формат ответа с документацией поставщика."
            )
    else:
        raise CatalogFormatError("Неожиданный формат каталога поставщика.")

    normalized = [row for row in rows if isinstance(row, dict)]
    if rows and not normalized:
        raise CatalogFormatError("В списке поставщика нет объектов товаров.")
    return normalized


def _normalize(row: dict) -> dict | None:
    raw_id = _first(row, ("product_id", "id", "sku_id"))
    name = _first(row, ("name", "title", "product_name"))
    if raw_id is None or not name or not str(raw_id).isdigit():
        return None

    # Sandromania's partner catalog returns prices for the current API key.
    # Prefer the explicit retail/API price field; price_rub is kept only as a
    # compatibility fallback for older catalog payloads.
    cost = _as_number(_first(row, (
        "retail_price", "price", "price_rub", "cost", "supplier_price", "amount"
    )))
    stock = _as_number(
        _first(row, ("stock", "quantity", "available_quantity", "balance", "in_stock")),
        integer=True,
    )
    status_raw = str(_first(row, ("status", "state"), "")).strip().lower()
    explicit_available = _first(row, ("available", "is_available", "active", "is_active"))
    if isinstance(explicit_available, str):
        explicit_available = explicit_available.lower() in {"1", "true", "yes", "active", "available"}
    if explicit_available is None:
        explicit_available = status_raw not in {"disabled", "inactive", "unavailable", "out_of_stock", "hidden"}
    if stock is not None and stock <= 0:
        explicit_available = False

    category_value = _first(row, ("category_name", "category", "group", "type"), "Sandromania")
    if isinstance(category_value, dict):
        category_value = _first(category_value, ("name", "title"), "Sandromania")
    category_name = str(category_value or "Sandromania").strip()[:120] or "Sandromania"

    description = _first(row, ("description", "details", "comment"), "")
    if isinstance(description, (dict, list)):
        description = ""
    return {
        "supplier_product_id": int(raw_id),
        "name": str(name).strip()[:180],
        "description": str(description or "")[:10000],
        "supplier_cost": cost,
        "supplier_stock": stock,
        "supplier_available": bool(explicit_available),
        "category_name": category_name,
    }


async def sync_sandromania_catalog(session: AsyncSession) -> dict:
    payload = await _get_catalog(0)
    rows = _unwrap_catalog(payload)
    if not rows:
        return {"received": 0, "created": 0, "updated": 0, "skipped": 0, "unavailable": 0}

    created = updated = skipped = unavailable = 0
    now = utcnow()

    # Load everything once instead of running two queries for every supplier product.
    categories = {c.name: c for c in (await session.scalars(select(Category))).all()}
    existing = {
        str(p.supplier_product_id): p
        for p in (await session.scalars(
            select(Product).where(Product.supplier_name == "sandromania")
        )).all()
    }

    for raw in rows:
        item = _normalize(raw)
        if not item:
            skipped += 1
            continue

        product = existing.get(str(item["supplier_product_id"]))
        category = None
        if product is None or not product.category_locked:
            category = categories.get(item["category_name"])
            if category is None:
                category = Category(name=item["category_name"], is_active=True)
                session.add(category)
                await session.flush()
                categories[category.name] = category

        if product is None:
            # Publication policy only applies to new products. Subsequent syncs
            # preserve the administrator's visibility and manual price choices.
            product = Product(
                category_id=category.id,
                name=item["name"],
                price=round(item["supplier_cost"], 2) if item["supplier_cost"] is not None else 0.0,
                description=item["description"],
                is_active=bool(
                    settings.supplier_auto_publish and item["supplier_available"]
                    and item["supplier_stock"] and item["supplier_stock"] > 0
                    and item["supplier_cost"] is not None
                ),
                markup_percent=0.0,
                manual_price=None,
                supplier_name="sandromania",
                supplier_product_id=item["supplier_product_id"],
                supplier_cost=item["supplier_cost"],
                supplier_stock=item["supplier_stock"],
                supplier_available=item["supplier_available"],
                supplier_synced_at=now,
            )
            session.add(product)
            existing[str(item["supplier_product_id"])] = product
            created += 1
        else:
            if category is not None and product.category_id != category.id:
                product.catalog_position = None
                product.category_id = category.id
            product.name = item["name"]
            # Keep the description once populated: admins can customize it and
            # routine supplier sync must not overwrite their shop copy.
            if not (product.description or "").strip():
                product.description = item["description"]
            product.supplier_cost = item["supplier_cost"]
            if item["supplier_cost"] is not None and product.manual_price is None:
                product.price = round(item["supplier_cost"] * (1 + _markup(product) / 100), 2)
            product.supplier_stock = item["supplier_stock"]
            product.supplier_available = item["supplier_available"]
            product.supplier_synced_at = now
            # Preserve admin retail price and active/inactive choice.
            updated += 1

        if not item["supplier_available"]:
            unavailable += 1

    await session.commit()
    return {
        "received": len(rows),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "unavailable": unavailable,
    }


async def refresh_supplier_product_stock(session: AsyncSession, product: Product,
                                         max_age: float = 0.0) -> dict | None:
    """Refresh one mapped product from the provider catalog immediately before checkout."""
    if product.supplier_name != "sandromania" or not product.supplier_product_id:
        return None
    payload = await _get_catalog(max_age)
    for raw in _unwrap_catalog(payload):
        item = _normalize(raw)
        if item and str(item["supplier_product_id"]) == str(product.supplier_product_id):
            product.supplier_cost = item["supplier_cost"]
            if item["supplier_cost"] is not None and product.manual_price is None:
                product.price = round(item["supplier_cost"] * (1 + _markup(product) / 100), 2)
            product.supplier_stock = item["supplier_stock"]
            product.supplier_available = item["supplier_available"]
            # A cached preview with unchanged values should not write to PostgreSQL.
            if max_age <= 0 or session.is_modified(product, include_collections=False):
                product.supplier_synced_at = utcnow()
                await session.commit()
            return item
    # A mapped product missing from the current provider feed is treated as unavailable.
    product.supplier_available = False
    product.supplier_stock = 0
    product.supplier_synced_at = utcnow()
    await session.commit()
    return None


async def refresh_price_for_display(session: AsyncSession, product: Product) -> None:
    """Best-effort refresh so the price the buyer SEES equals the price that will be CHARGED."""
    if (product.supplier_name != "sandromania" or not product.supplier_product_id
            or not settings.sandromania_enabled):
        return
    try:
        await refresh_supplier_product_stock(session, product, max_age=60.0)
    except Exception:
        log.warning("Price refresh for display failed: product_id=%s", product.id, exc_info=True)
