import logging
from html import escape
from services import first_topup
from sqlalchemy.exc import IntegrityError
from pathlib import Path

from aiogram import Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from database.models.user import User
from bot.utils.section_media import send_section
from bot.keyboards.main import main_menu
from services.subscriptions import check_required_subscriptions, required_targets

router = Router()
log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SUBSCRIPTION_BANNER = PROJECT_ROOT / "assets" / "banners" / "home.webp"


async def subscription_keyboard(session, missing: list[str] | None = None, start_payload: str | None = None):
    kb = InlineKeyboardBuilder()
    missing_set = set(missing or [])
    targets = await required_targets(session)
    for title, _, url in targets:
        if url and (not missing_set or title in missing_set):
            kb.button(text=f"Подписаться: {title}", url=url)
    callback_data = "subscription:check"
    if start_payload and start_payload.startswith("ref_"):
        callback_data = f"subscription:check:{start_payload}"
    kb.button(text="🔄 Проверить подписку", callback_data=callback_data)
    kb.adjust(1)
    return kb.as_markup()


async def check_subscription(bot, session, user_id: int):
    # /start and the "check subscription" button must always see the fresh state.
    return await check_required_subscriptions(bot, session, user_id, use_cache=False)


async def show_subscription_required(target, session, start_payload: str | None = None,
                                     api_error: bool = False, unconfigured: bool = False,
                                     missing: list[str] | None = None):
    text = (
        "👋 Добро пожаловать в <b>BDAKA SHOP</b>!\n\n"
        "Чтобы пользоваться ботом, подпишитесь на новости магазина и вступите в чат магазина."
    )
    markup = await subscription_keyboard(session, missing, start_payload)
    if SUBSCRIPTION_BANNER.is_file():
        await target.answer_photo(photo=FSInputFile(SUBSCRIPTION_BANNER), caption=text, reply_markup=markup)
    else:
        await target.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def update_subscription_required(message, session, missing: list[str], start_payload: str | None = None):
    """Refresh the existing gate message, showing only links the user still needs."""
    text = (
        "👋 Добро пожаловать в <b>BDAKA SHOP</b>!\n\n"
        "Чтобы пользоваться ботом, подпишитесь на новости магазина и вступите в чат магазина."
    )
    markup = await subscription_keyboard(session, missing, start_payload)
    try:
        if getattr(message, "photo", None):
            await message.edit_caption(caption=text, reply_markup=markup)
        else:
            await message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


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
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            user = await session.scalar(select(User).where(User.telegram_id == telegram_user.id))
            if not user:
                raise
    return user


async def show_main_menu(target, user_name: str = "покупатель", offer=""):
    text = (
        f"👋 Добро пожаловать в <b>BDAKA SHOP</b>, {escape(user_name or 'покупатель')}!\n\n"
        f"{offer}"
        "<i>Выберите нужный раздел в меню ниже</i>"
    )
    await send_section(
        target, "home.webp", text,
        reply_markup=main_menu(),
    )


@router.message(CommandStart())
async def start(message: Message, session):
    parts = (message.text or "").split(maxsplit=1)
    start_payload = parts[1].strip() if len(parts) == 2 else None

    is_subscribed, missing, api_error, unconfigured = await check_subscription(message.bot, session, message.from_user.id)
    if not is_subscribed:
        await show_subscription_required(message, session, start_payload, api_error, unconfigured, missing)
        return

    user = await ensure_user(session, message.from_user, start_payload)
    await show_main_menu(message, message.from_user.first_name, await first_topup.banner(session, user.id))


@router.callback_query(lambda c: c.data and c.data.startswith("subscription:check"))
async def subscription_check(callback: CallbackQuery, session):
    parts = (callback.data or "").split(":", maxsplit=2)
    start_payload = parts[2] if len(parts) == 3 else None

    is_subscribed, missing, api_error, unconfigured = await check_subscription(callback.bot, session, callback.from_user.id)
    if not is_subscribed:
        await callback.answer()
        await update_subscription_required(callback.message, session, missing, start_payload)
        return

    user = await ensure_user(session, callback.from_user, start_payload)
    await callback.answer("Подписка подтверждена!")
    try:
        await callback.message.delete()
    except Exception:
        pass
    await show_main_menu(callback.message, callback.from_user.first_name, await first_topup.banner(session, user.id))


@router.message(Command("set_required_chat"))
async def set_required_chat_from_group(message: Message, session):
    """Admin-only: run this command inside the private/public store group once."""
    from config.settings import settings
    from services.shop_settings import set_shop_setting

    if not message.from_user or message.from_user.id not in settings.admins:
        return
    if message.chat.type not in {"group", "supergroup"}:
        await message.answer("Эту команду нужно отправить непосредственно в чате магазина.")
        return
    await set_shop_setting(session, "required_chat_id", str(message.chat.id))
    await message.answer("✅ ID чата магазина сохранён. Теперь подписка на чат будет проверяться по этой группе.")


@router.message(Command("help"))
async def buyer_help(message: Message):
    try:
        await message.delete()
    except Exception:
        pass
    await message.answer(
        "<b>Команды покупателя</b>\n"
        "/start — главное меню\n"
        "/catalog — каталог товаров\n"
        "/profile — профиль и баланс\n"
        "/balance — пополнение баланса\n"
        "/purchases — мои покупки\n"
        "/cancel — отменить текущее действие\n"
        "/transactions — история операций\n"
        "/links — полезные ссылки"
    )


@router.message(Command("cancel"))
async def buyer_cancel(message: Message, state: FSMContext):
    """Drop whatever the bot was waiting for (quantity / top-up amount) and go home."""
    current = await state.get_state() or ""
    if current.split(":")[0] in {"CategoryStates", "MarkupStates", "DescriptionStates", "ExchangeRateStates"}:
        raise SkipHandler  # admin wizards have their own /cancel
    from bot.handlers.balance import clear_pending_input
    clear_pending_input(message.from_user.id)
    await state.clear()
    await message.answer("Действие отменено.")
    await show_main_menu(message, message.from_user.first_name)


@router.callback_query(lambda c: c.data == "menu:home")
async def menu_home(callback: CallbackQuery, state: FSMContext):
    from bot.handlers.balance import clear_pending_input
    clear_pending_input(callback.from_user.id)
    await state.clear()
    await show_main_menu(callback.message, callback.from_user.first_name)
    await callback.answer()
