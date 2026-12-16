import logging
import re
import time
from urllib.parse import urlparse

from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from config.settings import settings
from services.shop_settings import get_shop_setting

log = logging.getLogger(__name__)

# A user who is already confirmed as a member is not re-checked on every tap: that cost two
# Telegram API calls per button press. The "check subscription" button and /start always re-check.
MEMBER_CACHE_TTL = 300.0
_MEMBER_OK: dict[int, float] = {}
_LAST_ADMIN_ALERT: dict[str, float] = {}
ALERT_INTERVAL = 1800.0


def forget_member(user_id: int) -> None:
    _MEMBER_OK.pop(user_id, None)


async def _alert_admins_once(bot, key: str, text: str) -> None:
    """Tell the admins about a misconfiguration, at most once per ALERT_INTERVAL per problem."""
    now = time.monotonic()
    if now - _LAST_ADMIN_ALERT.get(key, -ALERT_INTERVAL) < ALERT_INTERVAL:
        return
    _LAST_ADMIN_ALERT[key] = now
    for admin_id in settings.admins:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.warning("Could not alert admin %s", admin_id)


def _chat_reference_from_url(url: str) -> str | None:
    """Convert a public t.me username URL to @username; invite links need a stored chat ID."""
    value = (url or "").strip()
    if not value:
        return None
    if value.startswith("@"):
        return value
    if value.startswith("t.me/"):
        value = "https://" + value
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.netloc.lower() not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
        return None
    path = parsed.path.strip("/")
    if not path or path.startswith(("+", "joinchat/")):
        return None
    username = path.split("/", 1)[0]
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        return "@" + username
    return None


async def required_targets(session):
    """Use the News/Chat URLs shown in the profile; legacy IDs are internal fallbacks."""
    channel_url = (await get_shop_setting(session, "shop_news_url") or "").strip()
    chat_url = (await get_shop_setting(session, "shop_chat_url") or "").strip()

    channel_id = _chat_reference_from_url(channel_url) or (await get_shop_setting(session, "required_channel_id") or "").strip()
    chat_id = _chat_reference_from_url(chat_url) or (await get_shop_setting(session, "required_chat_id") or "").strip()

    # Always return both mandatory targets, even when a private invite link still
    # needs its internal chat ID to be captured with /set_required_chat.
    return [
        ("📢 Новости магазина", channel_id, channel_url),
        ("💬 Чат магазина", chat_id, chat_url),
    ]


def _is_member(member) -> bool:
    if member.status in {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
        return True
    return bool(getattr(member, "is_member", False))


async def check_required_subscriptions(bot, session, user_id: int, use_cache: bool = True):
    """Return (all_joined, missing_titles, api_error, unconfigured).

    The gate must never lock the whole shop because of OUR problem, so:
    * a Telegram API error (bot not admin in the channel, flood limit, outage) lets the user in
      (api_error=True) and the admins are alerted;
    * a target without a known chat id (private invite link, /set_required_chat not run yet)
      is skipped (unconfigured=True) and the admins are alerted.
    """
    if use_cache and _MEMBER_OK.get(user_id, 0.0) > time.monotonic():
        return True, [], False, False

    targets = await required_targets(session)
    missing: list[str] = []
    unconfigured = False
    api_error = False

    for title, chat_id, _ in targets:
        if not chat_id:
            unconfigured = True
            await _alert_admins_once(
                bot, f"unconfigured:{title}",
                f"⚠️ Обязательная подписка: для «{title}» не задан ID чата, проверка пропущена. "
                "Для приватного чата добавьте бота в чат и отправьте там /set_required_chat.")
            continue
        try:
            member = await bot.get_chat_member(chat_id, user_id)
        except TelegramAPIError as exc:
            api_error = True
            log.warning("Subscription check failed: user=%s target=%s error=%s", user_id, chat_id, exc)
            await _alert_admins_once(
                bot, f"api:{chat_id}",
                f"⚠️ Не удаётся проверить подписку на «{title}» ({chat_id}): {exc}. "
                "Пользователей пропускаю без проверки. Убедитесь, что бот — администратор канала/чата.")
            continue
        if not _is_member(member):
            missing.append(title)

    if missing:
        _MEMBER_OK.pop(user_id, None)
        return False, missing, api_error, unconfigured
    if not api_error and not unconfigured:
        _MEMBER_OK[user_id] = time.monotonic() + MEMBER_CACHE_TTL
    return True, [], api_error, unconfigured
