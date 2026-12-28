import logging
import time

from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from config.settings import FORUM_CHAT, FORUM_URL, settings

log = logging.getLogger(__name__)

# Avoid checking on every tap. The check button and /start force a new lookup.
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


async def required_targets(session):
    """Topics share the group's membership. Never ask users to join twice."""
    return [("💬 Чат магазина", FORUM_CHAT, FORUM_URL)]


def _is_member(member) -> bool:
    if member.status in {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
        return True
    return bool(getattr(member, "is_member", False))


async def check_required_subscriptions(bot, session, user_id: int, use_cache: bool = True):
    """Keep the original four-value API and fail-open behaviour on Telegram outages."""
    if use_cache and _MEMBER_OK.get(user_id, 0.0) > time.monotonic():
        return True, [], False, False

    (title, chat_id, _), = await required_targets(session)
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError as exc:
        forget_member(user_id)
        log.warning("Membership check failed for %s (%s)", chat_id, type(exc).__name__)
        await _alert_admins_once(
            bot, f"api:{chat_id}",
            f"⚠️ Не удаётся проверить участие в {chat_id}. "
            "Пользователей пропускаю без проверки. Проверь права администратора у бота в группе.")
        return True, [], True, False
    if not _is_member(member):
        forget_member(user_id)
        return False, [title], False, False
    now = time.monotonic()
    _MEMBER_OK.pop(user_id, None)
    while _MEMBER_OK:
        oldest = next(iter(_MEMBER_OK))
        if _MEMBER_OK[oldest] > now and len(_MEMBER_OK) < 10000:
            break
        _MEMBER_OK.pop(oldest)
    _MEMBER_OK[user_id] = now + MEMBER_CACHE_TTL
    return True, [], False, False
