import logging
import secrets
from html import escape

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery
from sqlalchemy import select

from bot.keyboards.payments import invoice_keyboard, payment_method_keyboard
from bot.keyboards.products import quantity_keyboard
from config.constants import OrderStatus
from config.settings import settings
from services.delivery_data import stock_count, supplier_item
from database.models.order import Order
from database.models.payment import Payment
from database.models.product import Product
from database.models.transaction import Transaction
from database.models.user import User
from payments.providers.platega import PlategaClient
from services import payment_watch
from services.activations import (available, snapshot, star_amount as _stars_for_rubles, username,
                                  activation_total, valid_quantity, quantity_line)
from utils.timeutil import utcnow

router = Router()
log = logging.getLogger(__name__)

MAX_QTY = 100
STARS_ORDER_PREFIX = "stars-order-"


class QuantityStates(StatesGroup):
    waiting_for_quantity = State()


# ---------------------------------------------------------------------------
# Small helpers shared by every screen
# ---------------------------------------------------------------------------

async def _edit(callback: CallbackQuery, text: str, markup) -> None:
    """Edit the current screen (photo caption or plain text); ignore 'not modified'."""
    try:
        if callback.message.photo:
            await callback.message.edit_caption(caption=text, reply_markup=markup)
        else:
            await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


async def _max_quantity(session, product: Product) -> int:
    if product.activation_prompt:
        return 0
    if supplier_item(product):
        stock = int(product.supplier_stock or 0) if product.supplier_available else 0
    else:
        stock = await stock_count(session, product)
    return max(0, min(stock, MAX_QTY))


def _quantity_text(product: Product, quantity: int, max_quantity: int) -> str:
    return (
        f"🛒 <b>Выбор количества</b>\n"
        f"Товар: <b>{escape(product.name)}</b>\n"
        f"Цена за 1 шт.: <b>{product.price:.2f} ₽</b>\n"
        f"Доступно: <b>{max_quantity} шт.</b>\n\n"
        f"Количество: <b>{quantity}</b>\n"
        f"Итого: <b>{float(product.price) * quantity:.2f} ₽</b>"
    )


async def _refresh_display(session, product: Product) -> None:
    """Show the buyer the price they will really pay (supplier products reprice from cost)."""
    if supplier_item(product):
        from services.supplier_sync import refresh_price_for_display
        await refresh_price_for_display(session, product)


async def _user_balance(session, telegram_id: int) -> float:
    value = await session.scalar(select(User.balance).where(User.telegram_id == telegram_id))
    return float(value or 0)


async def _show_payment_methods(callback: CallbackQuery, session, product: Product, quantity: int):
    await _refresh_display(session, product)
    total = float(product.price) * quantity
    balance = await _user_balance(session, callback.from_user.id)
    text = (
        f"🛒 <b>Оформление заказа</b>\n"
        f"Товар: <b>{escape(product.name)}</b>\n"
        f"🔢 Количество: <b>{quantity}</b>\n"
        f"💰 К оплате: <b>{total:.2f} ₽</b>\n"
        f"💳 Ваш баланс: <b>{balance:.2f} ₽</b>\n\n"
        f"Выберите способ оплаты. После подтверждения оплаты мы начнём выдачу товара."
    )
    await _edit(callback, text, payment_method_keyboard(product.id, quantity, balance=balance, total=total))


# ---------------------------------------------------------------------------
# Choosing the quantity
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("buy:"))
async def buy_product(callback: CallbackQuery, session, state: FSMContext):
    parts = callback.data.split(":")
    if len(parts) == 2:
        try:
            product_id = int(parts[1])
        except ValueError:
            await callback.answer("Некорректный товар", show_alert=True)
            return
        product = await session.get(Product, product_id)
        if not product or not product.is_active or product.activation_prompt:
            await callback.answer("Товар недоступен", show_alert=True)
            return
        await _refresh_display(session, product)
        max_quantity = await _max_quantity(session, product)
        if max_quantity <= 0:
            await callback.answer("Товар временно отсутствует", show_alert=True)
            return
        await state.clear()
        if max_quantity == 1:
            # Nothing to choose: go straight to payment.
            await _show_payment_methods(callback, session, product, 1)
        else:
            await _edit(callback, _quantity_text(product, 1, max_quantity),
                        quantity_keyboard(product_id, 1, max_quantity))
        await callback.answer()
        return
    if len(parts) == 4 and parts[1] == "balance":
        return await callback.answer("Откройте товар заново для безопасной оплаты.", show_alert=True)
    if len(parts) != 4 and not (len(parts) == 5 and parts[1] == "balance" and len(parts[4]) == 24):
        await callback.answer("Некорректный запрос", show_alert=True)
        return
    method, raw_product_id, raw_quantity = parts[1], parts[2], parts[3]
    try:
        product_id, quantity = int(raw_product_id), int(raw_quantity)
    except ValueError:
        await callback.answer("Некорректный товар или количество", show_alert=True)
        return
    if not 1 <= quantity <= MAX_QTY:
        await callback.answer(f"Можно заказать от 1 до {MAX_QTY} штук за один заказ", show_alert=True)
        return
    handlers = {
        "stars": create_stars_order,
        "crypto": create_crypto_order,
        "platega": create_platega_order,
        "balance": create_balance_order,
    }
    handler = handlers.get(method)
    if handler is None:
        await callback.answer("Неизвестный способ оплаты", show_alert=True)
        return
    if method == "balance":
        return await handler(callback, session, product_id, quantity, checkout_token=parts[4])
    await handler(callback, session, product_id, quantity)


@router.callback_query(F.data.startswith("qty:change:"))
async def change_quantity(callback: CallbackQuery, session):
    try:
        _, _, raw_id, raw_qty = callback.data.split(":")
        product_id, quantity = int(raw_id), int(raw_qty)
    except ValueError:
        await callback.answer("Некорректный запрос", show_alert=True)
        return
    product = await session.get(Product, product_id)
    if not product:
        await callback.answer("Товар не найден", show_alert=True)
        return
    max_quantity = await _max_quantity(session, product)
    if max_quantity <= 0:
        await callback.answer("Товар закончился", show_alert=True)
        return
    quantity = max(1, min(quantity, max_quantity))
    await _edit(callback, _quantity_text(product, quantity, max_quantity),
                quantity_keyboard(product_id, quantity, max_quantity))
    await callback.answer()


@router.callback_query(F.data.startswith("qty:custom:"))
async def request_custom_quantity(callback: CallbackQuery, state: FSMContext):
    product_id = int(callback.data.split(":")[2])
    await state.update_data(quantity_product_id=product_id)
    await state.set_state(QuantityStates.waiting_for_quantity)
    await callback.message.answer(f"Введите нужное количество числом (от 1 до {MAX_QTY}). Для отмены — /cancel.")
    await callback.answer()


@router.message(QuantityStates.waiting_for_quantity, F.text, ~F.text.startswith("/"))
async def save_custom_quantity(message: Message, state: FSMContext, session):
    try:
        quantity = int((message.text or "").strip())
    except ValueError:
        await message.answer(f"Введите целое число от 1 до {MAX_QTY} (или /cancel).")
        return
    if not 1 <= quantity <= MAX_QTY:
        await message.answer(f"Количество должно быть от 1 до {MAX_QTY}.")
        return
    data = await state.get_data()
    product = await session.get(Product, int(data["quantity_product_id"]))
    if not product:
        await state.clear()
        await message.answer("Товар не найден.")
        return
    max_quantity = await _max_quantity(session, product)
    if quantity > max_quantity:
        await message.answer(f"Сейчас доступно только {max_quantity} шт. Введите меньшее количество.")
        return
    await state.clear()
    await message.answer(
        _quantity_text(product, quantity, max_quantity),
        reply_markup=quantity_keyboard(product.id, quantity, max_quantity),
    )


@router.callback_query(F.data.startswith("qty:confirm:"))
async def confirm_quantity(callback: CallbackQuery, session):
    try:
        _, _, raw_id, raw_qty = callback.data.split(":")
        product_id, quantity = int(raw_id), int(raw_qty)
    except ValueError:
        await callback.answer("Некорректный запрос", show_alert=True)
        return
    product = await session.get(Product, product_id)
    if not product or not product.is_active or product.activation_prompt:
        await callback.answer("Товар недоступен", show_alert=True)
        return
    await _show_payment_methods(callback, session, product, quantity)
    await callback.answer()


# ---------------------------------------------------------------------------
# Checkout: one shared validation for every payment method
# ---------------------------------------------------------------------------

async def _prepare_checkout(callback: CallbackQuery, session, product_id: int, quantity: int,
                            *, activation=None, method=None):
    """Validate product, stock and buyer. Returns (user, product, use_supplier) or None (alert shown)."""
    tg = callback.from_user.id
    user = await session.scalar(select(User).where(User.telegram_id == tg))
    if not user:
        log.warning("Checkout rejected: user_not_found telegram_id=%s", tg)
        await callback.answer("Профиль покупателя не найден. Отправьте /start и повторите попытку.", show_alert=True)
        return None
    product = await session.get(Product, product_id, with_for_update=bool(activation),
                                populate_existing=bool(activation))
    if not product:
        await callback.answer("Товар не найден. Обновите каталог.", show_alert=True)
        return None
    if not product.is_active:
        await callback.answer("Этот товар временно недоступен.", show_alert=True)
        return None
    if product.price is None or float(product.price) <= 0:
        log.warning("Checkout rejected: invalid_price product_id=%s price=%s", product_id, product.price)
        await callback.answer("У товара некорректная цена. Обратитесь в поддержку.", show_alert=True)
        return None

    if activation or product.activation_prompt:
        # The token comes from the user's current FSM. Never accept a name from callback_data.
        if (not activation or not valid_quantity(product, quantity)
                or activation.get("quantity", 1) != quantity or activation.get("owner") != tg
                or activation.get("offer") != snapshot(product) or not activation.get("token")
                or not username(activation.get("recipient", ""))
                or not await available(session, product)
                or (product.activation_stars_only and method != "stars")):
            await callback.answer("Данные изменились. Снова откройте товар и укажите получателя.", show_alert=True)
            return None
        # The product lock serializes two method buttons for the same checkout in Postgres.
        key = "activation:" + activation["token"]
        if await session.scalar(select(Order.id).where(Order.idempotency_key == key)):
            await callback.answer("Заказ уже создан. Проверьте счёт или «Мои покупки».", show_alert=True)
            return None
        return user, product, False

    local_count = await stock_count(session, product)
    if 0 < local_count < quantity:
        await callback.answer(f"На складе доступно только {local_count} шт.", show_alert=True)
        return None
    use_supplier = supplier_item(product)
    if local_count < quantity and not use_supplier:
        await callback.answer("Товар временно отсутствует", show_alert=True)
        return None
    if use_supplier:
        if not settings.sandromania_enabled:
            await callback.answer("Интеграция поставщика не настроена", show_alert=True)
            return None
        price_before = float(product.price)
        try:
            from services.supplier_sync import refresh_supplier_product_stock
            live_item = await refresh_supplier_product_stock(session, product)
        except Exception:
            log.exception("Supplier stock check failed for product_id=%s", product.id)
            await callback.answer("Не удалось проверить наличие. Попробуйте позже.", show_alert=True)
            return None
        if (live_item is None or not product.supplier_available
                or not product.supplier_stock or product.supplier_stock < quantity):
            await callback.answer("Товар закончился.", show_alert=True)
            return None
        if abs(float(product.price) - price_before) > 0.004:
            # Never charge an amount different from the one on the buyer's screen.
            await callback.answer(
                f"Цена товара изменилась: теперь {float(product.price):.2f} ₽. "
                "Откройте оформление заново, чтобы увидеть актуальную сумму.", show_alert=True)
            return None
    log.info("Checkout started: telegram_id=%s product_id=%s qty=%s", tg, product_id, quantity)
    return user, product, use_supplier


def _new_order(user: User, product: Product, quantity: int, use_supplier: bool, status: str, activation=None) -> Order:
    return Order(
        user_id=user.id, product_id=product.id,
        price=activation_total(product, quantity) if activation else float(product.price) * quantity,
        quantity=quantity, status=status,
        idempotency_key=("activation:" + activation["token"] if activation else
                         secrets.token_urlsafe(24) if use_supplier else None),
        recipient_username=activation["recipient"] if activation else None,
        activation_title=product.name if activation else None,
    )


# ---------------------------------------------------------------------------
# Telegram Stars
# ---------------------------------------------------------------------------

async def create_stars_order(callback: CallbackQuery, session, product_id: int, quantity: int = 1, *, activation=None):
    prepared = await _prepare_checkout(callback, session, product_id, quantity, activation=activation, method="stars")
    if not prepared:
        return
    user, product, use_supplier = prepared
    order = _new_order(user, product, quantity, use_supplier, OrderStatus.PENDING.value, activation)
    session.add(order)
    await session.flush()
    payment = Payment(
        user_id=user.id, order_id=order.id, amount=order.price,
        provider="telegram_stars", status="PENDING", payload=f"{STARS_ORDER_PREFIX}{order.id}",
    )
    session.add(payment)
    await session.commit()

    try:
        await callback.message.answer_invoice(
            title=product.name[:32],
            description=(f"Заказ #{order.id} · {quantity} шт. · для @{order.recipient_username} · ручная выдача"
                         if activation else f"BDAKA SHOP — заказ #{order.id}"),
            payload=payment.payload,
            currency="XTR",
            prices=[LabeledPrice(label=f"{product.name[:22]} x{quantity}"[:32], amount=_stars_for_rubles(order.price))],
        )
    except Exception:
        log.exception("Could not send Stars invoice for order_id=%s", order.id)
        order.status = OrderStatus.FAILED.value
        payment.status = "FAILED"
        await session.commit()
        await callback.answer("Не удалось создать счёт Telegram Stars", show_alert=True)
        return
    await callback.answer("Счёт Telegram Stars создан")


# Only orders: top-ups use the "stars-topup-" prefix and are handled in balance.py.
@router.pre_checkout_query(F.invoice_payload.startswith(STARS_ORDER_PREFIX))
async def validate_stars_order(query: PreCheckoutQuery, session):
    payment = await session.scalar(
        select(Payment).where(Payment.payload == query.invoice_payload).with_for_update()
    )
    if (
        not payment or payment.provider != "telegram_stars" or payment.order_id is None
        or payment.status != "PENDING" or query.currency != "XTR"
        or query.total_amount != _stars_for_rubles(payment.amount)
    ):
        await query.answer(ok=False, error_message="Счёт недействителен. Создайте новый.")
        return
    order = await session.get(Order, payment.order_id)
    user = await session.get(User, payment.user_id)
    if (not order or order.status != OrderStatus.PENDING.value
            or not user or user.telegram_id != query.from_user.id
            or order.user_id != payment.user_id or order.price != payment.amount):
        await query.answer(ok=False, error_message="Заказ недействителен или принадлежит другому пользователю.")
        return
    if order.recipient_username:
        item = await session.get(Product, order.product_id)
        if (not await available(session, item) or not valid_quantity(item, order.quantity)
                or activation_total(item, order.quantity) != order.price
                or item.name != order.activation_title):
            return await query.answer(ok=False, error_message="Товар изменился. Откройте его заново в каталоге.")
    await query.answer(ok=True)


@router.message(F.successful_payment.invoice_payload.startswith(STARS_ORDER_PREFIX))
async def confirm_stars_order(message: Message, session):
    successful = message.successful_payment
    payment = await session.scalar(
        select(Payment).where(Payment.payload == successful.invoice_payload).with_for_update()
    )
    if (
        not payment or payment.provider != "telegram_stars"
        or payment.order_id is None or successful.currency != "XTR"
        or successful.total_amount != _stars_for_rubles(payment.amount)
    ):
        log.error("Unmatched Telegram Stars order payment from user=%s", message.from_user.id)
        await message.answer("Не удалось сопоставить оплату с заказом. Обратитесь в поддержку.")
        return

    order = await session.scalar(select(Order).where(Order.id == payment.order_id).with_for_update())
    user = await session.get(User, payment.user_id)
    if (not order or not user or user.telegram_id != message.from_user.id
            or order.user_id != payment.user_id or order.price != payment.amount):
        await message.answer("Не удалось подтвердить владельца заказа. Обратитесь в поддержку.")
        return
    if payment.status == "CONFIRMED":
        await message.answer("Оплата этого заказа уже была обработана.")
        return
    if order.status not in (OrderStatus.PENDING.value, OrderStatus.CANCELLED.value):
        await message.answer("Статус заказа изменился. Обратитесь в поддержку.")
        return

    payment.status = "CONFIRMED"
    payment.external_id = successful.telegram_payment_charge_id
    payment.confirmed_at = utcnow()
    order.status = OrderStatus.PAID.value
    await session.commit()

    if not order.recipient_username:
        await message.answer(f"✅ Оплата заказа <b>#{order.id}</b> подтверждена в Telegram Stars. Готовим товар…")
    from services.payment_service import fulfill_paid_order
    await fulfill_paid_order(order.id, message.bot)


# ---------------------------------------------------------------------------
# Platega (card / SBP)
# ---------------------------------------------------------------------------

async def create_platega_order(callback: CallbackQuery, session, product_id: int, quantity: int = 1, *, activation=None):
    if not settings.platega_enabled:
        await callback.answer("Оплата картой/СБП пока не настроена", show_alert=True)
        return
    prepared = await _prepare_checkout(callback, session, product_id, quantity, activation=activation, method="platega")
    if not prepared:
        return
    user, product, use_supplier = prepared
    order = _new_order(user, product, quantity, use_supplier, OrderStatus.PENDING.value, activation)
    session.add(order)
    await session.flush()
    payment = Payment(
        user_id=user.id, order_id=order.id, amount=order.price,
        provider="platega", status="CREATING", payload=f"order-{order.id}",
    )
    session.add(payment)
    await session.commit()

    try:
        invoice = await PlategaClient().create_invoice(
            amount=order.price, currency=settings.currency,
            payload=payment.payload, description=f"BDAKA SHOP — заказ #{order.id}",
            telegram_id=callback.from_user.id,
        )
        payment.external_id = invoice["external_id"]
        payment.payment_url = invoice["url"]
        payment.status = "PENDING"
        await session.commit()
        payment_watch.watch("platega", payment.external_id)
    except Exception:
        log.exception("Could not create Platega invoice for order_id=%s", order.id)
        order.status = OrderStatus.FAILED.value
        payment.status = "FAILED"
        await session.commit()
        await callback.message.answer("Не удалось создать платёж. Деньги не списаны. Попробуйте позже.")
        await callback.answer("Ошибка создания платежа", show_alert=True)
        return

    if activation:
        await callback.message.answer(
            f"🧾 <b>Заказ #{order.id}</b> · {escape(product.name)}\n"
            f"{quantity_line(order)}Получатель: <code>@{order.recipient_username}</code>\nК оплате: {order.price:.2f} ₽\n"
            "После подтверждения оплаты заказ попадёт к администратору для ручной выдачи.",
            reply_markup=invoice_keyboard(invoice["url"], order.id))
        return await callback.answer("Счёт создан")
    await callback.message.answer(
        f"🧾 <b>Заказ #{order.id} создан</b>\n"
        f"Товар: {escape(product.name)}\n"
        f"Количество: {quantity}\n"
        f"К оплате: <b>{order.price:.2f} ₽</b>\n\n"
        "1️⃣ Нажмите «Перейти к оплате» и оплатите заказ.\n"
        "2️⃣ Вернитесь в бот — товар придёт <b>автоматически</b> в течение пары минут.\n\n"
        "Если уже оплатили, а товара нет — нажмите «Проверить оплату».",
        reply_markup=invoice_keyboard(invoice["url"], order.id),
    )
    await callback.answer("Счёт создан")


@router.callback_query(F.data.startswith("payment:check:"))
async def check_payment(callback: CallbackQuery, session):
    from services.payment_service import apply_platega_state, fulfill_paid_order, PLATEGA_FINAL_FAIL

    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный заказ", show_alert=True)
        return
    payment = await session.scalar(
        select(Payment).join(Order, Payment.order_id == Order.id)
        .where(Order.id == order_id,
               Order.user_id == select(User.id).where(User.telegram_id == callback.from_user.id).scalar_subquery())
    )
    if not payment or payment.provider not in {"platega", "cryptobot"}:
        await callback.answer("Платёж не найден", show_alert=True)
        return
    order = await session.get(Order, order_id)
    if order and order.status == OrderStatus.COMPLETED.value:
        await callback.answer("✅ Заказ уже выполнен. Данные — в разделе «Мои покупки» (/purchases).", show_alert=True)
        return

    if order and order.status == "PROCESSING" and not order.recipient_username:
        from bot.handlers.purchases import _manual_help
        if await _manual_help(callback, session, order):
            return
    if payment.provider == "cryptobot":
        if payment.status == "CONFIRMED":
            await callback.answer("Оплата подтверждена. Если товар ещё не пришёл, заказ обрабатывается.", show_alert=True)
            return
        if not payment.external_id:
            await callback.answer("Счёт ещё создаётся", show_alert=True)
            return
        try:
            from payments.providers.cryptobot import CryptoBotClient
            from services.payment_service import process_cryptobot_invoice
            invoice = await CryptoBotClient().get_invoice(payment.external_id)
            if not invoice:
                await callback.answer("Счёт не найден", show_alert=True)
                return
            state = str(invoice.get("status") or "").lower()
            if state == "paid":
                await process_cryptobot_invoice(invoice, callback.bot)
                await callback.answer("Оплата подтверждена. Статус заказа — в «Моих покупках».", show_alert=True)
            elif state == "expired":
                await process_cryptobot_invoice(invoice, callback.bot)
                await callback.answer("Счёт истёк. Оформите заказ заново.", show_alert=True)
            else:
                await callback.answer("Оплата пока не поступила. Попробуйте через минуту.", show_alert=True)
        except Exception:
            log.exception("Crypto payment status check failed: order_id=%s", order_id)
            await callback.answer("Не удалось проверить статус. Попробуйте позже.", show_alert=True)
        return

    # --- Platega ---
    if payment.status == "CONFIRMED":
        # A previous callback confirmed the payment while fulfilment was interrupted: resume it.
        if order and order.status == OrderStatus.PENDING.value:
            order.status = OrderStatus.PAID.value
            await session.commit()
        if order and order.status == OrderStatus.PAID.value:
            await fulfill_paid_order(order_id, callback.bot)
        await callback.answer("Оплата подтверждена. Проверяю выдачу заказа.", show_alert=True)
        return
    if not payment.external_id:
        await callback.answer("Платёж ещё создаётся", show_alert=True)
        return
    try:
        state = await PlategaClient().get_transaction(payment.external_id)
        status = await apply_platega_state(state, payment.external_id, callback.bot)
    except Exception as exc:
        log.exception("Payment status check failed: order_id=%s", order_id)
        from services.payment_service import notify_admins
        await notify_admins(callback.bot, f"⚠️ Проверка оплаты заказа #{order_id} не удалась:\n"
                                          f"{type(exc).__name__}: {escape(str(exc)[:500])}")
        await callback.answer("Не удалось проверить статус. Попробуйте через минуту. "
                              "Если вы уже оплатили, не платите повторно. Администратор уведомлён.",
                              show_alert=True)
        return
    if status == "CONFIRMED":
        await callback.answer("✅ Оплата подтверждена. Статус заказа — в «Моих покупках».", show_alert=True)
    elif status in PLATEGA_FINAL_FAIL:
        await callback.answer("Платёж отменён. Оформите заказ заново.", show_alert=True)
    else:
        await callback.answer(
            "⏳ Платёж пока не поступил. Если вы уже оплатили — дождитесь подтверждения.",
            show_alert=True,
        )


# ---------------------------------------------------------------------------
# Crypto Pay
# ---------------------------------------------------------------------------

async def create_crypto_order(callback: CallbackQuery, session, product_id: int, quantity: int = 1, *, activation=None):
    from payments.providers.cryptobot import CryptoBotClient, CryptoBotError

    if not settings.crypto_pay_enabled:
        await callback.answer("Оплата криптовалютой пока не настроена", show_alert=True)
        return
    prepared = await _prepare_checkout(callback, session, product_id, quantity, activation=activation, method="crypto")
    if not prepared:
        return
    user, product, use_supplier = prepared
    order = _new_order(user, product, quantity, use_supplier, OrderStatus.PENDING.value, activation)
    session.add(order)
    await session.flush()
    payment = Payment(
        user_id=user.id, order_id=order.id, amount=order.price,
        provider="cryptobot", status="CREATING", payload=f"crypto-order-{order.id}",
    )
    session.add(payment)
    await session.commit()

    try:
        invoice = await CryptoBotClient().create_invoice(
            order.price, fiat=settings.currency, accepted_assets=settings.crypto_accepted_assets,
            description=f"BDAKA SHOP — заказ #{order.id}", payload=payment.payload,
            expires_in=settings.crypto_pay_expires_in,
        )
        pay_url = invoice.get("bot_invoice_url") or invoice.get("pay_url")
        if not invoice.get("invoice_id") or not pay_url:
            raise CryptoBotError(f"Unexpected invoice schema: keys={sorted(invoice)}")
        payment.external_id = str(invoice["invoice_id"])
        payment.payment_url = str(pay_url)
        payment.status = "PENDING"
        await session.commit()
        payment_watch.watch("cryptobot", payment.external_id)
    except Exception:
        log.exception("Could not create Crypto Pay invoice for order_id=%s", order.id)
        order.status = OrderStatus.FAILED.value
        payment.status = "FAILED"
        await session.commit()
        await callback.message.answer("Не удалось создать счёт. Деньги не списаны. Попробуйте позже.")
        await callback.answer("Ошибка создания счёта", show_alert=True)
        return

    minutes = max(1, settings.crypto_pay_expires_in // 60)
    if activation:
        await callback.message.answer(
            f"🧾 <b>Заказ #{order.id}</b> · {escape(product.name)}\n"
            f"{quantity_line(order)}Получатель: <code>@{order.recipient_username}</code>\n"
            f"К оплате: {order.price:.2f} ₽ по курсу Crypto Bot. Счёт действует {minutes} мин.\n"
            "После подтверждения оплаты заказ попадёт к администратору для ручной выдачи.",
            reply_markup=invoice_keyboard(str(pay_url), order.id))
        return await callback.answer("Счёт создан")
    await callback.message.answer(
        f"🧾 <b>Заказ #{order.id} создан</b>\n"
        f"Товар: {escape(product.name)}\n"
        f"К оплате: <b>{order.price:.2f} ₽</b> (в криптовалюте по курсу Crypto Bot)\n"
        f"Счёт действует {minutes} мин. Товар придёт автоматически после оплаты.",
        reply_markup=invoice_keyboard(str(pay_url), order.id),
    )
    await callback.answer("Счёт создан")


# ---------------------------------------------------------------------------
# Internal balance
# ---------------------------------------------------------------------------

async def create_balance_order(callback: CallbackQuery, session, product_id: int, quantity: int = 1, *, activation=None, checkout_token=None):
    prepared = await _prepare_checkout(callback, session, product_id, quantity, activation=activation, method="balance")
    if not prepared:
        return
    user, product, use_supplier = prepared
    total_price = activation_total(product, quantity) if activation else float(product.price) * quantity

    # Lock the buyer row only now. The stock check above may have committed, which
    # releases earlier locks; re-reading here closes the double-spend window.
    user = await session.scalar(
        select(User).where(User.id == user.id).with_for_update()
        .execution_options(populate_existing=True)
    )
    checkout_key = f"wallet-{user.id}-{checkout_token}" if checkout_token else None
    if checkout_key and await session.scalar(select(Order.id).where(Order.idempotency_key == checkout_key)):
        return await callback.answer("Этот заказ уже оплачен. Откройте «Мои покупки».", show_alert=True)
    if round(float(user.balance), 2) < round(total_price, 2):
        await session.rollback()
        await callback.answer("Недостаточно средств на балансе. Пополните баланс в профиле.", show_alert=True)
        return

    order = _new_order(user, product, quantity, use_supplier, OrderStatus.PAID.value, activation)
    if checkout_key:
        order.idempotency_key = checkout_key
    user.balance = round(float(user.balance) - total_price, 2)
    session.add(order)
    await session.flush()
    if activation:
        session.add(Payment(user_id=user.id, order_id=order.id, amount=total_price, provider="balance",
                            status="CONFIRMED", confirmed_at=utcnow(), payload=f"balance-order-{order.id}"))
    session.add(Transaction(
        user_id=user.id, amount=-total_price, type="PURCHASE",
        description=f"Покупка #{order.id}: {product.name}",
    ))
    await session.commit()
    from services.payment_service import fulfill_paid_order
    try:
        await callback.answer("Оплачено с баланса")
    except Exception:
        log.info("Checkout callback expired for order %s", order.id)
    await fulfill_paid_order(order.id, callback.bot)
