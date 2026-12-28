import asyncio
import json
import math
from urllib.parse import quote

from services.delivery_data import good_batch, valid_item

import httpx

from config.settings import settings
from suppliers.sandromania.auth import build_headers


class SandromaniaAPIError(RuntimeError):
    def __init__(self, message, *, reason="supplier_error", order_id=None):
        super().__init__(message)
        self.reason = reason
        self.order_id = order_id


def _find_value(data, names):
    """Find a non-empty value by key in nested provider responses."""
    wanted = {name.lower() for name in names}
    if isinstance(data, dict):
        for key, value in data.items():
            if str(key).lower() in wanted and value not in (None, ""):
                return value
        for value in data.values():
            found = _find_value(value, names)
            if found not in (None, ""):
                return found
    elif isinstance(data, list):
        for value in data:
            found = _find_value(value, names)
            if found not in (None, ""):
                return found
    return None


SUCCESS = {"completed", "complete", "success", "successful", "done", "fulfilled", "finished", "delivered"}
FAILURE = {"failed", "failure", "error", "cancelled", "canceled", "rejected", "declined", "refunded", "expired"}
WRAPPERS = ("order", "data", "result", "response")


def envelopes(data):
    if not isinstance(data, dict):
        return
    yield data
    for key in WRAPPERS:
        yield from envelopes(data.get(key))


def _find_status(data):
    states = [str(row.get("order_status") or row.get("status") or row.get("state") or "").lower().strip()
              for row in envelopes(data)]
    if any(item in FAILURE for item in states):
        return "failed"
    return next((state for state in reversed(states) if state), "")


def _find_order_id(data):
    for key in ("order_id", "orderId", "id"):
        for row in reversed(list(envelopes(data))):
            value = row.get(key)
            if type(value) in (int, str) and str(value).strip():
                return str(value).strip()[:120]
    return None


def failure_reason(data, http_status=0):
    # Classify errors locally. Never echo arbitrary provider data in a message.
    rows = list(envelopes(data))
    info = " ".join(str(row.get(k, ""))[:500] for row in rows
                    for k in ("code", "error_code", "error", "message", "detail", "reason", "status"))
    info = info.lower().replace("_", " ").replace("-", " ")
    if http_status == 402 or any(word in info for word in
            ("insufficient balance", "insufficient funds", "low balance", "not enough funds",
             "balance too low", "not enough balance", "недостаточно средств", "недостаточно денег",
             "недостаточно баланса", "недостаточный баланс", "пополните баланс")):
        return "balance"
    if http_status in {401, 403}:
        return "auth"
    if any(word in info for word in ("out of stock", "no stock", "insufficient stock", "нет в наличии", "товар закончился")):
        return "stock"
    if http_status == 429:
        return "limit"
    if http_status >= 500:
        return "unknown"
    return "rejected" if _find_status(data) in FAILURE or http_status else "supplier_error"


def rejected(data):
    return any(row.get("ok") is False or row.get("success") is False or row.get("error")
               or row.get("errors") or row.get("error_code") for row in envelopes(data))


def _confirmed_delivery(data, product_id, quantity):
    """The partner API uses approved+paid. Never treat approval alone as payment."""
    rows = list(envelopes(data))
    status = _find_status(data)
    for row in rows:
        if str(row.get("payment_status") or "").strip().lower() in (
                "unpaid", "pending", "failed", "cancelled", "canceled", "refunded", "rejected"):
            return False
        for key, expected in (("product_id", product_id), ("quantity", quantity)):
            if row.get(key) is not None and str(row[key]).strip() != str(expected):
                raise SandromaniaAPIError("Mismatched order details", reason="unknown",
                                          order_id=_find_order_id(data))
    if status != "approved":
        return status in SUCCESS
    order = next((r for r in reversed(rows)
                  if str(r.get("status", "")).lower().strip() == "approved"), {})
    return bool(_find_order_id(data) and str(order.get("payment_status", "")).lower().strip() == "paid"
                and order.get("product_id") is not None and order.get("quantity") is not None
                and order.get("payment_source", "partner_balance") == "partner_balance")


def _find_deliveries(data):
    # Only inspect order/fulfilment fields, never docs, support, product or payment metadata.
    codes = {"cdk", "cdks", "code", "codes", "key", "keys", "activation_code", "license_key",
             "license", "serial", "serial_key"}
    links = {"activation_url", "activation_link", "redeem_url", "redeem_link",
             "delivery_url", "delivery_link", "download_url"}
    found = []
    def gather(row, inside=False):
        if isinstance(row, list):
            for value in row:
                gather(value, inside)
        elif isinstance(row, dict):
            if rejected(row) or _find_status(row) in FAILURE:
                raise SandromaniaAPIError("Rejected item", reason=failure_reason(row))
            for k, value in row.items():
                name = str(k).lower()
                if name in WRAPPERS:
                    if isinstance(value, (list, dict)):
                        gather(value, inside)
                elif name in {"deliveries", "delivery", "delivery_items", "items", "licenses", "digital_keys"}:
                    gather(value, True)
                elif (name in codes or name in links or (inside and name in {"url", "link", "value"})):
                    for item in value if isinstance(value, list) else [value]:
                        if name == "code" and (not isinstance(item, str) or item.strip().isdigit() and len(item.strip()) <= 3):
                            continue
                        if isinstance(item, (dict, list)):
                            gather(item, True)
                        elif isinstance(item, str) and item.strip():
                            if (name in links or name in {"url", "link"}) and not item.startswith(("https://", "http://")):
                                continue
                            found.append(item.strip())
        elif inside and isinstance(row, str) and row.strip():
            found.append(row.strip())
    gather(data)
    # This field duplicates delivery in the partner API. Never count the same unit twice.
    for row in reversed(list(envelopes(data))):
        text = row.get("delivery_text")
        if isinstance(text, str) and text.strip():
            items = [line.strip() for line in text.splitlines() if line.strip()]
            if found and found != items:
                raise SandromaniaAPIError("Inconsistent delivery data", reason="invalid")
            return items
    return list(dict.fromkeys(found))


class SandromaniaClient:
    """Partner API client using the configured signed-request contract."""

    def __init__(self):
        self.base_url = settings.sandromania_base_url.rstrip("/")
        self.api_key = settings.sandromania_api_key
        self.api_secret = settings.sandromania_api_secret
        self.timeout = 20.0

    def _require_credentials(self):
        if not self.api_key or not self.api_secret:
            raise SandromaniaAPIError(
                "Sandromania API credentials are not configured in .env", reason="auth"
            )

    async def _request(self, method: str, path: str, payload=None, idempotency_key=None):
        self._require_credentials()
        body = b"" if payload is None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        headers = build_headers(self.api_key, self.api_secret, method, path, body)
        headers["Accept"] = "application/json"
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as client:
            response = await client.request(
                method.upper(), path, content=body, headers=headers
            )
        try:
            data = response.json()
        except ValueError:
            data = {"raw": response.text[:1000]}

        if response.is_error or (isinstance(data, dict) and data.get("ok") is False):
            raise SandromaniaAPIError(f"Supplier HTTP {response.status_code}",
                                      reason=failure_reason(data, response.status_code if response.is_error else 0),
                                      order_id=_find_order_id(data))
        return data

    async def get_products(self):
        return await self._request("GET", "/api/v1/products")

    async def get_balance(self):
        return await self._request("GET", "/api/v1/balance")

    async def get_balance_rub(self) -> float:
        """Return supplier balance in RUB; reject unknown currency/response shapes."""
        data = await self.get_balance()
        if not isinstance(data, dict):
            raise SandromaniaAPIError("Unexpected Sandromania balance response")
        currency = _find_value(data, ("currency", "asset"))
        amount = _find_value(data, ("balance_rub",))
        if amount is None:
            amount = _find_value(data, ("balance", "available_balance", "amount", "available"))
        if amount is None:
            raise SandromaniaAPIError("Balance amount is missing in Sandromania response")
        if currency and str(currency).upper() not in {"RUB", "RUR"}:
            raise SandromaniaAPIError(f"Unsupported supplier balance currency: {currency}")
        try:
            value = float(amount)
            if isinstance(amount, bool) or not math.isfinite(value):
                raise ValueError
            return value
        except (TypeError, ValueError, OverflowError) as exc:
            raise SandromaniaAPIError("Invalid supplier balance amount") from exc

    async def create_order(self, supplier_product_id: int, quantity: int, idempotency_key: str):
        if not 1 <= quantity <= 100:
            raise ValueError("quantity must be between 1 and 100")
        if not 16 <= len(idempotency_key) <= 120:
            raise ValueError("Idempotency-Key must contain 16-120 characters")
        payload = {"product_id": int(supplier_product_id), "quantity": int(quantity)}
        return await self._request(
            "POST", "/api/v1/orders", payload=payload,
            idempotency_key=idempotency_key
        )

    async def get_order(self, order_id: str):
        path = f"/api/v1/orders/{quote(str(order_id), safe='')}"
        return await self._request("GET", path)

    async def purchase_and_wait(self, supplier_product_id: int, idempotency_key: str, quantity: int = 1):
        # One chargeable POST only. Subsequent calls are GETs for that same order.
        current = await self.create_order(supplier_product_id, quantity, idempotency_key)
        order_id = _find_order_id(current)
        attempts = max(0, settings.sandromania_poll_attempts)
        for attempt in range(attempts + 1):
            status = _find_status(current)
            reason = failure_reason(current)
            if rejected(current) or status in FAILURE or reason in {"balance", "stock"}:
                raise SandromaniaAPIError("Supplier declined", reason=reason, order_id=order_id)
            if _find_order_id(current) not in (None, order_id):
                raise SandromaniaAPIError("Mismatched supplier order", reason="unknown", order_id=order_id)
            ready = _confirmed_delivery(current, supplier_product_id, quantity)
            if ready:
                try:
                    values = _find_deliveries(current)
                except SandromaniaAPIError as exc:
                    exc.order_id = order_id
                    raise
                if any(not valid_item(v) for v in values):
                    raise SandromaniaAPIError("Invalid delivery", reason="invalid", order_id=order_id)
                if good_batch(values, quantity):
                    return {"order_id": order_id, "status": "completed", "deliveries": values,
                            "code": values[0], "delivery": values[0],
                            "delivery_type": "link" if values[0].startswith(("https://","http://")) else "code"}
                if attempt > 0 or not order_id or not attempts:
                    raise SandromaniaAPIError("Incomplete delivery", reason="incomplete", order_id=order_id)
            if not order_id or attempt == attempts:
                break
            if not ready or attempt:
                await asyncio.sleep(settings.sandromania_poll_interval)
            try:
                current = await self.get_order(order_id)
            except SandromaniaAPIError as exc:
                exc.order_id = order_id
                raise
            except Exception as exc:
                raise SandromaniaAPIError("Status unknown", reason="unknown", order_id=order_id) from exc
        raise SandromaniaAPIError("Delivery not confirmed", reason="waiting" if order_id else "unknown",
                                  order_id=order_id)
