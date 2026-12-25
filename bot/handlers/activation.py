"""Private buyer flow. Usernames never travel in payment URLs or callback_data."""
import secrets
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from bot.handlers.balance import clear_pending_input
from bot.handlers.orders import (create_balance_order, create_crypto_order, create_platega_order,
                                 create_stars_order)
from database.models.product import Product
from database.models.user import User
from services.activations import activation_price, available, snapshot, star_amount, username
from services.shop_settings import get_shop_setting
from config.settings import settings

router = Router()


class Recipient(StatesGroup):
    entering = State()
    checking = State()


@router.message(Command("paysupport"), F.chat.type == "private")
async def support(message: Message, session):
    url = await get_shop_setting(session, "shop_support_url")
    kb = InlineKeyboardBuilder()
    if url:
        kb.button(text="🎧 Написать в поддержку", url=url)
    kb.button(text="📦 Мои покупки", callback_data="profile:purchases")
    kb.adjust(1)
    await message.answer("Вопросы по покупке решает магазин. Откройте «Мои покупки» и сообщите "
                         "поддержке магазина номер заказа и суть проблемы. "
                         "Никому не сообщайте пароль или коды входа.",
                         reply_markup=kb.as_markup())


async def begin(callback: CallbackQuery, session, state: FSMContext, product):
    if callback.message.chat.id != callback.from_user.id or not await available(session, product):
        return await callback.answer("Откройте доступный товар в личном чате с ботом.", show_alert=True)
    clear_pending_input(callback.from_user.id)
    await state.clear()
    token = secrets.token_hex(10)
    await state.set_data({"owner": callback.from_user.id, "offer": snapshot(product), "token": token})
    await state.set_state(Recipient.entering)
    kb = InlineKeyboardBuilder()
    if username(callback.from_user.username or ""):
        kb.button(text=f"🙋 Для себя · @{callback.from_user.username}", callback_data=f"myname:{token}")
    kb.button(text="Отмена", callback_data=f"cat:{product.category_id}")
    kb.adjust(1)
    await callback.message.answer(
        f"⭐ <b>{escape(product.name)}</b> · {activation_price(product)}\n\n"
        f"{escape(product.activation_prompt)}\n\n"
        "Отправьте только @username. Пароль, номер телефона и код входа не нужны.",
        reply_markup=kb.as_markup(), disable_web_page_preview=True)
    await callback.answer()


async def _check(target, session, state, name):
    if not name:
        await target.answer("Введите одно имя, например <code>@example_user</code>. "
                            "Нужны латинские буквы, цифры или подчёркивание. Отмена — /cancel.")
        return
    data = await state.get_data()
    offer = data.get("offer", {})
    product = await session.get(Product, offer["product_id"]) if offer else None
    if (not await available(session, product) or snapshot(product) != offer
            or data.get("owner") != target.chat.id):
        await state.clear()
        await target.answer("Карточка изменилась. Выберите товар заново в /catalog.")
        return
    token = secrets.token_hex(10)
    await state.update_data(recipient=name, token=token)
    await state.set_state(Recipient.checking)
    kb = InlineKeyboardBuilder()
    if not product.activation_stars_only and settings.platega_enabled:
        kb.button(text="💳 Банковская карта / СБП", callback_data=f"actpay:platega:{token}")
    kb.button(text=f"⭐ Оплатить · {star_amount(product.price)} Stars", callback_data=f"actpay:stars:{token}")
    if not product.activation_stars_only:
        if settings.crypto_pay_enabled:
            kb.button(text="🪙 Криптовалюта (Crypto Bot)", callback_data=f"actpay:crypto:{token}")
        balance = await session.scalar(select(User.balance).where(User.telegram_id == target.chat.id)) or 0
        if balance >= product.price:
            kb.button(text=f"💰 С баланса · {balance:.2f} ₽", callback_data=f"actpay:balance:{token}")
        else:
            kb.button(text="💰 Пополнить баланс", callback_data="balance:topup")
    kb.button(text="📄 Условия покупки", callback_data="legal:agreement")
    kb.button(text="✏️ Изменить получателя", callback_data=f"product:{product.id}")
    kb.button(text="Отмена", callback_data=f"cat:{product.category_id}")
    kb.adjust(1)
    await target.answer(
        f"<b>Проверьте получателя перед оплатой</b>\n\n"
        f"{escape(product.name)}\n🎁 Получатель: <b>@{name}</b>\n"
        f"К оплате: <b>{activation_price(product)}</b>\n\n"
        "Откройте @username и проверьте профиль. Имя сохранится в заказе. "
        "После оплаты его получит администратор для ручной выдачи.\n\n"
        "Выбирая оплату, вы подтверждаете получателя и принимаете условия покупки.",
        reply_markup=kb.as_markup(), disable_web_page_preview=True)


@router.message(Recipient.entering, F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def typed(message: Message, session, state: FSMContext):
    await _check(message, session, state, username(message.text))


@router.callback_query(F.data.startswith("myname:"))
async def own(callback: CallbackQuery, session, state: FSMContext):
    data = await state.get_data()
    if (not callback.message or callback.message.chat.id != callback.from_user.id
            or await state.get_state() != Recipient.entering.state
            or callback.data.split(":", 1)[1] != data.get("token")):
        return await callback.answer("Откройте товар заново.", show_alert=True)
    await callback.answer()
    await _check(callback.message, session, state, username(callback.from_user.username or ""))


@router.callback_query(F.data.startswith("actpay:"))
async def pay(callback: CallbackQuery, session, state: FSMContext):
    data = await state.get_data()
    parts = callback.data.split(":")
    methods = {"platega": create_platega_order, "crypto": create_crypto_order,
               "stars": create_stars_order, "balance": create_balance_order}
    if (not callback.message or callback.message.chat.id != callback.from_user.id
            or len(parts) != 3 or parts[1] not in methods or data.get("token") != parts[2]
            or await state.get_state() != Recipient.checking.state):
        return await callback.answer("Эта кнопка устарела. Проверьте уже созданный счёт или откройте товар заново.",
                                     show_alert=True)
    await state.clear()
    await methods[parts[1]](callback, session, data["offer"]["product_id"], 1, activation=data)
