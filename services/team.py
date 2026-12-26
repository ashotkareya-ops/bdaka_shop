"""One polling process. The roster is loaded once and refreshed on owner actions."""
import asyncio
import secrets

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from config.settings import settings
from database.models import DeliveryIssue, Order, ShopAdmin

_lock = asyncio.Lock()


def current_bot():
    return int(settings.bot_token.split(":", 1)[0])


async def reload_team(session):
    ids = await session.scalars(select(ShopAdmin.telegram_id).where(ShopAdmin.bot_id == current_bot()))
    settings.set_shop_admins(frozenset(ids))


async def lookup(session, uid):
    return await session.get(ShopAdmin, (current_bot(), uid), populate_existing=True)


async def change(session, owner, uid, *, grant, label="", expected=None):
    """No Telegram calls under the transaction. Owners cannot be changed from Telegram."""
    if owner not in settings.owner_ids or uid in settings.owner_ids:
        raise PermissionError("Изменять права владельца нельзя.")
    if type(uid) is not int or not 0 < uid < 2**52 or uid == current_bot():
        raise ValueError("Неверный Telegram ID.")
    async with _lock:
        bot_id = current_bot()
        row = await session.get(ShopAdmin, (bot_id, uid), populate_existing=True, with_for_update=True)
        if grant:
            if row:
                raise ValueError("Этот пользователь уже администратор.")
            session.add(ShopAdmin(bot_id=bot_id, telegram_id=uid, granted_by=owner,
                                  display_name=label[:160], version=secrets.token_hex(12)))
        else:
            if not row or row.version != expected:
                raise ValueError("Список изменился. Открой его заново.")
            # Only open assignments are returned. Keep the history of completed work.
            await session.execute(update(Order).where(Order.activation_by == uid,
                Order.recipient_username.is_not(None), Order.status == "PROCESSING").values(activation_by=None))
            await session.execute(update(DeliveryIssue).where(DeliveryIssue.owner == uid,
                DeliveryIssue.state == "OPEN").values(owner=None))
            await session.delete(row)
        try:
            await session.flush()
            roster = frozenset(await session.scalars(select(ShopAdmin.telegram_id).where(ShopAdmin.bot_id == bot_id)))
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ValueError("Список изменился. Открой его заново.") from exc
        settings.set_shop_admins(roster)
