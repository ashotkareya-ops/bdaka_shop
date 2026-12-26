import secrets
from aiogram.utils.keyboard import InlineKeyboardBuilder
from config.settings import settings


def payment_method_keyboard(product_id: int, quantity: int = 1, balance: float | None = None,
                            total: float | None = None):
    kb = InlineKeyboardBuilder()
    if settings.platega_enabled:
        kb.button(text="💳 Банковская карта / СБП", callback_data=f"buy:platega:{product_id}:{quantity}")
    kb.button(text="⭐ Telegram Stars", callback_data=f"buy:stars:{product_id}:{quantity}")
    if settings.crypto_pay_enabled:
        kb.button(text="🪙 Криптовалюта (Crypto Bot)", callback_data=f"buy:crypto:{product_id}:{quantity}")
    if balance is not None and total is not None and balance + 1e-9 < total:
        kb.button(text=f"💰 С баланса — не хватает {total - balance:.0f} ₽ · Пополнить",
                  callback_data="balance:topup")
    else:
        label = f"💰 С баланса ({balance:.0f} ₽)" if balance is not None else "💰 С баланса"
        kb.button(text=label, callback_data=f"buy:balance:{product_id}:{quantity}:{secrets.token_hex(12)}")
    kb.button(text="⬅️ Назад к товару", callback_data=f"product:{product_id}")
    kb.button(text="🏠 Главное меню", callback_data="menu:home")
    kb.adjust(1)
    return kb.as_markup()


def invoice_keyboard(payment_url: str, order_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="🔗 Перейти к оплате", url=payment_url)
    kb.button(text="🔄 Проверить оплату", callback_data=f"payment:check:{order_id}")
    kb.button(text="🏠 Вернуться в главное меню", callback_data="menu:home")
    kb.adjust(1)
    return kb.as_markup()


def insufficient_balance_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ В каталог", callback_data="back:catalog")
    kb.button(text="🏠 Вернуться в главное меню", callback_data="menu:home")
    kb.adjust(1)
    return kb.as_markup()


def topup_method_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="⭐ Telegram Stars", callback_data="balance:method:stars")
    kb.button(text="🏦 Platega (СБП и другие способы)", callback_data="balance:method:platega")
    if settings.crypto_pay_enabled:
        kb.button(text="🪙 Crypto Bot (USDT)", callback_data="balance:method:crypto")
    kb.button(text="⬅️ В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Вернуться в главное меню", callback_data="menu:home")
    kb.adjust(1)
    return kb.as_markup()


def topup_amount_keyboard():
    kb = InlineKeyboardBuilder()
    for amount in (100, 300, 500, 1000):
        kb.button(text=f"⭐ {amount} ₽", callback_data=f"balance:amount:{amount}")
    kb.button(text="✍️ Ввести сумму", callback_data="balance:enter_amount")
    kb.button(text="⬅️ К способам оплаты", callback_data="balance:topup")
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Главное меню", callback_data="menu:home")
    kb.adjust(2, 2, 1, 1, 1)
    return kb.as_markup()


def topup_invoice_keyboard(payment_url: str, payment_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="🔗 Перейти к оплате", url=payment_url)
    kb.button(text="✅ Проверить оплату", callback_data=f"payment:check_topup:{payment_id}")
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Вернуться в главное меню", callback_data="menu:home")
    kb.adjust(1)
    return kb.as_markup()


def topup_crypto_amount_keyboard():
    kb = InlineKeyboardBuilder()
    for amount in (1, 3, 5, 10):
        kb.button(text=f"💵 {amount} $", callback_data=f"balance:cryptousd:{amount}")
    kb.button(text="✍️ Ввести сумму в $", callback_data="balance:cryptoenter")
    kb.button(text="⬅️ К способам оплаты", callback_data="balance:topup")
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Главное меню", callback_data="menu:home")
    kb.adjust(2, 2, 1, 1, 1, 1)
    return kb.as_markup()


def sbp_amount_keyboard():
    """Amounts for the SBP top-up review flow (no real payment is initiated yet)."""
    kb = InlineKeyboardBuilder()
    for amount in (100, 300, 500, 1000, 3000, 5000, 10000):
        kb.button(text=f"🏦 {amount:,} ₽".replace(",", " "), callback_data=f"balance:sbp:amount:{amount}")
    kb.button(text="✍️ Ввести сумму в чате", callback_data="balance:sbp:enter_amount")
    kb.button(text="⬅️ К способам оплаты", callback_data="balance:topup")
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.button(text="🏠 Главное меню", callback_data="menu:home")
    kb.adjust(2, 2, 2, 1, 1, 1, 1)
    return kb.as_markup()


def sbp_confirm_keyboard(amount: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="🏦 Оплатить через СБП", callback_data=f"balance:sbp:pay:{amount}")
    kb.button(text="⬅️ Выбрать другую сумму", callback_data="balance:method:sbp")
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.adjust(1)
    return kb.as_markup()


def platega_topup_amount_keyboard():
    kb = InlineKeyboardBuilder()
    for amount in (100, 300, 500, 1000, 3000, 5000, 10000):
        kb.button(text=f"🏦 {amount:,} ₽".replace(",", " "), callback_data=f"balance:platega:amount:{amount}")
    kb.button(text="✍️ Ввести сумму", callback_data="balance:platega:enter_amount")
    kb.button(text="⬅️ К способам оплаты", callback_data="balance:topup")
    kb.button(text="👤 В профиль", callback_data="balance:profile")
    kb.adjust(2, 2, 2, 1, 1, 1)
    return kb.as_markup()
