"""Wallet validation and atomic campaign settlement. Caller commits once."""
from services import promotions as promo
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select, update

from database.models import Payment, Transaction, User
from utils.timeutil import utcnow

RATE = Decimal("0.10")
CENT = Decimal("0.01")
KIND = promo.KIND
ADMIN_CREDIT = "Пополнение баланса администратором"
SOURCES = {
    "platega": "Пополнение баланса через Platega",
    "cryptobot": "Пополнение через Crypto Bot",
    "telegram_stars": "Пополнение через Telegram Stars",
}


def rub(value):
    value = Decimal(str(value))
    if not value.is_finite():
        raise ValueError("Invalid wallet amount")
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def bonus_for(amount):
    return rub(rub(amount) * RATE)


eligible = promo.first_eligible
banner = promo.banner
issue = promo.issue


async def preview(db, uid, amount, provider=None):
    options = await promo.candidates(db,uid,provider=provider)
    cents = int(rub(amount)*100)
    p,extra = promo.best(options,cents)
    return promo.describe(p,cents,extra)


async def credit(db, payment, *, charge_id=None, payer=None):
    """Only call after successful provider validation. Returns (telegram_id, text) or None."""
    if payment.order_id is not None or payment.provider not in SOURCES or not payment.id:
        raise ValueError("Not a shop balance invoice")
    if payment.status == "CONFIRMED" or payment.confirmed_at is not None:
        return None
    amount = rub(payment.amount)
    if amount <= 0:
        raise ValueError("Top-up amount must be positive")
    if payment.provider == "telegram_stars" and (not charge_id or payer is None):
        raise ValueError("Missing Stars charge or payer")

    # Always take the payment lock before the user lock. No provider calls under either lock.
    values = dict(status="CONFIRMED", confirmed_at=utcnow())
    if charge_id:
        values["external_id"] = charge_id
    claimed = await db.scalar(
        update(Payment).where(Payment.id == payment.id, Payment.user_id == payment.user_id,
            Payment.order_id.is_(None), Payment.status != "CONFIRMED",
            Payment.confirmed_at.is_(None), Payment.amount == payment.amount,
            Payment.provider == payment.provider)
        .values(**values).returning(Payment.id))
    if claimed is None:
        return None
    user = await db.scalar(select(User).where(User.id == payment.user_id)
                           .with_for_update().execution_options(populate_existing=True))
    if user is None or (payer is not None and payer != user.telegram_id):
        raise ValueError("Invalid top-up owner")

    cents, action, outcome = await promo.settle(db,payment,int(amount*100))
    bonus = Decimal(cents)/100
    total = amount + bonus
    user.balance = float(rub(user.balance) + total)
    db.add(Transaction(user_id=user.id, amount=float(amount), type="TOPUP",
                       description=f"{SOURCES[payment.provider]} #{payment.id}"))
    details = ""
    if bonus:
        label = promo.AUDIENCES[action.audience]
        kind = KIND if action.audience=="first" else promo.REWARD_KIND
        db.add(Transaction(user_id=user.id,amount=float(bonus),type=kind,
                           description=f"Бонус · {label} · платёж #{payment.id}"))
        details = (f"Пополнение: {amount:.2f} ₽\n"
                   f"🎁 {label}: <b>+{bonus:.2f} ₽</b>\n")
    elif outcome!="none":
        explanation = {"limit":"Лимит бонусов уже использован.",
                       "expired":"Срок действия предложения истёк.",
                       "budget":"Бюджет акции закончился после истечения резерва.",
                       "changed":"Условия счёта изменились. Обратись в поддержку."}
        details = explanation.get(outcome,"") + "\n"
    return user.telegram_id, (
        f"✅ <b>Баланс пополнен!</b>\n{details}"
        f"Зачислено: <b>{total:.2f} ₽</b>\n"
        f"Текущий баланс: <b>{user.balance:.2f} ₽</b>")
