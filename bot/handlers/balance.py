import logging
import math
import re

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import (
    Message, CallbackQuery, PreCheckoutQuery, LabeledPrice
)
from aiogram.dispatcher.event.bases import SkipHandler
from sqlalchemy import select

from database.models.user import User
from database.models.payment import Payment
from services.balance_service import add_balance
from bot.keyboards.payments import (
    topup_amount_keyboard, topup_method_keyboard,
    topup_crypto_amount_keyboard, topup_invoice_keyboard,
    sbp_amount_keyboard, sbp_confirm_keyboard, platega_topup_amount_keyboard,
)
from config.settings import settings
from bot.keyboards.profile import profile_keyboard
from bot.utils.section_media import send_section

router = Router()
log = logging.getLogger(__name__)

_PENDING_TOPUP: set[int] = set()
_PENDING_SBP: set[int] = set()
_PENDING_PLATEGA_TOPUP: set[int] = set()
MIN_TOPUP_AMOUNT = 10
MAX_TOPUP_AMOUNT = 10000
RUB_PER_STAR = 0.95


def _stars_for_rubles(amount_rub: int) -> int:
    """Round up because Telegram Stars are charged as whole units."""
    return math.ceil(amount_rub / RUB_PER_STAR)


async def _create_stars_invoice(message: Message, session, telegram_id: int, amount_rub: int):
    user = await session.scalar(
        select(User).where(User.telegram_id == telegram_id).with_for_update()
    )
    if not user:
        await message.answer("Сначала нажмите /start.")
        return

    stars = _stars_for_rubles(amount_rub)
    payment = Payment(
        user_id=user.id,
        order_id=None,
        amount=float(amount_rub),
        provider="telegram_stars",
        status="PENDING",
        payload="",
    )
    session.add(payment)
    await session.flush()
    payment.payload = f"stars-topup-{payment.id}"
    await session.commit()

    try:
        await message.answer_invoice(
            title="Пополнение баланса BDAKA SHOP",
            description=f"Зачисление {amount_rub} ₽ на внутренний баланс магазина.",
            payload=payment.payload,
            currency="XTR",
            prices=[LabeledPrice(label=f"Пополнение на {amount_rub} ₽", amount=stars)],
        )
    except Exception:
        log.exception("Could not send Telegram Stars invoice payment_id=%s", payment.id)
        payment.status = "FAILED"
        await session.commit()
        await message.answer("Не удалось создать счёт в Telegram Stars. Попробуйте позже.")
        return

    await message.answer(
        f"⭐ Счёт создан: <b>{stars} Stars</b>\n"
        f"На баланс будет зачислено: <b>{amount_rub} ₽</b>\n"
        f"Курс расчёта: 1 Star = {RUB_PER_STAR:.2f} ₽."
    )


async def _create_platega_topup(message: Message, session, telegram_id: int, amount: int):
    if not settings.platega_enabled:
        await message.answer("Оплата Platega пока не настроена. Обратитесь в поддержку.")
        return
    user = await session.scalar(
        select(User).where(User.telegram_id == telegram_id).with_for_update()
    )
    if not user:
        await message.answer("Сначала нажмите /start.")
        return

    payment = Payment(
        user_id=user.id, order_id=None, amount=float(amount), provider="platega",
        status="CREATING", payload="",
    )
    session.add(payment)
    await session.flush()
    payment.payload = f"topup-{payment.id}"
    await session.commit()

    try:
        from payments.providers.platega import PlategaClient
        invoice = await PlategaClient().create_invoice(
            amount=amount, currency=settings.currency, payload=payment.payload,
            description=f"BDAKA SHOP — пополнение баланса #{payment.id}",
            telegram_id=telegram_id,
        )
        payment.external_id = invoice["external_id"]
        payment.payment_url = invoice["url"]
        payment.status = "PENDING"
        await session.commit()
    except Exception:
        log.exception("Could not create Platega top-up invoice payment_id=%s", payment.id)
        payment.status = "FAILED"
        await session.commit()
        await message.answer("Не удалось создать счёт. Деньги не списаны. Попробуйте позже.")
        return

    await message.answer(
        f"🧾 <b>Счёт на пополнение создан</b>\n"
        f"К оплате: <b>{amount} ₽</b>\n"
        "Баланс пополнится автоматически после подтверждения оплаты Platega.",
        reply_markup=topup_invoice_keyboard(invoice["url"], payment.id),
    )


async def _show_topup_methods(target):
    await send_section(
        target,
        "wallet.png",
        "💳 <b>ПОПОЛНЕНИЕ БАЛАНСА</b>\n\n"
        "Выберите способ пополнения внутреннего баланса. Для покупок цифровых товаров "
        "внутри Telegram используйте Telegram Stars в соответствии с правилами платформы.",
        reply_markup=topup_method_keyboard(),
    )


@router.message(Command("balance"))
async def balance_help(message: Message):
    _PENDING_TOPUP.discard(message.from_user.id)
    _PENDING_SBP.discard(message.from_user.id)
    await _show_topup_methods(message)


@router.callback_query(F.data == "balance:topup")
async def show_topup_methods(callback: CallbackQuery):
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_SBP.discard(callback.from_user.id)
    await _show_topup_methods(callback.message)
    await callback.answer()


@router.callback_query(F.data == "balance:method:stars")
async def choose_stars_method(callback: CallbackQuery):
    _PENDING_SBP.discard(callback.from_user.id)
    _PENDING_TOPUP.add(callback.from_user.id)
    await send_section(
        callback.message,
        "wallet.png",
        "⭐ <b>TELEGRAM STARS</b>\n\n"
        f"Курс: 1 Star = {RUB_PER_STAR:.2f} ₽.\n"
        "Выберите сумму кнопкой ниже или просто напишите нужную сумму в чат (например, <code>750</code>).\n\n"
        f"Минимальная сумма — <b>{MIN_TOPUP_AMOUNT} ₽</b>.",
        reply_markup=topup_amount_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "balance:method:sbp")
async def choose_sbp_method(callback: CallbackQuery):
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_SBP.add(callback.from_user.id)
    await send_section(
        callback.message,
        "wallet.png",
        "🏦 <b>ПОПОЛНЕНИЕ ЧЕРЕЗ СБП</b>\n\n"
        "Выберите сумму кнопкой ниже или напишите её прямо в чат, например <code>750</code>.\n"
        f"Минимум — <b>{MIN_TOPUP_AMOUNT} ₽</b>, максимум за одну операцию — <b>{MAX_TOPUP_AMOUNT:,} ₽</b>.\n\n".replace(",", " ")
        + "После ввода проверим сумму и покажем подтверждение с кнопкой оплаты.",
        reply_markup=sbp_amount_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("balance:sbp:amount:"))
async def choose_sbp_amount(callback: CallbackQuery):
    _PENDING_SBP.discard(callback.from_user.id)
    try:
        amount = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    if not MIN_TOPUP_AMOUNT <= amount <= MAX_TOPUP_AMOUNT:
        await callback.answer("Максимум за одну операцию — 10 000 ₽", show_alert=True)
        return
    await send_section(
        callback.message,
        "wallet.png",
        "🧾 <b>ПОДТВЕРЖДЕНИЕ ПОПОЛНЕНИЯ</b>\n\n"
        f"Способ оплаты: <b>СБП</b>\nСумма: <b>{amount:,} ₽</b>\n\n".replace(",", " ")
        + "Нажмите кнопку ниже, чтобы перейти к оплате.",
        reply_markup=sbp_confirm_keyboard(amount),
    )
    await callback.answer()


@router.callback_query(F.data == "balance:sbp:enter_amount")
async def request_sbp_amount(callback: CallbackQuery):
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_SBP.add(callback.from_user.id)
    await callback.message.answer(
        f"✍️ <b>Введите сумму пополнения через СБП</b>\n\n"
        f"Отправьте сумму одним сообщением — от {MIN_TOPUP_AMOUNT} до {MAX_TOPUP_AMOUNT} ₽.\n"
        "Например: <code>750</code>. Можно написать и <code>750 ₽</code>.",
        reply_markup=_cancel_sbp_input_keyboard(),
    )
    await callback.answer()


def _cancel_sbp_input_keyboard():
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data="balance:sbp:cancel_amount")
    return kb.as_markup()


@router.callback_query(F.data == "balance:sbp:cancel_amount")
async def cancel_sbp_amount(callback: CallbackQuery):
    _PENDING_SBP.discard(callback.from_user.id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Ввод суммы отменён.", reply_markup=sbp_amount_keyboard())
    await callback.answer("Отменено")


@router.callback_query(F.data.startswith("balance:sbp:pay:"))
async def sbp_payment_placeholder(callback: CallbackQuery):
    try:
        amount = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    if not MIN_TOPUP_AMOUNT <= amount <= MAX_TOPUP_AMOUNT:
        await callback.answer("Недопустимая сумма", show_alert=True)
        return
    await callback.message.answer(
        "⚠️ <b>Оплата через СБП временно недоступна.</b>\n\n"
        f"Вы выбрали пополнение на <b>{amount:,} ₽</b>. Денежные средства не списаны.\n"
        "Мы сообщим, когда оплата станет доступна.".replace(",", " ")
    )
    await callback.answer()


@router.callback_query(F.data == "balance:method:platega")
async def choose_platega_topup(callback: CallbackQuery):
    if not settings.platega_enabled:
        await callback.answer("Platega пока не настроена", show_alert=True)
        return
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_SBP.discard(callback.from_user.id)
    _PENDING_PLATEGA_TOPUP.discard(callback.from_user.id)
    await send_section(
        callback.message, "wallet.png",
        "🏦 <b>ПОПОЛНЕНИЕ ЧЕРЕЗ PLATEGA</b>\n\n"
        f"Введите сумму от {MIN_TOPUP_AMOUNT} до {MAX_TOPUP_AMOUNT} ₽ или выберите готовую.",
        reply_markup=platega_topup_amount_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("balance:platega:amount:"))
async def choose_platega_topup_amount(callback: CallbackQuery, session):
    try:
        amount = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    if not MIN_TOPUP_AMOUNT <= amount <= MAX_TOPUP_AMOUNT:
        await callback.answer("Сумма должна быть от 10 до 10 000 ₽", show_alert=True)
        return
    await _create_platega_topup(callback.message, session, callback.from_user.id, amount)
    await callback.answer()


@router.callback_query(F.data == "balance:platega:enter_amount")
async def request_platega_topup_amount(callback: CallbackQuery):
    _PENDING_PLATEGA_TOPUP.add(callback.from_user.id)
    await callback.message.answer(
        f"✍️ Введите сумму пополнения через Platega от {MIN_TOPUP_AMOUNT} до {MAX_TOPUP_AMOUNT} ₽."
    )
    await callback.answer()


@router.message(F.text)
async def receive_platega_topup_amount(message: Message, session):
    telegram_id = message.from_user.id if message.from_user else None
    if telegram_id is None or telegram_id not in _PENDING_PLATEGA_TOPUP:
        raise SkipHandler
    raw = (message.text or "").strip().lower().replace("₽", "").replace("руб.", "").replace("руб", "")
    raw = re.sub(r"[\s,]", "", raw)
    if not raw.isdigit():
        await message.answer("Введите целую сумму в рублях, например 750.")
        return
    amount = int(raw)
    if not MIN_TOPUP_AMOUNT <= amount <= MAX_TOPUP_AMOUNT:
        await message.answer(f"Сумма должна быть от {MIN_TOPUP_AMOUNT} до {MAX_TOPUP_AMOUNT} ₽.")
        return
    _PENDING_PLATEGA_TOPUP.discard(telegram_id)
    await _create_platega_topup(message, session, telegram_id, amount)


@router.callback_query(F.data == "balance:method:crypto_pro")
async def unavailable_crypto_pro_topup(callback: CallbackQuery):
    await callback.answer("Этот способ пока недоступен.", show_alert=True)


@router.callback_query(F.data.startswith("balance:amount:"))
async def choose_fixed_amount(callback: CallbackQuery, session):
    _PENDING_TOPUP.discard(callback.from_user.id)
    try:
        amount = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    if amount < MIN_TOPUP_AMOUNT:
        await callback.answer(f"Минимальная сумма — {MIN_TOPUP_AMOUNT} ₽", show_alert=True)
        return
    await _create_stars_invoice(callback.message, session, callback.from_user.id, amount)
    await callback.answer()


@router.callback_query(F.data == "balance:enter_amount")
async def request_topup_amount(callback: CallbackQuery):
    _PENDING_TOPUP.add(callback.from_user.id)
    await callback.message.answer(
        f"✍️ <b>Введите сумму пополнения</b>\n\n"
        f"Введите целое число от {MIN_TOPUP_AMOUNT} ₽.\n"
        "Например: <code>100</code>.",
        reply_markup=_cancel_input_keyboard(),
    )
    await callback.answer()


def _cancel_input_keyboard():
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data="balance:cancel_amount")
    return kb.as_markup()


@router.callback_query(F.data == "balance:cancel_amount")
async def cancel_topup_amount(callback: CallbackQuery):
    _PENDING_TOPUP.discard(callback.from_user.id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "Ввод суммы отменён.",
        reply_markup=topup_amount_keyboard(),
    )
    await callback.answer("Отменено")


@router.message(F.text)
async def receive_sbp_amount(message: Message):
    telegram_id = message.from_user.id if message.from_user else None
    if telegram_id is None or telegram_id not in _PENDING_SBP:
        raise SkipHandler

    raw = (message.text or "").strip().lower()
    raw = raw.replace("₽", "").replace("руб.", "").replace("руб", "")
    raw = re.sub(r"[\\s,]", "", raw)
    if not raw.isdigit():
        await message.answer("Введите сумму целым числом в рублях, например <code>750</code>.")
        return

    amount = int(raw)
    if not MIN_TOPUP_AMOUNT <= amount <= MAX_TOPUP_AMOUNT:
        await message.answer(
            f"❗ Сумма должна быть от <b>{MIN_TOPUP_AMOUNT} ₽</b> до "
            f"<b>{MAX_TOPUP_AMOUNT:,} ₽</b>. Введите другую сумму.".replace(",", " ")
        )
        return

    _PENDING_SBP.discard(telegram_id)
    await message.answer(
        "🧾 <b>Проверьте сумму пополнения</b>\n\n"
        "Способ оплаты: <b>СБП</b>\n"
        f"Сумма: <b>{amount:,} ₽</b>\n\n".replace(",", " ")
        + "Если всё верно, нажмите «Оплатить через СБП».",
        reply_markup=sbp_confirm_keyboard(amount),
    )


@router.message(F.text)
async def receive_topup_amount(message: Message, session):
    telegram_id = message.from_user.id if message.from_user else None
    if telegram_id is None or telegram_id not in _PENDING_TOPUP:
        raise SkipHandler

    raw = (message.text or "").strip().lower().replace("₽", "").replace("руб.", "").replace("руб", "")
    raw = re.sub(r"[\\s,]", "", raw)
    if not raw.isdigit():
        await message.answer("Введите целое число в рублях, например 100.")
        return

    amount = int(raw)
    if amount < MIN_TOPUP_AMOUNT:
        await message.answer(f"Минимальная сумма — {MIN_TOPUP_AMOUNT} ₽. Введите другую сумму.")
        return

    _PENDING_TOPUP.discard(telegram_id)
    await _create_stars_invoice(message, session, telegram_id, amount)


@router.pre_checkout_query()
async def confirm_stars_pre_checkout(query: PreCheckoutQuery, session):
    payment = await session.scalar(
        select(Payment).where(Payment.payload == query.invoice_payload).with_for_update()
    )
    if (
        not payment
        or payment.provider != "telegram_stars"
        or payment.order_id is not None
        or payment.status != "PENDING"
        or query.currency != "XTR"
        or query.total_amount != _stars_for_rubles(int(payment.amount))
    ):
        await query.answer(ok=False, error_message="Счёт недействителен. Создайте новый.")
        return
    user = await session.get(User, payment.user_id)
    if not user or user.telegram_id != query.from_user.id:
        await query.answer(ok=False, error_message="Этот счёт создан для другого пользователя.")
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def receive_successful_stars_payment(message: Message, session):
    successful = message.successful_payment
    payment = await session.scalar(
        select(Payment)
        .where(Payment.payload == successful.invoice_payload)
        .with_for_update()
    )
    if (
        not payment
        or payment.provider != "telegram_stars"
        or payment.order_id is not None
        or successful.currency != "XTR"
        or successful.total_amount != _stars_for_rubles(int(payment.amount))
    ):
        log.error("Unmatched or invalid Telegram Stars payment from user=%s", message.from_user.id)
        await message.answer("Платёж получен, но не удалось автоматически сопоставить счёт. Обратитесь в поддержку.")
        return

    if payment.status == "CONFIRMED":
        await message.answer("Этот платёж уже был зачислен ранее.")
        return

    user = await session.scalar(
        select(User).where(User.id == payment.user_id).with_for_update()
    )
    if not user or user.telegram_id != message.from_user.id:
        log.error("Telegram Stars payer mismatch for payment_id=%s", payment.id)
        await message.answer("Не удалось подтвердить владельца счёта. Обратитесь в поддержку.")
        return

    charge_id = successful.telegram_payment_charge_id
    payment.status = "CONFIRMED"
    payment.external_id = charge_id
    payment.confirmed_at = __import__("datetime").datetime.utcnow()
    await add_balance(
        session,
        user,
        float(payment.amount),
        f"Пополнение через Telegram Stars #{payment.id}",
        transaction_type="TOPUP",
    )
    await session.commit()
    await message.answer(
        f"✅ <b>Баланс успешно пополнен!</b>\n"
        f"Зачислено: <b>{payment.amount:.2f} ₽</b>\n"
        f"Текущий баланс: <b>{user.balance:.2f} ₽</b>"
    )


@router.callback_query(F.data == "balance:profile")
async def back_to_profile(callback: CallbackQuery, session):
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_SBP.discard(callback.from_user.id)
    user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id))
    if user:
        await send_section(
            callback.message,
            "profile.png",
            f"👤 <b>Профиль</b>\n\nID: <code>{user.telegram_id}</code>\n"
            f"Баланс: <b>{user.balance:.2f} ₽</b>\nПокупок: {user.purchase_count}",
            reply_markup=profile_keyboard(callback.from_user.id in settings.admins),
        )
    await callback.answer()


# ---------------------------------------------------------------------------
# Crypto Bot top-up (amount in USD, paid in USDT; credited to the ₽ balance at the current rate)
# ---------------------------------------------------------------------------
CRYPTO_MIN_USD = 1
_PENDING_CRYPTO: dict[int, float] = {}  # telegram_id -> expiry (monotonic); self-expiring so it never gets stuck


def _crypto_pending(telegram_id: int) -> bool:
    import time
    expiry = _PENDING_CRYPTO.get(telegram_id)
    if expiry is None:
        return False
    if expiry < time.monotonic():
        _PENDING_CRYPTO.pop(telegram_id, None)
        return False
    return True


async def _create_crypto_topup(message: Message, session, telegram_id: int, usd: int):
    from payments.providers.cryptobot import CryptoBotClient
    from services.exchange_rate import get_usd_rub_rate, usd_to_rub

    user = await session.scalar(
        select(User).where(User.telegram_id == telegram_id).with_for_update()
    )
    if not user:
        await message.answer("Сначала нажмите /start.")
        return
    try:
        # Use the admin-managed USD/RUB rate stored in PostgreSQL.
        # Internal balance is always denominated in RUB.
        rate = await get_usd_rub_rate(session)
        rub = float(usd_to_rub(usd, rate))
        if rub <= 0:
            raise ValueError("bad rate")
        await message.answer(
            f"💱 <b>Расчёт пополнения</b>\n"
            f"Сумма к оплате: <b>{usd} $</b> (USD/USDT)\n"
            f"Актуальный курс: <b>1 USD = {rate:.2f} ₽</b>\n"
            f"На баланс поступит: <b>{rub:.2f} ₽</b>."
        )
    except Exception:
        log.exception("Could not get USD/RUB rate for crypto top-up")
        await session.rollback()
        await message.answer("Не удалось получить курс. Попробуйте позже.")
        return

    payment = Payment(
        user_id=user.id, order_id=None, amount=rub,
        provider="cryptobot", status="CREATING", payload="",
    )
    session.add(payment)
    await session.flush()
    payment.payload = f"crypto-topup-{payment.id}-usd{usd}"
    await session.commit()

    try:
        invoice = await CryptoBotClient().create_invoice(
            usd, fiat="USD", accepted_assets=settings.crypto_accepted_assets,
            description=f"Пополнение баланса BDAKA SHOP на {usd} $",
            payload=payment.payload, expires_in=settings.crypto_pay_expires_in,
        )
        pay_url = invoice.get("bot_invoice_url") or invoice.get("pay_url")
        if not invoice.get("invoice_id") or not pay_url:
            raise ValueError("Unexpected invoice schema")
        payment.external_id = str(invoice["invoice_id"])
        payment.payment_url = str(pay_url)
        payment.status = "PENDING"
        await session.commit()
    except Exception:
        log.exception("Could not create Crypto Pay top-up invoice payment_id=%s", payment.id)
        payment.status = "FAILED"
        await session.commit()
        await message.answer("Не удалось создать счёт. Деньги не списаны. Попробуйте позже.")
        return

    await message.answer(
        f"🪙 <b>Счёт на пополнение создан</b>\n"
        f"К оплате: <b>{usd} $</b> (1 USDT = 1 $)\n"
        f"Будет зачислено: <b>{rub:.2f} ₽</b> (курс {rate:.2f} ₽ за 1 $)\n"
        "Баланс пополнится автоматически после оплаты.",
        reply_markup=topup_invoice_keyboard(str(pay_url), payment.id),
    )


@router.callback_query(F.data == "balance:method:crypto")
async def choose_crypto_method(callback: CallbackQuery, session):
    if not settings.crypto_pay_enabled:
        await callback.answer("Crypto Bot пока недоступен", show_alert=True)
        return
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_CRYPTO.pop(callback.from_user.id, None)
    from services.exchange_rate import get_usd_rub_rate
    rate = await get_usd_rub_rate(session)
    await send_section(
        callback.message,
        "wallet.png",
        "🪙 <b>CRYPTO BOT (USDT)</b>\n\n"
        "Оплата принимается в USD/USDT. Баланс магазина всегда ведётся в рублях.\n"
        f"Текущий курс магазина: <b>1 USD = {rate:.2f} ₽</b>.\n"
        f"Например, 5 USD = <b>{5 * rate:.2f} ₽</b> на баланс.\n\n"
        f"Минимальная сумма — <b>{CRYPTO_MIN_USD} $</b>.\n"
        + "Выберите сумму кнопкой ниже или напишите сумму в чат самостоятельно (например, <code>5</code>).",
        reply_markup=topup_crypto_amount_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("balance:cryptousd:"))
async def choose_crypto_amount(callback: CallbackQuery, session):
    try:
        usd = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    if usd < CRYPTO_MIN_USD or not settings.crypto_pay_enabled:
        await callback.answer("Недопустимая сумма", show_alert=True)
        return
    await _create_crypto_topup(callback.message, session, callback.from_user.id, usd)
    await callback.answer()


@router.callback_query(F.data == "balance:cryptoenter")
async def request_crypto_amount(callback: CallbackQuery):
    import time
    _PENDING_TOPUP.discard(callback.from_user.id)
    _PENDING_CRYPTO[callback.from_user.id] = time.monotonic() + 120
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data="balance:cryptocancel")
    await callback.message.answer(
        f"✍️ <b>Введите сумму в долларах</b>\n\n"
        f"Введите целое число не меньше {CRYPTO_MIN_USD} $ (например, <code>5</code>). Лимита сверху сейчас нет.",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data == "balance:cryptocancel")
async def cancel_crypto_amount(callback: CallbackQuery):
    _PENDING_CRYPTO.pop(callback.from_user.id, None)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Ввод суммы отменён.", reply_markup=topup_crypto_amount_keyboard())
    await callback.answer("Отменено")


@router.message(F.text)
async def receive_crypto_amount(message: Message, session):
    telegram_id = message.from_user.id if message.from_user else None
    if telegram_id is None or not _crypto_pending(telegram_id):
        raise SkipHandler
    raw = (message.text or "").strip().replace(" ", "").replace("$", "")
    if not raw.isdigit():
        await message.answer("Введите целое число в долларах, например 5.")
        return
    usd = int(raw)
    if usd < CRYPTO_MIN_USD:
        await message.answer(f"Минимальная сумма — {CRYPTO_MIN_USD} $. Введите другую сумму.")
        return
    _PENDING_CRYPTO.pop(telegram_id, None)
    await _create_crypto_topup(message, session, telegram_id, usd)


@router.callback_query(F.data.startswith("payment:check_topup:"))
async def check_crypto_topup(callback: CallbackQuery, session):
    try:
        payment_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный платёж", show_alert=True)
        return
    payment = await session.scalar(
        select(Payment).join(User, Payment.user_id == User.id).where(
            Payment.id == payment_id,
            User.telegram_id == callback.from_user.id,
            Payment.provider.in_({"cryptobot", "platega"}),
            Payment.order_id.is_(None),
        )
    )
    if not payment:
        await callback.answer("Платёж не найден", show_alert=True)
        return
    if payment.status == "CONFIRMED":
        await callback.answer("Баланс уже пополнен.", show_alert=True)
        return
    if not payment.external_id:
        await callback.answer("Счёт ещё создаётся", show_alert=True)
        return
    if payment.provider == "platega":
        # Snapshot ORM values before any rollback. SQLAlchemy expires ORM
        # attributes on rollback; accessing them afterwards can raise
        # MissingGreenlet with AsyncSession.
        platega_external_id = str(payment.external_id)
        platega_payload = payment.payload
        platega_payment_id = payment.id

        try:
            from payments.providers.platega import PlategaClient
            from services.payment_service import process_platega_callback

            state = await PlategaClient().get_transaction(platega_external_id)
            status = str(state.get("status") or state.get("state") or "").upper()

            if status == "CONFIRMED":
                details = (
                    state.get("paymentDetails")
                    or state.get("payment_details")
                    or {}
                )
                transaction_id = str(
                    state.get("transactionId")
                    or state.get("transaction_id")
                    or state.get("id")
                    or platega_external_id
                )
                callback_data = {
                    "id": transaction_id,
                    "status": status,
                    "payload": state.get("payload") or platega_payload,
                }

                amount = details.get("amount", state.get("amount"))
                currency = details.get("currency", state.get("currency"))
                if amount not in (None, ""):
                    callback_data["amount"] = amount
                if currency not in (None, ""):
                    callback_data["currency"] = currency

                # End the handler's transaction before the callback processor
                # opens its own independent SessionLocal transaction.
                await session.rollback()
                await process_platega_callback(callback_data, callback.bot)
                await callback.answer(
                    "Оплата подтверждена, баланс пополнен.",
                    show_alert=True,
                )
            else:
                await callback.answer(
                    f"Статус платежа: {status or 'неизвестен'}",
                    show_alert=True,
                )
        except Exception:
            log.exception(
                "Platega top-up status check failed: payment_id=%s",
                platega_payment_id,
            )
            await callback.answer(
                "Не удалось проверить статус. Попробуйте позже.",
                show_alert=True,
            )
        return
    try:
        from payments.providers.cryptobot import CryptoBotClient
        from services.payment_service import process_cryptobot_invoice
        invoice = await CryptoBotClient().get_invoice(payment.external_id)
        state = str((invoice or {}).get("status") or "").lower()
        if state in {"paid", "expired"}:
            await session.rollback()
            await process_cryptobot_invoice(invoice, callback.bot)
            await callback.answer(
                "Оплата подтверждена, баланс пополнен." if state == "paid" else "Счёт истёк. Создайте новый.",
                show_alert=True,
            )
        else:
            await callback.answer("Оплата пока не поступила. Попробуйте через минуту.", show_alert=True)
    except Exception:
        log.exception("Crypto top-up status check failed: payment_id=%s", payment_id)
        await callback.answer("Не удалось проверить статус. Попробуйте позже.", show_alert=True)
