"""Private buyer flow. Usernames never travel in payment URLs or callback_data."""
import secrets
import re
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
from services.activations import (MIN_UNITS, MAX_UNITS, PACKS, activation_price, activation_total,
                                  available, snapshot, star_amount, username, valid_quantity)
from services.shop_settings import get_shop_setting
from config.settings import settings

router = Router()


class Recipient(StatesGroup):
    packages = State()
    custom = State()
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


async def begin(callback: CallbackQuery, session, state: FSMContext, product, *, single=False):
    if (not callback.message or callback.message.chat.id != callback.from_user.id
            or not await available(session, product)):
        return await callback.answer("Откройте доступный товар в личном чате с ботом.", show_alert=True)
    clear_pending_input(callback.from_user.id)
    await state.clear()
    # A standalone category has its own preset screen. A product offered
    # alongside other packages opens the input directly, even on old keyboards.
    if product.activation_quantity and not single:
        other = await session.scalar(select(Product.id).where(
            Product.category_id == product.category_id, Product.id != product.id,
            Product.is_active.is_(True), Product.price > 0).limit(1))
        single = other is None
    await state.set_data({"owner": callback.from_user.id, "offer": snapshot(product), "single": single})
    if product.activation_quantity and not single:
        await _custom_input(callback.message, state, product, direct=True)
    elif product.activation_quantity:
        await _packages(callback.message, state, product)
    else:
        await _ask_name(callback.message, callback.from_user, state, product, 1)
    await callback.answer()


async def _packages(target, state, product):
    draft = await state.get_data()
    token = secrets.token_hex(10)
    await state.update_data(token=token, quantity=None, recipient=None)
    await state.set_state(Recipient.packages)
    kb = InlineKeyboardBuilder()
    for count in PACKS:
        kb.button(text=f"⭐ {count} Stars · {activation_price(product, count)}",
                  callback_data=f"starqty:{count}:{token}")
    kb.button(text="✍️ Своё количество", callback_data=f"starqty:custom:{token}")
    back = "back:catalog" if draft.get("single") else f"cat:{product.category_id}"
    kb.button(text="⬅️ Назад", callback_data=back)
    kb.adjust(1)
    await target.answer(
        f"🌟 <b>{escape(product.name)}</b>\n\n"
        "Звёзды для себя или в подарок по <code>@username</code>.\n"
        f"Выберите пакет или введите своё количество от {MIN_UNITS} до 1 000 000.",
        reply_markup=kb.as_markup())


async def _custom_input(target, state, product, *, direct):
    token = secrets.token_hex(10)
    category = product.category_id if direct else None
    await state.update_data(token=token, quantity=None, recipient=None, return_category=category)
    await state.set_state(Recipient.custom)
    await target.answer("✍️ Введите количество звёзд от 50 до 1 000 000 целым числом. Например, 350.",
                        reply_markup=_back(token, category=category))


def _back(token, own_name=None, *, category=None):
    kb = InlineKeyboardBuilder()
    if username(own_name or ""):
        kb.button(text=f"🙋 Для себя · @{own_name}", callback_data=f"myname:{token}")
    destination = f"cat:{category}" if category is not None else f"starqty:back:{token}"
    kb.button(text="⬅️ Назад", callback_data=destination)
    kb.adjust(1)
    return kb.as_markup()


async def _ask_name(target, sender, state, product, quantity):
    token = secrets.token_hex(10)
    await state.update_data(quantity=quantity, recipient=None, token=token)
    await state.set_state(Recipient.entering)
    kb = InlineKeyboardBuilder()
    if username(sender.username or ""):
        kb.button(text=f"🙋 Для себя · @{sender.username}", callback_data=f"myname:{token}")
    if product.activation_quantity:
        title = f"Количество: <b>{quantity} ⭐</b> · {activation_price(product, quantity)}"
        kb.button(text="⬅️ Назад", callback_data=f"starqty:back:{token}")
    else:
        title = f"⭐ <b>{escape(product.name)}</b> · {activation_price(product)}"
        kb.button(text="Отмена", callback_data=f"cat:{product.category_id}")
    kb.adjust(1)
    await target.answer(
        f"{title}\n\n{escape(product.activation_prompt)}\n\n"
        "Отправьте только @username. Пароль, номер телефона и код входа не нужны.",
        reply_markup=kb.as_markup(), disable_web_page_preview=True)


async def _current(target, session, state, data):
    offer = data.get("offer") or {}
    product = await session.get(Product, offer["product_id"]) if offer else None
    if (not await available(session, product) or snapshot(product) != offer
            or data.get("owner") != target.chat.id):
        await state.clear()
        await target.answer("Карточка изменилась. Выберите товар заново в /catalog.")
        return None
    return product


def _parse_count(value):
    value = value.strip()
    if not re.fullmatch(r"(?:[0-9]{1,7}|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3}){1,2})", value):
        return None
    count = int("".join(value.split()))
    return count if MIN_UNITS <= count <= MAX_UNITS else None


@router.callback_query(F.data.startswith("starqty:"))
async def pick_count(callback: CallbackQuery, session, state: FSMContext):
    parts = callback.data.split(":")
    data = await state.get_data()
    step = await state.get_state()
    if (not callback.message or callback.from_user.id != callback.message.chat.id
            or len(parts) != 3 or data.get("token") != parts[2]
            or data.get("owner") != callback.from_user.id or not data.get("offer", {}).get("quantity_enabled")):
        return await callback.answer("Кнопка устарела. Откройте последнее сообщение или /catalog.", show_alert=True)
    action = parts[1]
    if action == "back":
        valid = step in {Recipient.custom.state, Recipient.entering.state, Recipient.checking.state}
    elif action == "edit":
        valid = step == Recipient.checking.state
    else:
        valid = step == Recipient.packages.state and (action == "custom" or action in map(str, PACKS))
    if not valid:
        return await callback.answer("Снова выберите количество в каталоге.", show_alert=True)
    await callback.answer()
    product = await _current(callback.message, session, state, data)
    if not product:
        return
    if action == "back":
        if data.get("return_category") is not None:
            return await _custom_input(callback.message, state, product, direct=True)
        return await _packages(callback.message, state, product)
    if action == "custom":
        return await _custom_input(callback.message, state, product, direct=False)
    count = data.get("quantity") if action == "edit" else int(action)
    if valid_quantity(product, count):
        await _ask_name(callback.message, callback.from_user, state, product, count)


@router.message(Recipient.packages, F.chat.type == "private", F.text, ~F.text.startswith("/"))
@router.message(Recipient.custom, F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def enter_count(message: Message, session, state: FSMContext):
    data = await state.get_data()
    count = _parse_count(message.text)
    if count is None:
        await state.set_state(Recipient.custom)
        return await message.answer("Введите целое число от 50 до 1 000 000. Например, 350.",
                                    reply_markup=_back(data["token"], category=data.get("return_category")))
    product = await _current(message, session, state, data)
    if product and product.activation_quantity:
        await _ask_name(message, message.from_user, state, product, count)


async def _check(target, session, state, name):
    if not name:
        draft = await state.get_data()
        own_name = getattr(target.from_user, "username", None) if not target.from_user.is_bot else None
        markup = _back(draft["token"], own_name) if draft.get("offer", {}).get("quantity_enabled") else None
        await target.answer("Введите одно имя, например <code>@example_user</code>. "
                            "Нужны латинские буквы, цифры или подчёркивание. Отмена — /cancel.",
                            reply_markup=markup)
        return
    data = await state.get_data()
    product = await _current(target, session, state, data)
    quantity = data.get("quantity")
    if not product or not valid_quantity(product, quantity):
        return
    total = activation_total(product, quantity)
    count_line = f"Количество: <b>{quantity} ⭐</b>\n" if product.activation_quantity else ""
    token = secrets.token_hex(10)
    await state.update_data(recipient=name, token=token)
    await state.set_state(Recipient.checking)
    kb = InlineKeyboardBuilder()
    if not product.activation_stars_only and settings.platega_enabled:
        kb.button(text="💳 Банковская карта / СБП", callback_data=f"actpay:platega:{token}")
    kb.button(text=f"⭐ Оплатить · {star_amount(total)} Stars", callback_data=f"actpay:stars:{token}")
    if not product.activation_stars_only:
        if settings.crypto_pay_enabled:
            kb.button(text="🪙 Криптовалюта (Crypto Bot)", callback_data=f"actpay:crypto:{token}")
        balance = await session.scalar(select(User.balance).where(User.telegram_id == target.chat.id)) or 0
        if balance >= total:
            kb.button(text=f"💰 С баланса · {balance:.2f} ₽", callback_data=f"actpay:balance:{token}")
        else:
            kb.button(text="💰 Пополнить баланс", callback_data="balance:topup")
    kb.button(text="📄 Условия покупки", callback_data="legal:agreement")
    if product.activation_quantity:
        kb.button(text="✏️ Изменить получателя", callback_data=f"starqty:edit:{token}")
        kb.button(text="🔢 Изменить количество", callback_data=f"starqty:back:{token}")
    else:
        kb.button(text="✏️ Изменить получателя", callback_data=f"product:{product.id}")
    kb.button(text="Отмена", callback_data="back:catalog" if data.get("single") else f"cat:{product.category_id}")
    kb.adjust(1)
    if product.activation_quantity:
        return await target.answer(
            f"💳 <b>Оплата · {escape(product.name)}</b>\n\n"
            f"{count_line}Получатель: <b>@{name}</b>\n"
            f"К оплате: <b>{activation_price(product, quantity)}</b>\n\n"
            "Выберите способ оплаты. После оплаты заказ получит администратор для ручной выдачи.",
            reply_markup=kb.as_markup(), disable_web_page_preview=True)
    await target.answer(
        f"<b>Проверьте получателя перед оплатой</b>\n\n"
        f"{escape(product.name)}\n{count_line}🎁 Получатель: <b>@{name}</b>\n"
        f"К оплате: <b>{activation_price(product, quantity)}</b>\n\n"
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
    await methods[parts[1]](callback, session, data["offer"]["product_id"], data["quantity"], activation=data)
