from pathlib import Path
from aiogram.types import FSInputFile, InputMediaPhoto, Message
from aiogram.exceptions import TelegramBadRequest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BANNER_DIR = PROJECT_ROOT / "assets" / "banners"

# One active screen per private chat. The screen is also edited on callback navigation.
_ACTIVE_SCREENS: dict[int, int] = {}
_MAX_SCREENS = 10000


def _track(chat_id, message_id):
    _ACTIVE_SCREENS.pop(chat_id, None)
    if len(_ACTIVE_SCREENS) >= _MAX_SCREENS:
        _ACTIVE_SCREENS.pop(next(iter(_ACTIVE_SCREENS)))
    _ACTIVE_SCREENS[chat_id] = message_id


def product_banner(product) -> str:
    name = str(getattr(product, "name", "")).casefold()
    rules = (
        (("claude",), "claude.webp"),
        (("gemini",), "gemini.webp"),
        (("capcut", "cap cut"), "capcut.webp"),
        (("chatgpt", "chat gpt", "чат гпт"), "chatgpt.webp"),
        (("adobe", "photoshop", "premiere", "acrobat"), "adobe.webp"),
    )
    for needles, filename in rules:
        if any(word in name for word in needles):
            return filename
    return "catalog.webp"

async def _delete_previous(bot, chat_id: int, keep_message_id: int | None = None):
    previous_id = _ACTIVE_SCREENS.get(chat_id)
    if previous_id and previous_id != keep_message_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=previous_id)
        except TelegramBadRequest:
            pass
    if keep_message_id is not None:
        _track(chat_id, keep_message_id)
    else:
        _ACTIVE_SCREENS.pop(chat_id, None)

# Banners are 0.5-1.8 MB. Uploading them on every screen change made navigation slow, so the
# first upload's Telegram file_id is cached and reused (Telegram then does not re-transfer the file).
_FILE_IDS: dict[str, str] = {}


def _remember(banner_name: str, result) -> None:
    photos = getattr(result, "photo", None)
    if photos:
        _FILE_IDS[banner_name] = photos[-1].file_id


async def _with_photo(banner_name: str, path: Path, call):
    """call(photo) -> awaitable. Tries the cached file_id first; on a stale id uploads the file again."""
    cached = _FILE_IDS.get(banner_name)
    if cached:
        try:
            return await call(cached)
        except TelegramBadRequest as exc:
            if "not modified" in str(exc):
                raise
            _FILE_IDS.pop(banner_name, None)  # stale/invalid id: fall back to a fresh upload
    result = await call(FSInputFile(path))
    _remember(banner_name, result)
    return result


def from_mailing(target):
    # A recall must never delete a checkout screen that replaced a newsletter.
    rows = getattr(getattr(target, "reply_markup", None), "inline_keyboard", None) or []
    actions = [getattr(b, "callback_data", None) or "" for row in rows for b in row]
    return (any(a in ("menu:catalog", "balance:topup") for a in actions)
            and any(a.startswith("mailpref:") and a != "mailpref:menu" for a in actions))


async def send_section(target: Message, banner_name: str, caption: str, reply_markup=None):
    chat_id = target.chat.id
    bot = target.bot
    path = BANNER_DIR / banner_name

    # User message: it is a slash command or text navigation. Remove it and replace
    # the previously displayed screen instead of stacking another message.
    command = target.from_user and not target.from_user.is_bot
    if command or from_mailing(target):
        if command:
            try:
                await target.delete()
            except TelegramBadRequest:
                pass
        await _delete_previous(bot, chat_id)
        if path.is_file():
            sent = await _with_photo(banner_name, path, lambda photo: bot.send_photo(
                chat_id=chat_id, photo=photo, caption=caption, reply_markup=reply_markup))
        else:
            sent = await bot.send_message(chat_id=chat_id, text=caption, reply_markup=reply_markup)
        _track(chat_id, sent.message_id)
        return sent

    # Callback from a bot screen: remove any older tracked screen, then edit
    # the message containing the pressed button in place.
    await _delete_previous(bot, chat_id, keep_message_id=target.message_id)
    try:
        if target.photo and path.is_file():
            edited = await _with_photo(banner_name, path, lambda photo: bot.edit_message_media(
                chat_id=chat_id, message_id=target.message_id,
                media=InputMediaPhoto(media=photo, caption=caption), reply_markup=reply_markup))
        elif target.photo:
            edited = await bot.edit_message_caption(
                chat_id=chat_id, message_id=target.message_id,
                caption=caption, reply_markup=reply_markup,
            )
        elif path.is_file():
            edited = await _with_photo(banner_name, path, lambda photo: bot.edit_message_media(
                chat_id=chat_id, message_id=target.message_id,
                media=InputMediaPhoto(media=photo, caption=caption), reply_markup=reply_markup))
        else:
            edited = await bot.edit_message_text(
                chat_id=chat_id, message_id=target.message_id,
                text=caption, reply_markup=reply_markup,
            )
        _track(chat_id, target.message_id)
        return edited
    except TelegramBadRequest:
        # For example: a legacy message may be too old or not editable as expected.
        await _delete_previous(bot, chat_id, keep_message_id=target.message_id)
        try:
            await bot.delete_message(chat_id=chat_id, message_id=target.message_id)
        except TelegramBadRequest:
            pass
        if path.is_file():
            sent = await _with_photo(banner_name, path, lambda photo: bot.send_photo(
                chat_id=chat_id, photo=photo, caption=caption, reply_markup=reply_markup))
        else:
            sent = await bot.send_message(chat_id=chat_id, text=caption, reply_markup=reply_markup)
        _track(chat_id, sent.message_id)
        return sent
