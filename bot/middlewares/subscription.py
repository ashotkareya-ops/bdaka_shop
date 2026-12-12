from aiogram import BaseMiddleware
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery
from config.settings import settings
from services.subscriptions import required_targets, check_required_subscriptions


class SubscriptionMiddleware(BaseMiddleware):
    """Block every buyer update unless the user belongs to both required chats."""
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not user or user.id in settings.admins:
            return await handler(event, data)

        if isinstance(event, CallbackQuery) and (event.data or "").startswith("subscription:"):
            return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").startswith("/start"):
            return await handler(event, data)

        session = data.get("session")
        if session is None:
            return await handler(event, data)

        ok, missing, api_error, unconfigured = await check_required_subscriptions(
            event.bot, session, user.id
        )
        if ok:
            return await handler(event, data)

        targets = await required_targets(session)
        buttons = []
        for title, _, url in targets:
            if url:
                buttons.append([InlineKeyboardButton(text=f"Подписаться: {title}", url=url)])
        buttons.append([InlineKeyboardButton(text="🔄 Проверить подписку", callback_data="subscription:check")])
        markup = InlineKeyboardMarkup(inline_keyboard=buttons)

        if unconfigured:
            text = ("⚠️ Обязательные подписки ещё не настроены администратором. "
                    "Пожалуйста, попробуйте позже.")
        elif api_error:
            text = ("⚠️ Не удалось проверить подписки Telegram. Бот временно заблокировал действия, "
                    "чтобы не пропустить обязательную проверку. Попробуйте позже.")
        else:
            missing_text = " и ".join(missing)
            text = (f"🔒 Для использования BDAKA SHOP необходимо быть подписанным на "
                    f"новости магазина и состоять в чате магазина.\n\nНе выполнено: {missing_text}.\n"
                    "Подпишитесь/вступите и нажмите «Проверить подписку».")

        if isinstance(event, CallbackQuery):
            await event.answer("Сначала выполните обязательные подписки.", show_alert=True)
            if event.message:
                await event.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        elif isinstance(event, Message):
            await event.answer(text, reply_markup=markup, disable_web_page_preview=True)
        return None
