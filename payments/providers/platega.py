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
        try:
            data = response.json()
        except ValueError:
            data = {"raw": response.text[:500]}
        if response.is_error:
            raise PlategaError(f"Platega HTTP {response.status_code}: {data}")
        transaction_id = data.get("transactionId") or data.get("id")
        redirect_url = data.get("redirect") or data.get("paymentUrl") or data.get("url")
        if not transaction_id or not redirect_url:
            raise PlategaError(f"Unexpected Platega response schema: {data}")
        return {"external_id": str(transaction_id), "url": str(redirect_url), "raw": data}

    async def get_transaction(self, external_id: str):
        """GET /transaction/{id}. Falls back to the official host if the configured one has no such route."""
        hosts = [self.base_url]
        if self.base_url != OFFICIAL_BASE_URL:
            hosts.append(OFFICIAL_BASE_URL)
        last_error = "no request made"
        async with httpx.AsyncClient(timeout=20.0) as client:
            for host in hosts:
                try:
                    response = await client.get(f"{host}/transaction/{external_id}", headers=self._headers())
                except httpx.HTTPError as exc:
                    last_error = f"{host}: network error {exc!r}"
                    continue
                if response.is_success:
                    try:
                        return response.json()
                    except ValueError:
                        last_error = f"{host}: non-JSON answer {response.text[:200]!r}"
                        continue
                last_error = f"{host}: HTTP {response.status_code} {response.text[:200]!r}"
                if response.status_code in (401, 403):
                    break  # wrong credentials: another host will not help
        raise PlategaError(f"Platega status request failed: {last_error}")
