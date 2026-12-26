import asyncio
import secrets
import hmac
import logging
from datetime import timedelta
from html import escape

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from database.models.delivery_issue import DeliveryIssue
from services import delivery_issues
from services.delivery_data import supplier_item, valid_item, good_batch
from suppliers.sandromania.client import SUCCESS, failure_reason, rejected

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
from services.review_publisher import publish_purchase_notice, queue_notice, resume_pending_notices
from utils.timeutil import utcnow

log = logging.getLogger(__name__)

# Platega statuses that end a payment without success.
PLATEGA_FINAL_FAIL = {"CANCELED", "CANCELLED", "CHARGEBACK", "CHARGEBACKED", "DISPUTED", "PARTIALLY_REFUNDED"}


class UnknownTransaction(ValueError):
    """A callback for a transaction this shop never created (e.g. another project on the same merchant)."""


def verify_callback_headers(headers) -> bool:
    if not settings.platega_enabled:
        return False
    # Compare bytes: hmac.compare_digest raises TypeError on non-ASCII str, which an attacker could trigger.
    merchant = headers.get("X-MerchantId", "").encode("utf-8", "replace")
    secret = headers.get("X-Secret", "").encode("utf-8", "replace")
    ok_merchant = hmac.compare_digest(merchant, settings.platega_merchant_id.encode("utf-8"))
    ok_secret = hmac.compare_digest(secret, settings.platega_secret.encode("utf-8"))
    return ok_merchant and ok_secret


async def _safe_send(bot, chat_id, text: str, **kwargs) -> bool:
    """Send a Telegram message; never let a blocked bot / deleted chat break payment processing."""
    try:
        await bot.send_message(chat_id, text, **kwargs)
        return True
    except Exception:
        log.warning("Could not send message to chat %s", chat_id, exc_info=True)
        return False


async def notify_admins(bot, text: str):
    """Best-effort alert to every admin; never raises."""
    for admin_id in settings.admins:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.warning("Could not notify admin %s", admin_id)


async def _deliver(bot, order_id: int, telegram_id: int | None) -> bool:
    """Send the receipt + code. A failure here must NEVER lose a paid order silently."""
    try:
        ok = await send_order_delivery(bot, order_id)
    except Exception:
        log.warning("Delivery message failed for order %s", order_id)
        ok = False
    if not ok:
        await notify_admins(
            bot,
            f"⚠️ Заказ #{order_id} выполнен, но сообщение с данными покупателю не отправлено. "
            f"Покупатель — <a href='tg://user?id={telegram_id}'>{telegram_id}</a>. "
            f"Данные сохранены. Повторите отправку командой /resend {order_id}. Новая закупка не нужна.",
        )
        if telegram_id:
            await _safe_send(
                bot, telegram_id,
                f"✅ Заказ #{order_id} оплачен и готов. Если данные не пришли, откройте "
                f"«Мои покупки» (/purchases) — заказ будет там.",
            )
    return ok


async def _process_platega_callback(data: dict, bot):
    """Apply a Platega callback / status response idempotently.

    Safe to call many times (webhook retries, the poller and the "check payment"
    button can all race): payment and order rows are locked and fulfilment is
    claimed exactly once.
    """
    details = data.get("paymentDetails") or data.get("payment_details") or {}
    external_id = str(
        data.get("transactionId") or data.get("transaction_id") or data.get("id") or ""
    )
    status = str(data.get("status") or data.get("state") or "").upper()
    if not external_id or not status:
        raise ValueError("Callback is missing transaction id/status")
    log.info("Platega event: transaction=%s status=%s", external_id, status)

    async with SessionLocal() as session:
        payment = await session.scalar(
            select(Payment).where(Payment.external_id == external_id).with_for_update()
        )
        if not payment or payment.provider != "platega":
            raise UnknownTransaction("Unknown Platega transaction")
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
            # Platega may add the payer-side commission to paymentDetails.amount.
            # Accept either the invoice amount itself or invoice + the exact
            # commission reported by Platega; never accept an arbitrary overpayment.
            commission = data.get("comission", data.get("commission"))
            try:
                commission_amount = round(float(commission), 2) if commission not in (None, "") else 0.0
            except (TypeError, ValueError):
                raise ValueError("Invalid payment commission")
            amount_matches = received_amount == expected_amount
            amount_matches_with_fee = (
                commission_amount > 0
                and round(received_amount - commission_amount, 2) == expected_amount
            )
            if not (amount_matches or amount_matches_with_fee):
                log.error(
                    "Platega amount mismatch: payment=%s expected=%s received=%s commission=%s",
                    payment.id, expected_amount, received_amount, commission_amount,
                )
                raise ValueError("Payment amount mismatch")

        if status == "CONFIRMED":
            was_confirmed = payment.status == "CONFIRMED"
            if not was_confirmed:
                payment.status = "CONFIRMED"
                payment.confirmed_at = utcnow()
            user = await session.scalar(
                select(User).where(User.id == payment.user_id).with_for_update()
            )
            if not user:
                raise ValueError("User for payment was not found")
            telegram_id = user.telegram_id

            if order is None:  # balance top-up
                if not was_confirmed:
                    from services.balance_service import add_balance
                    await add_balance(session, user, float(payment.amount),
                                      f"Пополнение баланса через Platega #{payment.id}",
                                      transaction_type="TOPUP")
                await session.commit()
                if not was_confirmed:  # a webhook retry must not spam the buyer
                    await _safe_send(
                        bot, telegram_id,
                        f"✅ <b>Баланс пополнен!</b>\nЗачислено: <b>{payment.amount:.2f} ₽</b>\n"
                        f"Текущий баланс: <b>{user.balance:.2f} ₽</b>")
                return

            # Money is received, so a cancelled-by-mistake order is still fulfilled.
            if order.status in (OrderStatus.PENDING.value, OrderStatus.CANCELLED.value):
                order.status = OrderStatus.PAID.value
            await session.commit()
            if not was_confirmed and not order.recipient_username:
                await _safe_send(bot, telegram_id,
                                 f"✅ Оплата заказа <b>#{order.id}</b> получена. Готовим товар…")
            await fulfill_paid_order(order.id, bot)
            return

        if status in PLATEGA_FINAL_FAIL:
            payment.status = "CHARGEBACKED" if status == "CHARGEBACK" else status
            if status in {"CANCELED", "CANCELLED"} and order is not None \
                    and order.status == OrderStatus.PENDING.value:
                order.status = OrderStatus.CANCELLED.value
            elif status != "CANCELED" and status != "CANCELLED":
                log.warning("Platega payment %s changed to %s; order %s needs review",
                            external_id, status, order.id if order else None)
                await notify_admins(
                    bot, f"⚠️ Platega: платёж {escape(external_id)} получил статус {status}. "
                         f"Заказ: {order.id if order else 'пополнение баланса'}. Нужна проверка.")
            await session.commit()
            return

        if payment.status != "CONFIRMED":      # never downgrade a confirmed payment
            payment.status = status[:30]
        await session.commit()


async def process_platega_callback(data: dict, bot):
    await _process_platega_callback(data, bot)
    status = str(data.get("status") or data.get("state") or "").upper()
    if status == "CONFIRMED" or status in PLATEGA_FINAL_FAIL:
        from services import payment_watch
        payment_watch.unwatch(str(data.get("transactionId") or data.get("transaction_id") or data.get("id") or ""))


async def callback_confirmed_by_api(external_id: str) -> bool | None:
    """True/False = Platega's API says CONFIRMED / something else. None = could not tell (fail open)."""
    from payments.providers.platega import PlategaClient
    try:
        state = await PlategaClient().get_transaction(external_id)
    except Exception:
        log.warning("Could not verify Platega callback %s through the API; trusting the signed callback",
                    external_id, exc_info=True)
        return None
    status = str(state.get("status") or state.get("state") or "").upper()
    if not status:
        return None
    return status == "CONFIRMED"


async def apply_platega_state(state: dict, external_id: str, bot) -> str:
    """Feed a GET /transaction/{id} response through the same code path as a callback."""
    status = str(state.get("status") or state.get("state") or "").upper()
    if status not in {"CONFIRMED"} | PLATEGA_FINAL_FAIL:
        return status
    details = state.get("paymentDetails") or state.get("payment_details") or {}
    data = {
        "id": str(state.get("transactionId") or state.get("transaction_id") or state.get("id") or external_id),
        "status": status,
    }
    if state.get("payload"):
        data["payload"] = state["payload"]
    amount = details.get("amount", state.get("amount"))
    currency = details.get("currency", state.get("currency"))
    if amount not in (None, ""):
        data["amount"] = amount
    if currency not in (None, ""):
        data["currency"] = currency
    commission = state.get("comission", state.get("commission"))
    if commission not in (None, ""):
        data["comission"] = commission
    if state.get("comissionType") is not None:
        data["comissionType"] = state["comissionType"]
    await process_platega_callback(data, bot)
    return status


async def _complete(db, order, product):
    order.status = "COMPLETED"
    await queue_notice(db, order, product)
    await db.execute(update(User).where(User.id == order.user_id).values(purchase_count=User.purchase_count + 1))
    await db.commit()


def _checked_batch(result, quantity):
    if not isinstance(result, dict):
        return [], "invalid"
    status = str(result.get("status", "")).strip().lower()
    reason = failure_reason(result)
    if rejected(result) or reason in {"balance", "stock"}:
        return [], reason
    if status and status not in SUCCESS:
        return [], "waiting" if status in {"pending", "paid", "processing"} else "rejected"
    values = result.get("deliveries")
    if values is None and status in SUCCESS:
        values = [result.get("delivery") or result.get("code")]
    if not isinstance(values, list) or not values or not all(valid_item(v) for v in values):
        return [], "invalid"
    if not good_batch(values, quantity):
        return [], "incomplete"
    return [v.strip() for v in values], None


async def _flag_order(bot, oid, reason, supplier_ref=None):
    try:
        await delivery_issues.flag(bot, oid, reason, supplier_ref)
    except Exception as exc:
        log.error("Cannot record exception for order %s (%s)", oid, type(exc).__name__)
        await notify_admins(bot, f"🚨 Заказ #{oid} оплачен. Ошибка сохранения выдачи. "
                                "Сверь заказ у поставщика. Не повторяй закупку.")


async def fulfill_paid_order(order_id: int, bot, send_telegram_delivery: bool = True):
    """One claim and one supplier POST per paid order, even with concurrent callbacks."""
    async with SessionLocal() as session:
        order = await session.get(Order, order_id, with_for_update=True)
        if not order or order.status != "PAID" or await session.get(DeliveryIssue, order_id):
            return
        product = await session.get(Product, order.product_id)
        user = await session.get(User, order.user_id)
        if not product or not user:
            log.error("Paid order %s missing product or user", order_id)
            return
        telegram_id = user.telegram_id
        if order.recipient_username:
            from services.activations import queue_paid
            await queue_paid(session, order, user, bot)
            return
        quantity = order.quantity
        linked = supplier_item(product)
        if linked and 1 <= quantity <= 100 and not order.supplier_order_id:
            # Linked products always use the supplier account. Never consume old local test keys.
            supplier_id = int(product.supplier_product_id)
            if not order.idempotency_key:
                order.idempotency_key = secrets.token_urlsafe(24)
            idem = order.idempotency_key
            order.status = "PROCESSING"
            session.add(DeliveryIssue(order_id=order_id, state="WAITING", reason="waiting",
                                      telegram=send_telegram_delivery))
            await session.commit()
            outcome = "supplier"
        else:
            keys = []
            reason = "mapping"
            if not product.supplier_name and not order.supplier_order_id and 1 <= quantity <= 100:
                reason = "local"
                while len(keys) < quantity:
                    batch = (await session.scalars(
                        select(DigitalKey).where(DigitalKey.product_id == product.id,
                            DigitalKey.status == "AVAILABLE", DigitalKey.order_id.is_(None))
                        .order_by(DigitalKey.id).with_for_update(skip_locked=True)
                        .offset(len(keys)).limit(quantity - len(keys))
                    )).all()
                    if not batch:
                        break
                    for key in batch:
                        if valid_item(key.code):
                            keys.append(key)
                        else:
                            key.status = "INVALID"
                            reason = "invalid"
            if good_batch([k.code for k in keys], quantity):
                for key in keys:
                    key.status, key.order_id = "SOLD", order_id
                await _complete(session, order, product)
                outcome = "local"
            else:
                order.status = "PROCESSING"
                session.add(DeliveryIssue(order_id=order_id, state="OPEN", reason=reason,
                                          telegram=send_telegram_delivery))
                await session.commit()
                outcome = "issue"

    if outcome == "issue":
        return await delivery_issues.notify(bot, order_id)
    if outcome == "supplier":
        try:
            async with asyncio.timeout(240):
                result = await SandromaniaClient().purchase_and_wait(supplier_id, idem, quantity)
            deliveries, reason = _checked_batch(result, quantity)
            ref = str(result.get("order_id") or "")[:120] if isinstance(result, dict) else ""
        except Exception as exc:
            log.warning("Supplier order %s uncertain (%s)", order_id, type(exc).__name__)
            reason = getattr(exc, "reason", "unknown")
            if reason in {"unknown", "supplier_error"}:
                hint = failure_reason({"message": str(exc)})
                if hint in {"balance", "stock"}:
                    reason = hint
            return await _flag_order(bot, order_id, reason, getattr(exc, "order_id", None))
        if reason:
            return await _flag_order(bot, order_id, reason, ref)
        try:
            async with SessionLocal() as db:
                order = await db.get(Order, order_id, with_for_update=True)
                issue = await db.get(DeliveryIssue, order_id, with_for_update=True)
                if not order or order.status != "PROCESSING" or not issue or issue.state != "WAITING":
                    return
                order.supplier_order_id = ref or None
                db.add_all([DigitalKey(product_id=order.product_id, order_id=order_id, code=v, status="SOLD")
                            for v in deliveries])
                await db.flush()
                await db.delete(issue)
                await _complete(db, order, product)
        except Exception as exc:
            # Database errors may contain the entire INSERT with codes. Do not log them.
            log.error("Could not store delivery for order %s (%s)", order_id, type(exc).__name__)
            return await _flag_order(bot, order_id, "duplicate" if isinstance(exc, IntegrityError) else "storage", ref)
    if send_telegram_delivery:
        await _deliver(bot, order_id, telegram_id)
    await publish_purchase_notice(bot, order_id)
    if outcome == "supplier":
        await supplier_balance_watch(bot)


# ---------------------------------------------------------------------------
# Crypto Pay (Crypto Bot)
# ---------------------------------------------------------------------------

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
            if order.recipient_username and invoice.get("currency_type", "fiat") != "fiat":
                raise ValueError("Expected fiat invoice for activation")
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
                payment.confirmed_at = utcnow()
                newly_confirmed = True
                if order.status in {OrderStatus.PENDING.value, OrderStatus.CANCELLED.value}:
                    order.status = OrderStatus.PAID.value
                user = await session.get(User, payment.user_id)
                telegram_id = user.telegram_id if user and not order.recipient_username else None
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
    """Orders that were paid but never claimed for fulfilment (crash between steps, lost callback)."""
    async with SessionLocal() as session:
        stuck_paid = (await session.scalars(
            select(Order.id).where(
                Order.status == OrderStatus.PAID.value,
                Order.created_at < utcnow() - timedelta(minutes=1),
            )
        )).all()
    for order_id in stuck_paid:
        try:
            await fulfill_paid_order(order_id, bot)
        except Exception:
            log.exception("Recovery fulfilment failed for order %s", order_id)


async def load_pending_into_watch():
    """One query at startup: re-arm the watch list after a restart."""
    from services import payment_watch

    async with SessionLocal() as session:
        rows = (await session.execute(
            select(Payment.provider, Payment.external_id).where(
                Payment.provider.in_(["platega", "cryptobot"]),
                Payment.status == "PENDING",
                Payment.external_id.is_not(None),
                Payment.created_at > utcnow() - timedelta(days=3),
            )
        )).all()
    for provider, external_id in rows:
        payment_watch.watch(provider, external_id)
    if rows:
        log.info("Watching %s unfinished payments after startup", len(rows))


async def poll_watched_payments(bot):
    """Ask the providers about unfinished payments. Touches the DB only when one changes state."""
    from services import payment_watch

    watched = payment_watch.items()
    if not watched:
        return  # nothing pending: no API calls, no database access
    platega_ids = [ext for provider, ext in watched if provider == "platega"]
    crypto_ids = [ext for provider, ext in watched if provider == "cryptobot"]

    if platega_ids and settings.platega_enabled:
        from payments.providers.platega import PlategaClient
        client = PlategaClient()
        for external_id in platega_ids:
            try:
                state = await client.get_transaction(external_id)
                status = await apply_platega_state(state, external_id, bot)
            except UnknownTransaction:
                payment_watch.unwatch(external_id)
            except Exception:
                log.warning("Platega status poll failed for %s", external_id, exc_info=True)
                continue
            else:
                if status == "CONFIRMED" or status in PLATEGA_FINAL_FAIL:
                    payment_watch.unwatch(external_id)

    if crypto_ids and settings.crypto_pay_enabled:
        from payments.providers.cryptobot import CryptoBotClient
        client = CryptoBotClient()
        for i in range(0, len(crypto_ids), 100):
            try:
                invoices = await client.get_invoices(crypto_ids[i:i + 100])
            except Exception:
                log.warning("Crypto Pay status poll failed", exc_info=True)
                continue
            for invoice in invoices:
                if str(invoice.get("status") or "").lower() not in {"paid", "expired"}:
                    continue
                try:
                    await process_cryptobot_invoice(invoice, bot)
                    payment_watch.unwatch(str(invoice.get("invoice_id")))
                except Exception:
                    log.exception("Crypto Pay invoice %s processing failed", invoice.get("invoice_id"))


async def payment_poller(bot):
    """Background loop. Idle = zero database traffic, so a serverless DB can go to sleep."""
    import asyncio
    import time
    try:
        await load_pending_into_watch()
        await recover_stuck_paid_orders(bot)
        await delivery_issues.resume(bot)
        await resume_pending_notices(bot)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Payment poller startup scan failed")
    last_recovery = time.monotonic()
    while True:
        try:
            await poll_watched_payments(bot)
            if time.monotonic() - last_recovery >= settings.stuck_orders_check_interval:
                last_recovery = time.monotonic()
                await recover_stuck_paid_orders(bot)
            if settings.sandromania_enabled:
                await supplier_balance_watch(bot)  # supplier API only, rate-limited to 30 min
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Payment polling cycle failed")
        await asyncio.sleep(max(5.0, settings.payment_poll_interval))


crypto_payment_poller = payment_poller  # backwards-compatible name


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
    payment.confirmed_at = utcnow()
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
