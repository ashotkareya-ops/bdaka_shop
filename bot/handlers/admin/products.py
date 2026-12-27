"""Private, button-driven product creation, assignment and delivery configuration."""
import re
import secrets
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from admin.permissions import is_admin_id
from bot.handlers.admin.dashboard import _is_admin_callback, _product_actions_keyboard
from bot.handlers.balance import clear_pending_input
from database.models.category import Category
from database.models.digital_key import DigitalKey
from database.models.product import Product
from services.activations import DEFAULT_PROMPT, SHOP_PROMPT, UNITS_PROMPT, pack_total, star_amount

router = Router()
PAGE = 9


class ProductWizard(StatesGroup):
    name = State()
    price = State()
    kind = State()
    prompt = State()
    review = State()


def buttons(*rows):
    kb = InlineKeyboardBuilder()
    for title, action in rows:
        kb.button(text=title, callback_data=action)
    kb.adjust(1)
    return kb.as_markup()


def back(pid):
    return f"admin:product:manage:{pid}" if pid else "admin:products"


@router.callback_query(F.data.regexp(r"^edititem:cats:[0-9]{1,10}:[0-9]{1,6}$"))
async def categories(callback: CallbackQuery, session, state: FSMContext):
    if not _is_admin_callback(callback):
        return await callback.answer("Нет доступа", show_alert=True)
    await state.clear()
    pid, page = map(int, callback.data.split(":")[2:])
    product = await session.get(Product, pid) if pid else None
    if pid and not product:
        return await callback.answer("Товар не найден", show_alert=True)
    rows = (await session.scalars(
        select(Category).order_by(Category.name, Category.id).offset(PAGE * page).limit(PAGE + 1)
    )).all()
    choices = []
    for category in rows[:PAGE]:
        current = product and product.category_id == category.id
        icon = "✅" if current else "📁" if category.is_active else "⚫"
        target = f"set:{pid}:{category.id}" if pid else f"new:{category.id}"
        choices.append((f"{icon} {category.name[:45]}", "edititem:" + target))
    if page:
        choices.append(("⬅️ Предыдущие", f"edititem:cats:{pid}:{page-1}"))
    if len(rows) > PAGE:
        choices.append(("Следующие ➡️", f"edititem:cats:{pid}:{page+1}"))
    if product and product.supplier_name and product.category_locked:
        choices.append(("🔄 Категория поставщика", f"edititem:set:{pid}:0"))
    if not rows:
        choices.append(("➕ Создать категорию", "admin:category:create"))
    choices.append(("⬅️ Назад", back(pid)))
    item = f"«{escape(product.name)}»" if product else "нового товара"
    await callback.message.edit_text(
        f"📁 <b>Выбери категорию для {item}</b>\n\n⚫ Скрытая категория не видна покупателям.",
        reply_markup=buttons(*choices))
    await callback.answer()


@router.callback_query(F.data.regexp(r"^edititem:set:[0-9]{1,10}:[0-9]{1,10}$"))
async def change_category(callback: CallbackQuery, session, state: FSMContext):
    if not _is_admin_callback(callback):
        return await callback.answer("Нет доступа", show_alert=True)
    await state.clear()
    pid, cid = map(int, callback.data.split(":")[2:])
    product = await session.get(Product, pid, with_for_update=True)
    category = await session.get(Category, cid) if cid else None
    if not product or (cid and not category) or (not cid and not product.supplier_name):
        return await callback.answer("Товар или категория не найдены", show_alert=True)
    product.category_locked = bool(cid)
    if category:
        if product.category_id != cid:
            product.catalog_position = None
        product.category_id = cid
        text = f"📁 Категория: <b>{escape(category.name)}</b>"
        if not category.is_active:
            text += "\n⚠️ Включи категорию, чтобы товар был виден покупателям."
    else:
        text = "Категория обновится при следующей синхронизации с поставщиком."
    await session.commit()
    await callback.message.edit_text(f"✅ {escape(product.name)}\n{text}",
                                     reply_markup=_product_actions_keyboard(product))
    await callback.answer("Сохранено")


async def _kind(target, state, *, edit=False):
    data = await state.get_data()
    await state.set_state(ProductWizard.kind)
    pid, token = data["pid"], data["token"]
    text = f"<b>{escape(data['name'])}</b> · {data['price']:.2f} ₽\n\n"
    if data.get("old"):
        text += "Текущий текст покупателю\n" + escape(data["old"]) + "\n\n"
    text += ("Выбери способ выдачи. Для цифровых товаров внутри Telegram используется оплата Stars. "
             "Другие способы магазина подходят для товаров и услуг вне цифрового каталога.")
    bulk = data.get("bulk", False)
    if bulk:
        text += ("\n\n⭐ Сначала количество звёзд, затем @username. "
                 f"Цена за 1 000 ⭐ — {data['price']:.2f} ₽. Итого округляется вверх до рубля. "
                 f"Например, 50 ⭐ — {pack_total(data['price'], 50)} ₽.\n"
                 "Теперь выбери режим оплаты для ручной выдачи.")
    choices = [
        ("✅ Количество звёзд включено · выключить" if bulk else "⭐ Количество звёзд → @username",
         f"edititem:quantity:{token}"),
        ("⭐ По @username · оплата Stars" if bulk else "⭐ Telegram Premium · по @username",
         f"edititem:stars:{token}"),
        ("✍️ По @username · способы магазина", f"edititem:shop:{token}"),
    ]
    if not bulk:
        choices.append(("🔑 Выдача ключей со склада", f"edititem:keys:{token}"))
    choices.append(("Отмена", back(pid)))
    send = target.edit_text if edit else target.answer
    await send(text, reply_markup=buttons(*choices), disable_web_page_preview=True)


@router.callback_query(F.data.regexp(r"^edititem:(new|mode):[0-9]{1,10}$"))
async def begin(callback: CallbackQuery, session, state: FSMContext):
    if not _is_admin_callback(callback):
        return await callback.answer("Нет доступа", show_alert=True)
    _, action, number = callback.data.split(":")
    clear_pending_input(callback.from_user.id)
    await state.clear()
    token = secrets.token_hex(8)
    if action == "new":
        cat = await session.get(Category, int(number))
        if not cat:
            return await callback.answer("Категория не найдена", show_alert=True)
        await state.set_data(dict(pid=0, cid=cat.id, token=token))
        await state.set_state(ProductWizard.name)
        await callback.message.edit_text(
            f"📁 {escape(cat.name)}\n\nОтправь название товара, например «Telegram Premium на 3 месяца».",
            reply_markup=buttons(("Отмена", "admin:products")))
    else:
        p = await session.get(Product, int(number))
        if not p or p.supplier_name:
            return await callback.answer("Для ручной выдачи создай отдельный товар без поставщика.", show_alert=True)
        await state.set_data(dict(pid=p.id, cid=p.category_id, name=p.name, price=p.price, old=p.activation_prompt,
                                  old_stars=p.activation_stars_only, old_bulk=p.activation_quantity,
                                  bulk=p.activation_quantity, token=token))
        await _kind(callback.message, state, edit=True)
    await callback.answer()


async def _preview(target, state, prompt):
    data = await state.get_data()
    await state.update_data(prompt=prompt)
    await state.set_state(ProductWizard.review)
    price = f"{data['price']:.2f} ₽"
    if data.get("bulk"):
        price += " за 1 000 ⭐ · сумма округляется вверх до рубля"
        price += f"\n50 ⭐ — {pack_total(data['price'], 50)} ₽ · 250 ⭐ — {pack_total(data['price'], 250)} ₽"
        price += "\nКоличество от 50 до 1 000 000 → @username"
    elif prompt and data["kind"] == "stars":
        price += f" · {star_amount(data['price'])} ⭐"
    mode = {"keys": "Ключи со склада", "stars": "По @username · Telegram Stars",
            "shop": "По @username · способы магазина"}[data["kind"]]
    text = f"<b>{escape(data['name'])}</b>\n{price}\n{mode}"
    if prompt:
        text += "\n\n<b>Сообщение покупателю</b>\n" + escape(prompt)
    save = "✅ Сохранить" if data["pid"] else "✅ Создать товар"
    await target.answer(text, reply_markup=buttons(
        (save, "edititem:save:" + data["token"]), ("Отмена", back(data["pid"]))),
        disable_web_page_preview=True)


@router.message(ProductWizard.name, F.text, ~F.text.startswith("/"))
@router.message(ProductWizard.price, F.text, ~F.text.startswith("/"))
@router.message(ProductWizard.prompt, F.text, ~F.text.startswith("/"))
async def input_text(message: Message, state: FSMContext):
    if message.chat.type != "private" or not is_admin_id(message.from_user.id):
        return
    step = await state.get_state()
    value = message.text.strip()
    if step == ProductWizard.name.state:
        if not value or len(value) > 180 or "\n" in value:
            return await message.answer("Введи название в одну строку, до 180 символов.")
        await state.update_data(name=value)
        await state.set_state(ProductWizard.price)
        await message.answer("Отправь цену в рублях. Для звёзд укажи цену за 1 000 ⭐, например 1352.",
                             reply_markup=buttons(("Отмена", "admin:products")))
    elif step == ProductWizard.price.state:
        if not re.fullmatch(r"[0-9]{1,8}([.,][0-9]{1,2})?", value) or float(value.replace(",", ".")) <= 0:
            return await message.answer("Нужна положительная цена, например 990,50.")
        await state.update_data(price=float(value.replace(",", ".")))
        await _kind(message, state)
    elif step == ProductWizard.prompt.state:
        if not value or len(value) > 1200:
            return await message.answer("Нужно от 1 до 1200 символов. Попробуй ещё раз.")
        await _preview(message, state, value)


@router.callback_query(F.data.regexp(r"^edititem:(stars|shop|keys|quantity|default|save):[a-f0-9]{16}$"))
async def choose(callback: CallbackQuery, session, state: FSMContext):
    if not _is_admin_callback(callback):
        return await callback.answer("Нет доступа", show_alert=True)
    _, action, token = callback.data.split(":")
    data = await state.get_data()
    step = await state.get_state()
    expected = {"save": ProductWizard.review, "default": ProductWizard.prompt}.get(action, ProductWizard.kind)
    if data.get("token") != token or step != expected.state:
        return await callback.answer("Кнопка устарела. Открой товар заново.", show_alert=True)
    if action == "save":
        return await _save(callback, session, state, data)
    bulk = bool(data.get("bulk"))
    if action == "quantity":
        await state.update_data(bulk=not bulk, token=secrets.token_hex(8))
        await _kind(callback.message, state, edit=True)
        return await callback.answer()
    current = data.get("old") if bulk == bool(data.get("old_bulk")) else None
    if action == "default":
        example = UNITS_PROMPT if bulk else DEFAULT_PROMPT if data["kind"] == "stars" else SHOP_PROMPT
        await _preview(callback.message, state, current or example)
    elif action == "keys":
        if bulk:
            return await callback.answer("Выбери ручную выдачу.", show_alert=True)
        await state.update_data(kind=action)
        await _preview(callback.message, state, None)
    else:
        await state.update_data(kind=action)
        await state.set_state(ProductWizard.prompt)
        example = UNITS_PROMPT if bulk else DEFAULT_PROMPT if action == "stars" else SHOP_PROMPT
        label = "Оставить текущий текст" if current else "Взять пример"
        moment = "после выбора количества звёзд" if bulk else "сразу после выбора товара"
        await callback.message.answer(
            f"✍️ Напиши сообщение покупателю. Бот покажет его {moment}. "
            "Допускаются переносы строк и эмодзи, до 1200 символов.\n\nПример\n" + example,
            reply_markup=buttons((label, "edititem:default:" + token), ("Отмена", back(data["pid"]))))
    await callback.answer()


async def _save(callback, session, state, data):
    pid, cid = data["pid"], data["cid"]
    cat = await session.get(Category, cid, with_for_update=True)
    if not cat:
        return await callback.answer("Категория уже удалена.", show_alert=True)
    if pid:
        p = await session.get(Product, pid, with_for_update=True)
        if (not p or p.supplier_name or p.activation_prompt != data["old"] or p.category_id != cid
                or p.activation_quantity != data["old_bulk"]
                or p.activation_stars_only != data["old_stars"] or p.price != data["price"]):
            return await callback.answer("Товар изменился. Открой его заново.", show_alert=True)
        if data["prompt"] and await session.scalar(select(DigitalKey.id).where(
                DigitalKey.product_id == pid, DigitalKey.status == "AVAILABLE")):
            return await callback.answer("Есть ключи на складе. Создай отдельный товар для ручной выдачи.", show_alert=True)
    else:
        if await session.scalar(select(Product.id).where(Product.category_id == cid, Product.name == data["name"])):
            return await callback.answer("В этой категории уже есть товар с таким названием.", show_alert=True)
        p = Product(category_id=cid, name=data["name"], price=data["price"], manual_price=data["price"],
                    category_locked=True, is_active=True)
        session.add(p)
    p.activation_quantity = bool(data.get("bulk") and data.get("prompt"))
    p.activation_prompt = data["prompt"]
    p.activation_stars_only = data["kind"] != "shop"
    await session.commit()
    await state.clear()
    text = f"✅ <b>{escape(p.name)}</b> сохранён\n📁 {escape(cat.name)} · ID товара {p.id}"
    if not cat.is_active or not p.is_active:
        text += "\n⚠️ Проверь, что товар и категория включены в каталоге."
    if p.activation_quantity:
        text += f"\n⭐ Количество → @username · {p.price:.2f} ₽ за 1 000 звёзд."
    if p.activation_prompt:
        text += "\nПосле оплаты заказ появится в разделе «Оплаченные активации»."
    await callback.message.edit_text(text, reply_markup=_product_actions_keyboard(p))
    await callback.answer()
