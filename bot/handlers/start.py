import logging
from pathlib import Path

from aiogram import Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from database.models.user import User
from bot.utils.section_media import send_section
from bot.keyboards.main import main_menu
from services.shop_settings import get_shop_setting, set_shop_setting

router = Router()
log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SUBSCRIPTION_BANNER = PROJECT_ROOT / "assets" / "banners" / "subscription.png"


def subscription_keyboard(
    channel_url: str,
    chat_url: str,
    missing_channel: bool = True,
    missing_chat: bool = True,
    start_payload: str | None = None,
):
    """Show only the join buttons for destinations the user has not joined."""
    kb = InlineKeyboardBuilder()
    if missing_channel and channel_url:
        kb.button(text="📢 Подписаться на канал", url=channel_url)
    if missing_chat and chat_url:
        kb.button(text="💬 Вступить в чат", url=chat_url)
    callback_data = "subscription:check"
    if start_payload and start_payload.startswith("ref_"):
        callback_data = f"subscription:check:{start_payload}"
    kb.button(text="🔄 Проверить подписку", callback_data=callback_data)
    kb.adjust(1)
    return kb.as_markup()


async def get_subscription_state(bot, user_id: int, session) -> tuple[dict[str, bool], str | None]:
    """
    Return membership state and an error target.
    state values: True = joined, False = not joined, None = could not check.
    error target is 'chat_config' when /setshopchat has not been run, or
    'channel'/'chat' for Telegram API errors.
    """
    channel_id = await get_shop_setting(session, "required_channel_id")
    chat_id = await get_shop_setting(session, "required_chat_id")
    chat_url = await get_shop_setting(session, "required_chat_url")
    state: dict[str, bool] = {}

    targets = [("channel", channel_id)]
    if chat_url:
        if not chat_id:
            state["chat"] = False
            # Still check the channel so its button can disappear independently.
            try:
                member = await bot.get_chat_member(channel_id, user_id)
                state["channel"] = _is_member(member)
            except TelegramAPIError:
                log.exception("Could not check channel membership for user_id=%s", user_id)
                state["channel"] = None
                return state, "channel"
            return state, "chat_config"
        targets.append(("chat", chat_id))

    for kind, chat in targets:
        try:
            member = await bot.get_chat_member(chat, user_id)
            state[kind] = _is_member(member)
        except TelegramAPIError:
            log.exception("Could not check %s membership for user_id=%s chat=%s", kind, user_id, chat)
            state[kind] = None
            return state, kind
    return state, None


def _is_member(member) -> bool:
    return member.status in {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    } or bool(getattr(member, "is_member", False))


async def show_subscription_required(
    target,
    session,
    start_payload: str | None = None,
    state: dict[str, bool] | None = None,
    error: str | None = None,
):
    state = state or {"channel": False, "chat": False}
    channel_url = await get_shop_setting(session, "required_channel_url")
    chat_url = await get_shop_setting(session, "required_chat_url")
    missing_channel = state.get("channel") is not True
    missing_chat = bool(chat_url) and state.get("chat") is not True

    if error:
        if error == "chat_config":
            channel_line = (
                "✅ Подписка на канал подтверждена.\n\n"
                if state.get("channel") is True
                else "📢 Для начала подпишитесь на канал магазина.\n\n"
            )
            text = (
                channel_line
                + "⚠️ Чат магазина ещё не подключён к проверке.\n\n"
                + "Администратору нужно добавить бота в чат и выполнить там команду /setshopchat."
            )
        else:
            failed_name = "чата" if error == "chat" else "канала"
            text = (
                f"⚠️ Сейчас не удалось проверить вступление в {failed_name}.\n\n"
                "Попробуйте ещё раз чуть позже. Если ошибка повторяется, сообщите администратору."
            )
    else:
        completed = []
        if state.get("channel") is True:
            completed.append("канал")
        if state.get("chat") is True:
            completed.append("чат магазина")
        prefix = ("✅ Уже подтверждено: " + " и ".join(completed) + ".\n\n") if completed else ""
        text = (
            "👋 Привет! Добро пожаловать в <b>BDAKA SHOP</b>!\n\n"
            + prefix
            + "Чтобы начать пользоваться ботом, выполните оставшиеся условия и нажмите «Проверить подписку»."
        )

    markup = subscription_keyboard(
        channel_url, chat_url, missing_channel, missing_chat, start_payload
    )
    if SUBSCRIPTION_BANNER.is_file():
        await target.answer_photo(
            photo=FSInputFile(SUBSCRIPTION_BANNER),
            caption=text,
            reply_markup=markup,
        )
    else:
        await target.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def update_subscription_message(callback: CallbackQuery, session, state, error, start_payload):
    """Edit the existing gate message so verified join buttons disappear."""
    channel_url = await get_shop_setting(session, "required_channel_url")
    chat_url = await get_shop_setting(session, "required_chat_url")
    missing_channel = state.get("channel") is not True
    missing_chat = bool(chat_url) and state.get("chat") is not True
    markup = subscription_keyboard(
        channel_url, chat_url, missing_channel, missing_chat, start_payload
    )

    if error == "chat_config":
        channel_line = (
            "✅ Подписка на канал подтверждена.\n\n"
            if state.get("channel") is True
            else "📢 Подпишитесь на канал магазина.\n\n"
        )
        text = (
            channel_line
            + "⚠️ Чат магазина ещё не подключён к проверке. Добавьте бота в чат администратором. Затем администратор магазина должен отправить в этом чате команду /setshopchat."
        )
    elif error:
        failed_name = "чата" if error == "chat" else "канала"
        text = f"⚠️ Не удалось проверить вступление в {failed_name}. Попробуйте ещё раз позже."
    else:
        completed = []
        if state.get("channel") is True:
            completed.append("канал")
        if state.get("chat") is True:
            completed.append("чат магазина")
        prefix = "✅ Подтверждено: " + " и ".join(completed) + ".\n\n"
        remaining = []
        if missing_channel:
            remaining.append("подпишитесь на канал")
        if missing_chat:
            remaining.append("вступите в чат магазина")
        text = prefix + "Осталось: " + " и ".join(remaining) + ". Нажмите «Проверить подписку» после вступления."

    try:
        if getattr(callback.message, "photo", None):
            await callback.message.edit_caption(caption=text, reply_markup=markup)
        else:
            await callback.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramAPIError:
        log.exception("Could not update subscription gate message")


async def ensure_user(session, telegram_user, start_payload: str | None = None):
    user = await session.scalar(select(User).where(User.telegram_id == telegram_user.id))
    if not user:
        referrer_id = None
        if start_payload and start_payload.startswith("ref_"):
            try:
                candidate = int(start_payload[4:])
                if candidate != telegram_user.id:
                    referrer = await session.scalar(select(User).where(User.telegram_id == candidate))
                    if referrer:
                        referrer_id = referrer.id
            except ValueError:
                pass
        user = User(
            telegram_id=telegram_user.id,
            username=telegram_user.username,
            full_name=telegram_user.full_name,
            balance=0,
            referrer_id=referrer_id,
        )
        session.add(user)
        await session.commit()
    return user


async def show_main_menu(target, user_name: str = "покупатель"):
    text = (
        f"👋 Добро пожаловать в <b>BDAKA SHOP</b>, {user_name}!\n\n"
        "<i>Выберите нужный раздел в меню ниже</i>"
    )
    await send_section(target, "home.png", text, reply_markup=main_menu())


@router.message(CommandStart())
async def start(message: Message, session):
    parts = (message.text or "").split(maxsplit=1)
    start_payload = parts[1].strip() if len(parts) == 2 else None
    state, error = await get_subscription_state(message.bot, message.from_user.id, session)
    if error or any(value is not True for value in state.values()):
        await show_subscription_required(message, session, start_payload, state, error)
        return
    await ensure_user(session, message.from_user, start_payload)
    await show_main_menu(message, message.from_user.first_name)


@router.callback_query(lambda c: c.data and c.data.startswith("subscription:check"))
async def subscription_check(callback: CallbackQuery, session):
    parts = (callback.data or "").split(":", maxsplit=2)
    start_payload = parts[2] if len(parts) == 3 else None
    state, error = await get_subscription_state(callback.bot, callback.from_user.id, session)

    if error or any(value is not True for value in state.values()):
        await callback.answer(
            "Не удалось проверить чат. Администратор должен настроить его." if error == "chat_config"
            else "Проверка обновлена. Осталось выполнить условия, указанные в сообщении.",
            show_alert=bool(error),
        )
        await update_subscription_message(callback, session, state, error, start_payload)
        return

    await ensure_user(session, callback.from_user, start_payload)
    await callback.answer("Подписка подтверждена!")
    try:
        await callback.message.delete()
    except TelegramAPIError:
        log.exception("Could not delete completed subscription message")
    await show_main_menu(callback.message, callback.from_user.first_name)


@router.message(Command("setshopchat"))
async def set_shop_chat_from_group(message: Message, session):
    """Bind the current Telegram group as the mandatory shop chat (admin only)."""
    from config.settings import settings

    if not message.from_user or message.from_user.id not in settings.admins:
        await message.answer("⛔ Эта команда доступна только администраторам магазина. Проверьте, что ваш числовой Telegram ID указан в ADMIN_IDS в файле .env.")
        return
    if message.chat.type not in {"group", "supergroup"}:
        await message.answer("Эту команду нужно отправить непосредственно в группе магазина.")
        return

    # Telegram recommends making the bot an administrator to reliably check members.
    try:
        bot_member = await message.bot.get_chat_member(message.chat.id, message.bot.id)
        if bot_member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            await message.answer("Сначала добавьте бота в администраторы этой группы, затем повторите /setshopchat.")
            return
    except TelegramAPIError:
        log.exception("Could not verify bot permissions in shop chat %s", message.chat.id)
        await message.answer("Не удалось проверить права бота. Сделайте его администратором и повторите команду.")
        return

    await set_shop_setting(session, "required_chat_id", str(message.chat.id))
    await message.answer(
        "✅ Чат магазина подключён для проверки подписки.\n"
        f"ID чата: <code>{message.chat.id}</code>\n"
        "Теперь бот будет проверять вступление и в канал, и в эту группу."
    )


@router.message(Command("help"))
async def buyer_help(message: Message):
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    await message.answer(
        "<b>Команды покупателя</b>\n"
        "/start — главное меню\n"
        "/catalog — каталог товаров\n"
        "/profile — профиль и баланс\n"
        "/balance — пополнение баланса\n"
        "/purchases — мои покупки\n"
        "/transactions — история операций\n"
        "/links — полезные ссылки"
    )


@router.callback_query(lambda c: c.data == "menu:home")
async def menu_home(callback: CallbackQuery):
    await show_main_menu(callback.message, callback.from_user.first_name)
    await callback.answer()
