import logging
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from services.shop_settings import get_shop_setting

log = logging.getLogger(__name__)


def _is_member(member) -> bool:
    if member.status in {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
        return True
    return bool(getattr(member, "is_member", False))


async def required_targets(session):
    """Return configured mandatory subscriptions; empty IDs are not silently accepted."""
    channel_id = (await get_shop_setting(session, "required_channel_id") or "").strip()
    channel_url = (await get_shop_setting(session, "required_channel_url") or "").strip()
    chat_id = (await get_shop_setting(session, "required_chat_id") or "").strip()
    chat_url = (await get_shop_setting(session, "required_chat_url") or "").strip()
    targets = []
    if channel_id:
        targets.append(("📢 Новости магазина", channel_id, channel_url))
    if chat_id:
        targets.append(("💬 Чат магазина", chat_id, chat_url))
    return targets


async def check_required_subscriptions(bot, session, user_id: int):
    """Return (all_joined, missing_titles, api_error, unconfigured)."""
    targets = await required_targets(session)
    if len(targets) < 2:
        return False, [x[0] for x in targets], False, True
    missing = []
    for title, chat_id, _ in targets:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
        except TelegramAPIError:
            log.exception("Subscription check failed: user=%s target=%s", user_id, chat_id)
            return False, missing, True, False
        if not _is_member(member):
            missing.append(title)
    return not missing, missing, False, False
