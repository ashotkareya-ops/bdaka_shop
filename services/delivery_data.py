"""Conservative checks shared by checkout, the provider, manual delivery and re-sends."""
import re
import unicodedata
from urllib.parse import urlsplit

from sqlalchemy import select

from database.models.digital_key import DigitalKey


def supplier_item(product):
    return product.supplier_name == "sandromania" and bool(product.supplier_product_id)


def placeholder(value):
    if not isinstance(value, str) or not value.strip():
        return True
    text = unicodedata.normalize("NFKC", value).casefold()
    compact = re.sub(r"[\W_]+", "", text).replace("ё", "е")
    if compact in {"", "null", "none", "undefined", "placeholder", "заглушка", "пример",
                    "code", "cdk", "код", "ключ", "key", "test", "testcode", "samplecode",
                    "examplecode", "тестовыйкод", "тестовыйключ", "тест", "error", "failed",
                    "pending", "success", "processing", "ok", "na", "notavailable", "insufficientbalance", "insufficientfunds", "outofstock", "xxxxyyyy", "xxxxyyyyzzzz"}:
        return True
    return (bool(re.fullmatch(r"[xх]{4,}", compact))
            or bool(re.fullmatch(r"(?:твой|ваш|вставьте|пример|your|my|insert|example|sample|test)?"
                                 r"(?:[cс]d[kк]|activation|license|активационный)?"
                                 r"(?:код|ключ|code|key|cdk|ссылка|link|url)(?:активации|здесь|сюда|here)?", compact))
            or bool(re.search(r"(?:твой|ваш|your)[cс]d[kк](?:код|code)", compact)))


def valid_item(value):
    if placeholder(value) or "\x00" in value:
        return False
    text = value.strip()
    if text.lower().startswith(("http:", "https:")):
        try:
            url = urlsplit(text)
            return bool(url.hostname and not url.username and not any(c.isspace() for c in text)
                        and url.hostname not in {"example.com", "example.org", "localhost"})
        except ValueError:
            return False
    return True


def good_batch(values, quantity):
    return (isinstance(values, (tuple, list)) and len(values) == quantity and quantity > 0
            and all(valid_item(v) for v in values) and len({v.strip() for v in values}) == quantity)


async def sold_items(db, order):
    if order.status != "COMPLETED" or order.recipient_username:
        return []
    values = list((await db.scalars(select(DigitalKey.code).where(
        DigitalKey.order_id == order.id, DigitalKey.product_id == order.product_id,
        DigitalKey.status == "SOLD").order_by(DigitalKey.id))).all())
    return values if good_batch(values, order.quantity) else []


async def stock_count(db, product):
    if product.supplier_name or product.activation_prompt:
        return 0
    # Do not count templates, even if an older importer added them after the upgrade.
    values = await db.scalars(select(DigitalKey.code).where(
        DigitalKey.product_id == product.id, DigitalKey.order_id.is_(None),
        DigitalKey.status == "AVAILABLE"))
    return sum(valid_item(value) for value in values)
