import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import ErrorEvent

log = logging.getLogger(__name__)


async def on_error(event: ErrorEvent) -> bool:
    """Never leave a button spinning: log the failure and tell the user something useful."""
    exc = event.exception
    if isinstance(exc, TelegramForbiddenError):
        return True  # user blocked the bot
    if isinstance(exc, TelegramBadRequest) and any(
        s in str(exc) for s in ("query is too old", "message is not modified", "message to delete not found",
                                "message can't be deleted", "message to edit not found")
    ):
        return True  # harmless, stale button
    log.exception("Unhandled error while processing update", exc_info=exc)
    update = event.update
    try:
        if update.callback_query:
            await update.callback_query.answer("Что-то пошло не так. Попробуйте ещё раз или нажмите /start.",
                                               show_alert=True)
        elif update.message:
            await update.message.answer("Что-то пошло не так. Попробуйте ещё раз или нажмите /start.")
    except Exception:
        pass
    return True
