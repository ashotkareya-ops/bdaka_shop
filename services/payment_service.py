import asyncio
import hmac
import logging
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from database.engine import SessionLocal
from database.models.payment import Payment
from database.models.order import Order
from database.models.product import Product
from database.models.digital_key import DigitalKey
from database.models.user import User
from config.constants import OrderStatus
from config.settings import settings
from suppliers.sandromania.client import SandromaniaClient
from services.order_delivery import send_order_delivery
from services.review_publisher import publish_purchase_notice

log = logging.getLogger(__name__)


def verify_callback_headers(headers) -> bool:
    merchant = headers.get("X-MerchantId", "")
    secret = headers.get("X-Secret", "")
    return bool(
        settings.platega_enabled
        and hmac.compare_digest(merchant, settings.platega_merchant_id)
        and hmac.compare_digest(secret, settings.platega_secret)
    )


_PLATEGA_FINAL_BAD = {"CANCELED", "CANCELLED", "CHARGEBACK", "CHARGEBACKED", "DISPUTED", "PARTIALLY_REFUNDED"}


async def _safe_send(bot, telegram_id: int, message: str) -> bool:
    """Send a Telegram message without turning a successful payment into a failed webhook."""
    try:
        await bot.send_message(telegram_id, message)
        return True
    except Exception:
        log.exception("Could not send Telegram message to %s", telegram_id)
        return False


async def process_platega_callback(data: dict, bot):
    """Apply a Platega callback/status response idempotently."""
    details = data.get("paymentDetails") or data.get("payment_details") or {}
    if not isinstance(details, dict):
        raise ValueError("Invalid payment details")
    external_id = str(data.get("transactionId") or data.get("transaction_id") or data.get("id") or "")
    status = str(data.get("status") or data.get("state") or "").upper()
    if not external_id or not status:
        raise ValueError("Callback is missing transaction id/status")
    log.info("Platega callback: transaction=%s status=%s", external_id, status)

    order_id_to_fulfil = None
    admin_alert = None
    async with SessionLocal() as session:
        payment = await session.scalar(
            select(Payment).where(Payment.external_id == external_id).with_for_update()
        )
        if not payment or payment.provider != "platega":
            raise ValueError("Unknown Platega transaction")
        order = None
        if payment.order_id is not None:
            order = await session.scalar(
                select(Order).where(Order.id == payment.order_id).with_for_update()
            )
            if not order:
                raise ValueError("Order for payment was not found")

        callback_payload = data.get("payload")
        expected_payload = payment.payload or (f"order-{order.id}" if order else "")
        if callback_payload not in (None, "") and str(callback_payload) != expected_payload:
            raise ValueError("Payment payload mismatch")

        callback_currency = details.get("currency") or data.get("currency")
        if callback_currency and str(callback_currency).upper() != settings.currency.upper():
            raise ValueError("Payment currency mismatch")

        callback_amount = details.get("amount", data.get("amount"))
        if callback_amount not in (None, ""):
            try:
                received_amount = round(float(callback_amount), 2)
            except (TypeError, ValueError):
                raise ValueError("Invalid payment amount")
            expected_amount = round(float(payment.amount), 2)
            if abs(received_amount - expected_amount) > 0.01:
                log.error("Platega amount mismatch: payment_id=%s expected=%s received=%s",
                          payment.id, expected_amount, received_amount)
                raise ValueError("Payment amount mismatch")

        if status == "CONFIRMED":
            was_confirmed = payment.status == "CONFIRMED"
            if not was_confirmed:
                payment.status = "CONFIRMED"
                payment.confirmed_at = datetime.utcnow()

            if order is None:
                user = await session.scalar(
                    select(User).where(User.id == payment.user_id).with_for_update()
                )
                if not user:
                    raise ValueError("User for top-up payment was not found")
                if not was_confirmed:
                    from services.balance_service import add_balance
                    await add_balance(session, user, float(payment.amount),
                                       f"Пополнение баланса через Platega #{payment.id}",
                                       transaction_type="TOPUP")
                await session.commit()
                if not was_confirmed:
                    await _safe_send(
                        bot, user.telegram_id,
                        f"✅ <b>Баланс пополнен!</b>\nЗачислено: <b>{payment.amount:.2f} ₽</b>\n"
                        f"Текущий баланс: <b>{user.balance:.2f} ₽</b>",
                    )
                return

            if order.status == OrderStatus.PENDING.value:
                order.status = OrderStatus.PAID.value
                order_id_to_fulfil = order.id
            elif order.status == OrderStatus.PAID.value:
                order_id_to_fulfil = order.id
            elif order.status in (OrderStatus.CANCELLED.value, OrderStatus.FAILED.value) and not was_confirmed:
                admin_alert = (
                    f"⚠️ Platega подтвердила оплату заказа #{order.id}, но заказ уже в статусе "
                    f"{order.status}. Деньги получены — проверьте заказ вручную (выдача или возврат)."
                )
            await session.commit()

        elif status in _PLATEGA_FINAL_BAD:
            normalized = "CANCELED" if status == "CANCELLED" else status
            if normalized == "CANCELED" and payment.status == "CONFIRMED":
                log.warning("Ignoring late CANCELED for confirmed payment %s", external_id)
                return
            payment.status = "CHARGEBACKED" if normalized == "CHARGEBACK" else normalized
            if normalized == "CANCELED":
                if order is not None and order.status == OrderStatus.PENDING.value:
                    order.status = OrderStatus.CANCELLED.value
            else:
                admin_alert = (
                    f"⚠️ Платёж Platega {external_id} получил статус {normalized}"
                    + (f" (заказ #{order.id})" if order else "") + ". Требуется проверка."
                )
            await session.commit()
        else:
            # Never move a confirmed payment backwards due to a delayed PENDING callback.
            if payment.status != "CONFIRMED":
                payment.status = status[:30]
                await session.commit()

    if admin_alert:
        await notify_admins(bot, admin_alert)
    if order_id_to_fulfil is not None:
        await fulfill_paid_order(order_id_to_fulfil, bot)


async def _deliver_completed_order(bot, order_id: int, telegram_id: int | None, send_telegram_delivery: bool):
    """Send goods for an order already marked COMPLETED; Telegram failures must not undo payment."""
    if send_telegram_delivery:
        delivered = False
        try:
            delivered = bool(await send_order_delivery(bot, order_id))
        except Exception:
            log.exception("Delivery message failed for completed order %s", order_id)
        if not delivered:
            await notify_admins(
                bot,
                f"⚠️ Заказ #{order_id} оплачен и выполнен, но сообщение с товаром не удалось отправить "
                f"покупателю. Покупатель может открыть заказ в «Мои покупки»; "
                f"администратор может отправить данные командой /resend {order_id}.",
            )
            if telegram_id:
                await _safe_send(
                    bot, telegram_id,
                    f"✅ Заказ #{order_id} оплачен и выполнен. Если данные не пришли, откройте "
                    f"/purchases → заказ #{order_id}.",
                )
    try:
        await publish_purchase_notice(bot, order_id)
    except Exception:
        log.exception("Could not publish purchase notice for order %s", order_id)


async def fulfill_paid_order(order_id: int, bot, send_telegram_delivery: bool = True):
    """Idempotently claim and fulfil a paid order. A claimed order is never auto-purchased twice."""
    async with SessionLocal() as session:
        order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if not order or order.status in {OrderStatus.COMPLETED.value, OrderStatus.PROCESSING.value, OrderStatus.FAILED.value}:
            return
        if order.status != OrderStatus.PAID.value:
            return
        product = await session.get(Product, order.product_id)
        user = await session.get(User, order.user_id)
        if not product or not user:
            log.error("Paid order %s missing product or user", order_id)
            return
        keys = (await session.scalars(
            select(DigitalKey).where(
                DigitalKey.product_id == product.id, DigitalKey.status == "AVAILABLE"
            ).with_for_update(skip_locked=True).limit(order.quantity or 1)
        )).all()
        if len(keys) >= (order.quantity or 1):
            for key in keys:
                key.status = "SOLD"
                key.order_id = order.id
            order.status = OrderStatus.COMPLETED.value
            user.purchase_count += 1
            await session.commit()
            await _deliver_completed_order(bot, order.id, user.telegram_id, send_telegram_delivery)
            return

        if keys:
            # Do not partially fulfil a paid order. Keep it for manual reconciliation.
            order.status = OrderStatus.PROCESSING.value
            await session.commit()
            await notify_admins(bot, f"⚠️ Заказ #{order.id}: запрошено {order.quantity} шт., локально найдено {len(keys)}. Требуется проверка остатка.")
            if send_telegram_delivery:
                await _safe_send(bot, user.telegram_id, f"Оплата заказа #{order.id} подтверждена. Проверяем наличие полного количества товара.")
            return

        if product.supplier_name != "sandromania" or not product.supplier_product_id:
            order.status = OrderStatus.PROCESSING.value
            await session.commit()
            await notify_admins(bot, f"⚠️ Заказ #{order.id} оплачен, но товара нет в наличии (нет ключей и не привязан поставщик). Нужна ручная выдача или возврат.")
            if send_telegram_delivery:
                await _safe_send(bot, user.telegram_id,
                    f"Оплата заказа #{order.id} подтверждена. Товар временно недоступен, заказ передан на проверку.")
            return

        # Claim before the external call. If the process crashes, reconcile this order manually;
        # never retry supplier purchase blindly with a fresh idempotency key.
        order.status = OrderStatus.PROCESSING.value
        await session.commit()
        supplier_id = int(product.supplier_product_id)
        idem = order.idempotency_key
        telegram_id = user.telegram_id

    try:
        result = await SandromaniaClient().purchase_and_wait(supplier_id, idem, order.quantity or 1)
    except Exception:
        log.exception("Supplier fulfilment failed/uncertain for paid order %s", order_id)
        await notify_admins(bot,
            f"⚠️ Заказ #{order_id} оплачен, но закупка у поставщика не подтверждена "
            f"(ошибка/таймаут/нет баланса у поставщика). Проверьте заказ вручную, "
            f"повторно не покупайте и при необходимости сделайте возврат клиенту.")
        if send_telegram_delivery:
            await _safe_send(bot, telegram_id,
                f"Оплата заказа #{order_id} подтверждена. Поставка обрабатывается; поддержка проверит результат.")
        return

    async with SessionLocal() as session:
        order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if not order or order.status != OrderStatus.PROCESSING.value:
            return
        order.supplier_order_id = result.get("order_id")
        deliveries = result.get("deliveries") or ([result.get("delivery") or result.get("code")] if (result.get("delivery") or result.get("code")) else [])
        if len(deliveries) >= (order.quantity or 1):
            for delivery in deliveries[:(order.quantity or 1)]:
                session.add(DigitalKey(product_id=order.product_id, order_id=order.id,
                                       code=delivery, status="SOLD"))
            order.status = OrderStatus.COMPLETED.value
            user = await session.get(User, order.user_id)
            if user:
                user.purchase_count += 1
            await session.commit()
            await _deliver_completed_order(bot, order_id, telegram_id, send_telegram_delivery)
            await supplier_balance_watch(bot)
        else:
            await session.commit()
            await notify_admins(bot,
                f"⏳ Заказ #{order_id} оплачен; поставщик принял заказ, но код ещё не выдан. Проверьте статус вручную.")
            if send_telegram_delivery:
                await _safe_send(bot, telegram_id,
                    f"Оплата заказа #{order_id} подтверждена. Поставщик обрабатывает заказ, код придёт отдельно.")


# ---------------------------------------------------------------------------
# Crypto Pay (Crypto Bot)
# ---------------------------------------------------------------------------

async def notify_admins(bot, text: str):
    """Best-effort alert to every admin; never raises."""
    for admin_id in settings.admins:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.warning("Could not notify admin %s", admin_id)


async def process_cryptobot_invoice(invoice: dict, bot) -> str:
    """
    Apply a Crypto Pay invoice state to our payment/order. Safe to call many times
    (webhook, poller and the "check payment" button can all race): the payment and
    order rows are locked and fulfilment is claimed exactly once.
    Returns the resulting payment status.
    """
    invoice_id = str(invoice.get("invoice_id") or "")
    status = str(invoice.get("status") or "").lower()
    if not invoice_id or not status:
        raise ValueError("Invoice is missing invoice_id/status")

    newly_confirmed = False
    telegram_id = None
    order_id = None
    async with SessionLocal() as session:
        payment = await session.scalar(
            select(Payment)
            .where(Payment.external_id == invoice_id, Payment.provider == "cryptobot")
            .with_for_update()
        )
        if not payment:
            raise ValueError("Unknown Crypto Pay invoice")
        if payment.order_id is None:
            return await _process_crypto_topup(session, payment, invoice, status, bot)
        order = await session.scalar(
            select(Order).where(Order.id == payment.order_id).with_for_update()
        )
        if not order:
            raise ValueError("Order for payment was not found")
        order_id = order.id

        if status == "paid":
            # Never trust the status alone: the invoice must be ours and for the exact amount.
            if str(invoice.get("payload") or "") != (payment.payload or ""):
                raise ValueError("Crypto Pay payload mismatch")
            if str(invoice.get("currency_type") or "fiat") == "fiat":
                if str(invoice.get("fiat") or "").upper() != settings.currency.upper():
                    raise ValueError("Crypto Pay currency mismatch")
                try:
                    paid_amount = round(float(invoice.get("amount")), 2)
                except (TypeError, ValueError):
                    raise ValueError("Invalid Crypto Pay amount")
                if paid_amount != round(float(payment.amount), 2):
                    raise ValueError("Crypto Pay amount mismatch")
            if payment.status != "CONFIRMED":
                payment.status = "CONFIRMED"
                payment.confirmed_at = datetime.utcnow()
                newly_confirmed = True
                if order.status == OrderStatus.PENDING.value:
                    order.status = OrderStatus.PAID.value
                user = await session.get(User, payment.user_id)
                telegram_id = user.telegram_id if user else None
            await session.commit()
        elif status == "expired":
            if payment.status == "PENDING":
                payment.status = "EXPIRED"
                if order.status == OrderStatus.PENDING.value:
                    order.status = OrderStatus.CANCELLED.value
            await session.commit()
            return payment.status
        else:
            return payment.status  # "active": still waiting for the buyer

    if newly_confirmed and telegram_id:
        try:
            await bot.send_message(
                telegram_id,
                f"✅ Оплата заказа <b>#{order_id}</b> получена. Готовим товар.",
            )
        except Exception:
            log.warning("Could not notify buyer about order %s", order_id)
    await fulfill_paid_order(order_id, bot)
    return "CONFIRMED"


async def recover_stuck_paid_orders(bot):
    """Fulfil orders that are PAID but were never claimed (e.g. crash between steps)."""
    async with SessionLocal() as session:
        stuck_paid = (await session.scalars(
            select(Order.id).where(
                Order.status == OrderStatus.PAID.value,
                Order.created_at < datetime.utcnow() - timedelta(minutes=2),
            )
        )).all()
    for order_id in stuck_paid:
        try:
            await fulfill_paid_order(order_id, bot)
        except Exception:
            log.exception("Recovery fulfilment failed for order %s", order_id)


async def poll_pending_crypto_payments(bot):
    """Check unfinished Crypto Pay invoices (works without a public webhook URL)."""
    from payments.providers.cryptobot import CryptoBotClient

    async with SessionLocal() as session:
        pending = (await session.scalars(
            select(Payment.external_id).where(
                Payment.provider == "cryptobot", Payment.status == "PENDING",
                Payment.external_id.is_not(None),
                Payment.created_at > datetime.utcnow() - timedelta(days=3),
            )
        )).all()
    if not pending:
        return
    client = CryptoBotClient()
    for i in range(0, len(pending), 100):
        chunk = list(pending[i:i + 100])
        for invoice in await client.get_invoices(chunk):
            try:
                await process_cryptobot_invoice(invoice, bot)
            except Exception:
                log.exception("Crypto Pay invoice %s processing failed", invoice.get("invoice_id"))


def _platega_state_to_callback(state: dict, external_id: str, payload) -> dict:
    """Normalize GET /transaction response to the amount originally requested from Platega.

    Platega's transaction-status response can report paymentDetails.amount as the
    payer's gross amount and expose the extra fee separately in `comission`.
    In the observed comissionType=0 mode, the gross amount is requested amount
    plus that fee. Webhook callbacks use a different schema: top-level `amount`
    is already the original payment amount, so this conversion is only applied
    to the GET-status response here.
    """
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

    details = state.get("paymentDetails") or state.get("payment_details") or {}
    if not isinstance(details, dict):
        details = {}

    data = {
        "id": str(state.get("transactionId") or state.get("transaction_id") or state.get("id") or external_id),
        "status": str(state.get("status") or state.get("state") or "").upper(),
        "payload": state.get("payload") or payload,
    }
    amount = details.get("amount", state.get("amount"))
    currency = details.get("currency", state.get("currency"))

    if amount not in (None, ""):
        try:
            gross_amount = Decimal(str(amount))
            commission_raw = state.get("comission", state.get("commission"))
            commission_type = state.get("comissionType", state.get("commissionType"))
            net_amount = gross_amount

            # This is the exact mode observed in the user's Platega responses:
            # 10.80 gross - 0.80 commission = 10.00 requested; likewise
            # 24.95 - 1.85 = 23.10. Other commission modes remain fail-closed.
            if commission_raw not in (None, ""):
                commission = Decimal(str(commission_raw))
                if not commission.is_finite() or commission < 0:
                    raise ValueError("Invalid Platega commission")
                if commission_type in (0, "0"):
                    net_amount = gross_amount - commission
                elif commission != 0:
                    raise ValueError(
                        f"Unsupported Platega commission type: {commission_type!r}"
                    )

            if not gross_amount.is_finite() or gross_amount < 0 or net_amount < 0:
                raise ValueError("Invalid Platega payment amount")
            data["amount"] = str(net_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        except (InvalidOperation, TypeError) as exc:
            raise ValueError("Invalid amount/commission in Platega status response") from exc

    if currency not in (None, ""):
        data["currency"] = currency
    return data


async def poll_pending_platega_payments(bot, include_old: bool = False):
    """Check pending Platega invoices; older abandoned invoices are checked less often."""
    from payments.providers.platega import PlategaClient

    now = datetime.utcnow()
    query = select(Payment.external_id, Payment.payload).where(
        Payment.provider == "platega", Payment.status == "PENDING",
        Payment.external_id.is_not(None), Payment.created_at > now - timedelta(days=3),
    )
    if not include_old:
        query = query.where(Payment.created_at > now - timedelta(hours=1))
    async with SessionLocal() as session:
        rows = (await session.execute(query.order_by(Payment.created_at.desc()).limit(100))).all()
    if not rows:
        return
    client = PlategaClient()
    for external_id, payload in rows:
        try:
            state = await client.get_transaction(external_id)
            data = _platega_state_to_callback(state, external_id, payload)
            log.info(
                "Platega status normalized: transaction=%s status=%s validated_amount=%s %s",
                external_id, data.get("status"), data.get("amount"), data.get("currency", ""),
            )
            if data["status"] in ("", "PENDING"):
                continue
            await process_platega_callback(data, bot)
        except httpx.HTTPStatusError as exc:
            log.warning("Platega status lookup for %s failed: HTTP %s", external_id, exc.response.status_code)
        except ValueError as exc:
            log.warning("Platega status for %s rejected: %s", external_id, exc)
        except Exception:
            log.exception("Platega status lookup for %s failed", external_id)
        await asyncio.sleep(0.2)


async def payment_poller(bot):
    """Background safety net for payment providers and stuck paid orders."""
    interval = max(5.0, settings.crypto_pay_poll_interval)
    old_every = max(1, int(900 / interval))
    cycle = 0
    while True:
        steps = []
        if settings.crypto_pay_enabled:
            steps.append(("Crypto Pay", poll_pending_crypto_payments(bot)))
        if settings.platega_enabled:
            steps.append(("Platega", poll_pending_platega_payments(bot, include_old=(cycle % old_every == 0))))
        steps.append(("stuck paid orders", recover_stuck_paid_orders(bot)))
        if settings.sandromania_enabled:
            steps.append(("supplier balance", supplier_balance_watch(bot)))
        for name, step in steps:
            try:
                await step
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Payment polling step failed: %s", name)
        cycle += 1
        await asyncio.sleep(interval)


# Backwards-compatible name for any older imports.
crypto_payment_poller = payment_poller


_last_balance_check = 0.0
_last_balance_alert = 0.0


async def supplier_balance_watch(bot, force: bool = False):
    """Warn admins when the Sandromania balance is low. Rate-limited: checks every 30 min, alerts every 6 h."""
    import time
    global _last_balance_check, _last_balance_alert
    now = time.monotonic()
    if not force and _last_balance_check and now - _last_balance_check < 1800:
        return
    _last_balance_check = now
    try:
        balance = await SandromaniaClient().get_balance_rub()
    except Exception as exc:
        log.warning("Could not read Sandromania balance (%s): %s", type(exc).__name__, exc)
        return
    if balance < settings.supplier_low_balance_rub and (
        not _last_balance_alert or now - _last_balance_alert > 6 * 3600
    ):
        _last_balance_alert = now
        await notify_admins(bot,
            f"💸 Низкий баланс у Sandromania: {balance:.2f} ₽ (порог {settings.supplier_low_balance_rub:.0f} ₽). "
            f"Пополните, иначе оплаченные заказы не смогут выполниться.")


async def _process_crypto_topup(session, payment, invoice: dict, status: str, bot) -> str:
    """Credit the internal balance for a paid Crypto Pay top-up invoice (exactly once)."""
    import re
    if status == "expired":
        if payment.status == "PENDING":
            payment.status = "EXPIRED"
        await session.commit()
        return payment.status
    if status != "paid":
        return payment.status

    if str(invoice.get("payload") or "") != (payment.payload or ""):
        raise ValueError("Crypto Pay payload mismatch")
    match = re.search(r"-usd(\d+)$", payment.payload or "")
    if not match:
        raise ValueError("Top-up payload has no amount")
    if str(invoice.get("currency_type") or "fiat") != "fiat" or str(invoice.get("fiat") or "").upper() != "USD":
        raise ValueError("Crypto Pay currency mismatch")
    try:
        paid_usd = round(float(invoice.get("amount")), 2)
    except (TypeError, ValueError):
        raise ValueError("Invalid Crypto Pay amount")
    if paid_usd != round(float(match.group(1)), 2):
        raise ValueError("Crypto Pay amount mismatch")

    if payment.status == "CONFIRMED":
        return "CONFIRMED"
    user = await session.scalar(select(User).where(User.id == payment.user_id).with_for_update())
    if not user:
        raise ValueError("User for top-up payment was not found")
    payment.status = "CONFIRMED"
    payment.confirmed_at = datetime.utcnow()
    from services.balance_service import add_balance
    await add_balance(session, user, float(payment.amount),
                      f"Пополнение через Crypto Bot #{payment.id}", transaction_type="TOPUP")
    await session.commit()
    try:
        await bot.send_message(user.telegram_id,
            f"✅ <b>Баланс пополнен!</b>\nЗачислено: <b>{payment.amount:.2f} ₽</b>\n"
            f"Текущий баланс: <b>{user.balance:.2f} ₽</b>")
    except Exception:
        log.warning("Could not notify user about top-up %s", payment.id)
    return "CONFIRMED"
