# coding: utf-8
"""BDAKA SHOP. Проверка цены в каталоге и существующем заказе.

Поместите файл рядом с main.py. Выполните в окружении бота с его настройками.
python check_supplier_price.py                 # ChatGPT GO, ID поставщика 1039
python check_supplier_price.py --product 1036  # другой ID поставщика
python check_supplier_price.py --order 18      # номер заказа вашего магазина

Только SELECT в текущей базе и GET в Sandromania. Бот, синхронизация, миграции
и покупки не запускаются. Цены не меняются. Печатаются только идентификатор
товара, номер заказа магазина, известные числовые поля и валюта. Данные выдачи,
профили покупателей и ключи API не выводятся. Отсутствие цены списания в ответе
не означает нулевую стоимость. Сверяйте её с операциями в кабинете поставщика.
"""
import argparse
import asyncio
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import re
from urllib.parse import urlsplit

CENT = Decimal("0.01")
PICK = ("retail_price", "price", "price_rub", "cost", "supplier_price", "amount")
AMOUNTS = PICK + (
    "wholesale_price", "wholesale_price_rub", "bulk_price", "partner_price",
    "discount_price", "base_price", "api_price", "buy_price", "final_price",
    "price_per_unit", "price_per_item", "unit_price", "unit_cost", "retail_price_rub",
    "total", "total_amount", "total_price", "total_cost", "amount_rub", "total_rub",
    "total_price_rub", "final_amount", "sum", "sum_rub", "paid_amount", "paid_rub",
    "debited_amount", "charged_amount", "amount_charged", "amount_debited",
    "charged_rub", "debited_rub", "balance_debit", "amount_paid", "amount_spent",
    "quantity", "qty", "min_qty", "min_quantity", "quantity_from", "min_count",
    "wholesale_min_quantity", "wholesale_min_qty", "price_1", "price_5"
)
WRAPPERS = ("data", "result", "order", "response", "pricing", "prices", "payment",
            "transaction", "totals", "wholesale", "wholesale_prices", "tiers", "price_tiers",
            "bulk_prices", "price_details", "costs", "discounts", "items", "product")


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    raw = str(value).strip().replace(",", ".").replace(" ", "")
    if not re.fullmatch(r"[+-]?[0-9]{1,10}(?:\.[0-9]{1,10})?", raw):
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def fmt(value):
    val = number(value)
    return "нет данных" if val is None else str(val.quantize(CENT, rounding=ROUND_HALF_UP))


def safe_fields(data, prefix="", level=0):
    """Allowlist only. Never dump a raw supplier response, error, CDK or URL."""
    if level > 5:
        return
    if isinstance(data, list):
        for i, obj in enumerate(data[:5]):
            yield from safe_fields(obj, f"{prefix}[{i}].", level + 1)
    if not isinstance(data, dict):
        return
    for field in AMOUNTS:
        val = number(data.get(field))
        if val is not None:
            yield f"{prefix}{field} = {val:f}"
    currency = str(data.get("currency", "")).upper()
    if currency in {"RUB", "RUR", "USD", "EUR", "USDT", "XTR"}:
        yield f"{prefix}currency = {currency}"
    for field in WRAPPERS:
        obj = data.get(field)
        if isinstance(obj, (dict, list)):
            yield from safe_fields(obj, prefix + field + ".", level + 1)


def report(data):
    lines = list(safe_fields(data))
    for line in lines[:50]:
        print("  " + line)
    if not lines:
        print("  В ответе нет распознанных полей цены.")


async def local_info(sku, order_number):
    from database.engine import SessionLocal, close_db
    from database.models import Product, Order
    from sqlalchemy import select
    try:
        async with SessionLocal() as db:
            cols = [Product.id, Product.supplier_product_id, Product.supplier_cost,
                    Product.markup_percent, Product.manual_price, Product.price]
            base = select(*cols).where(Product.supplier_name == "sandromania")
            if order_number:
                base = base.join(Order, Order.product_id == Product.id).where(Order.id == order_number)
            else:
                base = base.where(Product.supplier_product_id == sku)
            products = (await db.execute(base.limit(2))).all()
            if len(products) != 1:
                return None, None
            p = products[0]
            q = select(Order.id, Order.price, Order.quantity, Order.supplier_order_id).where(
                Order.product_id == p.id)
            if order_number:
                q = q.where(Order.id == order_number)
            else:
                q = q.where(Order.status == "COMPLETED", Order.supplier_order_id.is_not(None),
                            Order.supplier_order_id != "").order_by(Order.id.desc())
            order = (await db.execute(q.limit(1))).first()
            return p, order
    finally:
        await close_db()


async def run(sku=1039, order_number=None):
    from services.supplier_sync import _unwrap_catalog, _first, _normalize
    from suppliers.sandromania.client import SandromaniaClient
    try:
        p, order = await local_info(sku, order_number)
    except Exception:
        print("Локальная проверка не удалась. Проверь DATABASE_URL и доступ к базе.")
        p = order = None
    if p:
        sku = int(p.supplier_product_id)
        print(f"Товар магазина №{int(p.id)} · ID поставщика {sku}")
        print(f"Сохранённая база {fmt(p.supplier_cost)} ₽ · наценка {fmt(p.markup_percent)}%")
        print(f"Цена магазина {fmt(p.price)} ₽ · ручная цена {fmt(p.manual_price) if p.manual_price is not None else 'выключена'}")
    elif order_number:
        print("Заказ не найден или не связан с Sandromania.")
        return
    else:
        print(f"Проверяю только каталог для ID поставщика {sku}.")
    client = SandromaniaClient()
    endpoint = urlsplit(client.base_url)
    if endpoint.scheme != "https" or endpoint.hostname != "api.sandromania.shop" or endpoint.username:
        print("Адрес API отличается от стандартного. Запросы не выполнены.")
        return
    if not client.api_key or not client.api_secret:
        print("Нет настроек Sandromania. Нужна среда с тем же API-аккаунтом, что у бота. Не присылай ключи в чат.")
        return
    print("\nКаталог Sandromania /products сейчас")
    try:
        rows = _unwrap_catalog(await client.get_products())
        matches = [r for r in rows if str(_first(r, ("product_id","id","sku_id"))) == str(sku)]
        if len(matches) != 1:
            print("  Нет однозначного совпадения по ID. Совпадений", len(matches))
        else:
            raw = matches[0]
            report(raw)
            item = _normalize(raw)
            cost = number(item["supplier_cost"]) if item else None
            field = next((f for f in PICK if raw.get(f) not in (None, "")), None)
            if cost is not None:
                print(f"  Для расчёта бот берёт {field} = {fmt(cost)} ₽.")
                if p and p.manual_price is None and number(p.markup_percent) is not None:
                    value = round(float(cost) * (1 + float(p.markup_percent)/100), 2)
                    print(f"  При следующем пересчёте получилось бы {fmt(value)} ₽.")
    except Exception:
        print("  Не удалось прочитать каталог. Проверь доступ к API и настройки у себя.")
    print("\nПроверка уже существующей покупки")
    if not order or not order.supplier_order_id:
        print("  Номер заказа поставщика отсутствует. По каталогу нельзя установить реальное списание.")
        return
    print(f"  Заказ магазина №{int(order.id)}, количество {int(order.quantity)}, продажа всего {fmt(order.price)} ₽.")
    ref = str(order.supplier_order_id)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", ref):
        print("  Нестандартный формат номера заказа. Сверь операцию у поставщика вручную.")
        return
    try:
        result = await client.get_order(ref)
        from suppliers.sandromania.client import _find_order_id, _find_status, SUCCESS
        found = _find_order_id(result)
        if found is not None and str(found) != ref:
            print("  Номер из ответа не совпал, данные пропущены.")
            return
        if _find_status(result) not in SUCCESS:
            print("  API не подтвердил успешное завершение этого заказа.")
        print("  Известные числовые поля ответа /orders")
        report(result)
        print("  Уточни валюту, сумму за заказ и цену за единицу. Поля price и amount сами по себе не доказывают списание.")
    except Exception:
        print("  Детали существующего заказа недоступны. Сверь операцию в истории Sandromania.")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description="Сверка каталога и существующего заказа BDAKA SHOP")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--product", type=int, default=1039, help="ID товара Sandromania")
    group.add_argument("--order", type=int, help="номер заказа магазина BDAKA")
    args = parser.parse_args()
    if not 0 < (args.order if args.order is not None else args.product) < 2**31:
        parser.error("Нужен положительный целый ID.")
    try:
        asyncio.run(run(args.product, args.order))
    except Exception:
        print("Не удалось выполнить проверку. Положи файл рядом с main.py и запусти в окружении бота с настроенным .env.")
        raise SystemExit(1)
