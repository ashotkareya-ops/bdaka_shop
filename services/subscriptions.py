import logging
import re
from urllib.parse import urlparse

from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from services.shop_settings import get_shop_setting

log = logging.getLogger(__name__)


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


async def check_required_subscriptions(bot, session, user_id: int):
    """Return (all_joined, missing_titles, api_error, unconfigured)."""
    targets = await required_targets(session)
    missing = []
    unconfigured = False

    for title, chat_id, _ in targets:
        if not chat_id:
            missing.append(title)
            unconfigured = True
            continue
        try:
            member = await bot.get_chat_member(chat_id, user_id)
        except TelegramAPIError:
            log.exception("Subscription check failed: user=%s target=%s", user_id, chat_id)
            return False, missing, True, unconfigured
        if not _is_member(member):
            missing.append(title)

    return not missing, missing, False, unconfigured
