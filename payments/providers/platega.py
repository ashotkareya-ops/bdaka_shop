from urllib.parse import quote

import httpx
from config.settings import settings


class PlategaError(RuntimeError):
    pass


OFFICIAL_BASE_URL = "https://app.platega.io"


class PlategaClient:
    def __init__(self):
        self.base_url = settings.platega_base_url.rstrip("/")

    def _headers(self):
        if not settings.platega_merchant_id or not settings.platega_secret:
            raise PlategaError("Platega credentials are not configured")
        return {
            "X-MerchantId": settings.platega_merchant_id,
            "X-Secret": settings.platega_secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def create_invoice(self, amount: float, currency: str, payload: str, description: str, telegram_id: int):
        body = {
            "paymentDetails": {"amount": round(float(amount), 2), "currency": currency},
            "description": description[:250],
            "payload": payload,
            "return": settings.platega_return_url,
            "failedUrl": settings.platega_failed_url,
            "metadata": {"user_email": f"{int(telegram_id)}@telegram.org"},
        }
        # Without paymentMethod Platega can show the methods enabled for this merchant.
        async with httpx.AsyncClient(timeout=25.0) as client:
            response = await client.post(
                f"{self.base_url}/v2/transaction/process",
                headers=self._headers(), json=body,
            )
        if not response.is_success:
            raise PlategaError(f"Platega HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise PlategaError("Platega returned invalid JSON") from None
        if not isinstance(data, dict):
            raise PlategaError("Invalid Platega response")
        transaction_id = data.get("transactionId") or data.get("id")
        redirect_url = data.get("redirect") or data.get("paymentUrl") or data.get("url")
        if not transaction_id or not redirect_url:
            raise PlategaError("Unexpected Platega response schema")
        return {"external_id": str(transaction_id), "url": str(redirect_url), "raw": data}

    async def get_transaction(self, external_id: str):
        """GET /transaction/{id}. Falls back to the official host if the configured one has no such route."""
        external_id = str(external_id)
        if not external_id or external_id in {".", ".."} or len(external_id) > 150:
            raise PlategaError("Invalid transaction id")
        external_id = quote(external_id, safe="")
        hosts = [self.base_url]
        if self.base_url != OFFICIAL_BASE_URL:
            hosts.append(OFFICIAL_BASE_URL)
        last_error = "no request made"
        async with httpx.AsyncClient(timeout=20.0) as client:
            for host in hosts:
                try:
                    response = await client.get(f"{host}/transaction/{external_id}", headers=self._headers())
                except httpx.HTTPError as exc:
                    last_error = f"network error {type(exc).__name__}"
                    continue
                if response.is_success:
                    try:
                        return response.json()
                    except ValueError:
                        last_error = "non-JSON answer"
                        continue
                last_error = f"HTTP {response.status_code}"
                if response.status_code in (401, 403):
                    break  # wrong credentials: another host will not help
        raise PlategaError(f"Platega status request failed: {last_error}")
