from aiogram import BaseMiddleware
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery
from config.settings import settings
from bot.utils.section_media import from_mailing
from services.subscriptions import required_targets, check_required_subscriptions


class SubscriptionMiddleware(BaseMiddleware):
    """Block buyer actions unless they remain members of both required chats."""
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not user or user.id in settings.admins:
            return await handler(event, data)

        if isinstance(event, CallbackQuery) and (event.data or "").startswith(("subscription:", "mailpref:")):
            return await handler(event, data)
        if isinstance(event, Message):
            # A paid Telegram Stars order must be fulfilled even if the buyer has just left the channel.
            if (event.text or "").partition(" ")[0].partition("@")[0] in ("/unsubscribe","/subscribe","/notifications"):
                return await handler(event, data)
            if event.successful_payment is not None:
                return await handler(event, data)
            if (event.text or "").startswith(("/start", "/paysupport")) or (event.text or "").strip() == "/myid":
                return await handler(event, data)
            # The bot may sit in the shop group (for /set_required_chat): never answer group traffic.
            if event.chat.type != "private":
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
        missing_set = set(missing) if missing else {title for title, _, _ in targets}
        buttons = [
            [InlineKeyboardButton(text=f"Подписаться: {title}", url=url)]
            for title, _, url in targets if title in missing_set and url
        ]
        buttons.append([InlineKeyboardButton(text="🔄 Проверить подписку", callback_data="subscription:check")])
        markup = InlineKeyboardMarkup(inline_keyboard=buttons)
        text = (
            "👋 Добро пожаловать в <b>BDAKA SHOP</b>!\n\n"
            "Чтобы пользоваться ботом, подпишитесь на новости магазина и вступите в чат магазина."
        )

        if isinstance(event, CallbackQuery):
            await event.answer()
            if event.message and from_mailing(event.message):
                await event.message.answer(text, reply_markup=markup)
            elif event.message:
                try:
                    if getattr(event.message, "photo", None):
                        await event.message.edit_caption(caption=text, reply_markup=markup)
                    else:
                        await event.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
                except Exception:
                    # Do not spam duplicate prompts when an old message cannot be edited.
                    pass
        elif isinstance(event, Message):
            await event.answer(text, reply_markup=markup, disable_web_page_preview=True)
        return None
