import logging
from aiohttp import web
from config.settings import settings
from services.payment_service import (
    verify_callback_headers, process_platega_callback, process_cryptobot_invoice,
    UnknownTransaction, callback_confirmed_by_api,
)
from payments.providers.cryptobot import verify_webhook_signature

log = logging.getLogger(__name__)


def create_payment_app(bot):
    app = web.Application(client_max_size=64 * 1024)

    async def platega_webhook(request: web.Request):
        if not verify_callback_headers(request.headers):
            raise web.HTTPUnauthorized(text="Unauthorized")
        try:
            data = await request.json()
        except ValueError:
            # Platega probes the URL when it is saved in the dashboard: answer 200.
            log.info("Platega webhook: empty/non-JSON request (reachability probe)")
            return web.Response(status=200)
        if not isinstance(data, dict) or not (
            data.get("id") or data.get("transactionId") or data.get("transaction_id")
        ):
            log.info("Platega webhook: request without transaction id ignored")
            return web.Response(status=200)
        external_id = str(data.get("transactionId") or data.get("transaction_id") or data.get("id"))
        if str(data.get("status") or "").upper() == "CONFIRMED" and settings.platega_verify_callback:
            if await callback_confirmed_by_api(external_id) is False:
                # Platega itself does not (yet) say CONFIRMED: forged callback or a race. Ask for a retry.
                log.warning("Platega callback for %s says CONFIRMED but the API disagrees", external_id)
                raise web.HTTPServiceUnavailable(text="Payment is not confirmed yet")
        try:
            await process_platega_callback(data, bot)
        except UnknownTransaction as exc:
            # Not our transaction (e.g. same merchant used by another project): stop retries.
            log.warning("Ignored Platega callback: %s (%s)", exc, data.get("id"))
        except ValueError as exc:
            log.warning("Rejected Platega callback: %s", exc)
            raise web.HTTPBadRequest(text="Invalid callback")
        except Exception:
            log.exception("Platega callback processing failed")
            raise web.HTTPInternalServerError(text="Processing failed")
        return web.Response(status=200)

    async def cryptobot_webhook(request: web.Request):
        raw = await request.read()
        signature = request.headers.get("crypto-pay-api-signature", "")
        if not settings.crypto_pay_enabled or not verify_webhook_signature(
            settings.crypto_pay_token, raw, signature
        ):
            raise web.HTTPUnauthorized(text="Unauthorized")
        try:
            update = await request.json()
            if isinstance(update, dict) and update.get("update_type") == "invoice_paid":
                await process_cryptobot_invoice(update.get("payload") or {}, bot)
        except ValueError as exc:
            log.warning("Rejected Crypto Pay webhook: %s", exc)
            raise web.HTTPBadRequest(text="Invalid callback")
        except Exception:
            log.exception("Crypto Pay webhook processing failed")
            raise web.HTTPInternalServerError(text="Processing failed")
        return web.Response(status=200)

    app.router.add_post(settings.platega_webhook_path, platega_webhook)
    if settings.crypto_pay_enabled:
        app.router.add_post(settings.crypto_pay_webhook_path, cryptobot_webhook)
    async def health(request: web.Request):
        return web.json_response({"status": "ok"})

    app.router.add_get("/health", health)
    return app
