"""Owner-only, private, two-step administrator management."""
from html import escape
import re
import secrets
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from bot.commands import configure_admin_menu
from bot.handlers.balance import clear_pending_input
from config.settings import settings
from database.models.shop_admin import ShopAdmin
from services import team

router = Router()
PAGE = 8


class TeamInput(StatesGroup):
    candidate = State()
    confirm = State()


def buttons(*choices):
    kb = InlineKeyboardBuilder()
    for label, data in choices:
        kb.button(text=label, callback_data=data)
    kb.adjust(1)
    return kb.as_markup()


def private_owner(message, uid):
    return bool(message and message.chat.type == "private" and message.chat.id == uid
                and uid in settings.owner_ids)


@router.message(Command("myid"), F.chat.type == "private")
async def my_id(message: Message):
    if message.from_user and message.chat.id == message.from_user.id:
        await message.answer(f"Ваш Telegram ID\n<code>{message.from_user.id}</code>\n\n"
                             "Нажмите на число, чтобы скопировать его.")


async def show_list(message, db, page=0, note=""):
    rows = (await db.scalars(select(ShopAdmin).where(
        ShopAdmin.bot_id == team.current_bot(), ShopAdmin.telegram_id.not_in(settings.owner_ids))
        .order_by(ShopAdmin.granted_at, ShopAdmin.telegram_id).offset(page * PAGE).limit(PAGE + 1))).all()
    if page and not rows:
        return await show_list(message, db, 0, note)
    choices = [("➕ Добавить администратора", "team:add")]
    for row in rows[:PAGE]:
        choices.append((f"👤 {row.display_name[:26]} · {row.telegram_id}", f"team:remove:{row.telegram_id}"))
    if page:
        choices.append(("⬅️ Предыдущие", f"team:list:{page-1}"))
    if len(rows) > PAGE:
        choices.append(("Следующие ➡️", f"team:list:{page+1}"))
    choices.append(("⬅️ В админку", "admin:home"))
    text = "👥 <b>Администраторы</b>\n\n"
    if note:
        text += note + "\n\n"
    text += "Владельцы из ADMIN_IDS защищены. Только они могут управлять доступом.\n\n"
    text += ("Выбери администратора, чтобы снять права." if rows
             else "Дополнительных администраторов пока нет.")
    try:
        await message.edit_text(text, reply_markup=buttons(*choices))
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            await message.answer(text, reply_markup=buttons(*choices))


def candidate_id(message):
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        sender = getattr(origin, "sender_user", None)
        if not sender or sender.is_bot:
            return None
        return sender.id
    text = (message.text or "").strip()
    if re.fullmatch(r"[1-9][0-9]{0,15}", text) and int(text) < 2**52:
        return int(text)
    return None


async def preview(state, owner, uid, label, *, grant, version=None):
    token = secrets.token_hex(10)
    await state.set_data(dict(owner=owner, target=uid, label=label, grant=grant,
                              token=token, expires=time.monotonic()+300, version=version))
    await state.set_state(TeamInput.confirm)
    who = f"<b>{escape(label)}</b>\nTelegram ID <code>{uid}</code>"
    if grant:
        title = "➕ Назначить администратора?"
        action = "✅ Назначить администратором"
        explanation = ("Сверь ID с человеком. Он увидит заказы и контакты покупателей, сможет выдавать товары, "
                       "менять цены и ссылки, удалять товары, отзывать рассылки у всех и начислять деньги на баланс. "
                       "Управлять другими администраторами он не сможет.")
    else:
        title = "Снять права администратора?"
        action = "⛔ Снять права"
        explanation = ("Доступ в админку и новые уведомления отключатся. Незакрытые заявки вернутся в очередь. "
                       "Перед повторной выдачей уточни, успел ли администратор передать товар.")
    return (f"<b>{title}</b>\n\n{who}\n\n{explanation}",
            buttons((action, f"team:confirm:{token}"), ("Отмена", "team:list:0")))


@router.message(TeamInput.candidate, F.chat.type == "private", ~F.successful_payment)
async def candidate(message: Message, session, state: FSMContext):
    owner = message.from_user.id
    if not private_owner(message, owner):
        return
    uid = candidate_id(message)
    if not uid or not 0 < uid < 2**52 or uid == team.current_bot():
        return await message.answer("Укажи числовой Telegram ID. Если автор пересылки скрыт, "
                                    "попроси человека отправить боту /myid и прислать число.")
    if uid in settings.admins:
        return await message.answer("У этого человека уже есть доступ. Введи другой ID или нажми /cancel.")
    try:
        chat = await message.bot.get_chat(uid)
    except Exception:
        return await message.answer("Не удалось открыть профиль. Попроси человека написать этому боту /myid "
                                    "и проверь число ещё раз.")
    if chat.type != "private" or chat.id != uid:
        return await message.answer("Нужен личный аккаунт Telegram.")
    if await team.lookup(session, uid):
        return await message.answer("Уже есть в списке администраторов.")
    label = " ".join(s for s in (chat.first_name, chat.last_name, "@"+chat.username if chat.username else "") if s)
    label = " ".join(label.split())[:160] or "Без имени"
    text, markup = await preview(state, owner, uid, label, grant=True)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("team:"))
async def manage(callback: CallbackQuery, session, state: FSMContext):
    owner = callback.from_user.id
    msg = callback.message
    if not private_owner(msg, owner):
        return await callback.answer("Доступно владельцу в личном чате с ботом.", show_alert=True)
    data = callback.data
    if data == "team:add":
        clear_pending_input(owner)
        await state.clear()
        await state.set_state(TeamInput.candidate)
        await callback.answer()
        return await msg.edit_text(
            "➕ <b>Добавить администратора</b>\n\n"
            "Попроси человека отправить этому боту /myid. Введи его числовой Telegram ID "
            "или перешли сюда его сообщение с открытым именем автора.\n\n"
            "Перед назначением бот покажет профиль и список прав.",
            reply_markup=buttons(("Отмена", "team:list:0")))
    if re.fullmatch(r"team:list:[0-9]{1,6}", data):
        await state.clear()
        await callback.answer()
        return await show_list(msg, session, int(data.split(":")[2]))
    if re.fullmatch(r"team:remove:[1-9][0-9]{0,15}", data):
        uid = int(data.split(":")[2])
        row = await team.lookup(session, uid)
        if not row or uid in settings.owner_ids:
            return await callback.answer("Этот доступ нельзя снять через бота.", show_alert=True)
        text, markup = await preview(state, owner, uid, row.display_name, grant=False, version=row.version)
        await callback.answer()
        return await msg.edit_text(text, reply_markup=markup)
    info = await state.get_data()
    if (await state.get_state() != TeamInput.confirm.state or info.get("owner") != owner
            or data != "team:confirm:" + info.get("token", "") or info.get("expires", 0) < time.monotonic()):
        return await callback.answer("Подтверждение устарело. Снова открой «Администраторы».", show_alert=True)
    await state.clear()
    uid, grant = info["target"], info["grant"]
    try:
        await team.change(session, owner, uid, grant=grant, label=info["label"], expected=info["version"])
    except (ValueError, PermissionError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return await show_list(msg, session)
    await callback.answer("Права выданы" if grant else "Права сняты")
    ok = await configure_admin_menu(callback.bot, uid, grant)
    note = ("✅ Доступ выдан" if grant else "✅ Доступ снят") + f" · <code>{uid}</code>"
    if not ok:
        note += "\nTelegram не обновил меню команд. Изменение прав уже действует."
    try:
        await callback.bot.send_message(uid, "✅ Ты назначен администратором магазина. Открой /admin."
                                        if grant else "Доступ к админке магазина снят.")
    except Exception:
        note += "\nНе удалось доставить личное уведомление."
    await show_list(msg, session, note=note)
