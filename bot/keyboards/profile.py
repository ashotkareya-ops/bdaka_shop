from aiogram.utils.keyboard import InlineKeyboardBuilder
from services.shop_settings import get_shop_setting


async def profile_keyboard(session):
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Пополнить баланс", callback_data="balance:topup")
    kb.button(text="📦 Мои покупки", callback_data="profile:purchases")
    kb.button(text="💸 История операций", callback_data="profile:transactions")
    kb.button(text="🔔 Настройки рассылок", callback_data="mailpref:menu")
    kb.button(text="🤝 Партнёрам / API", callback_data="partner:api")
    kb.button(text="🔐 Политика конфиденциальности", callback_data="profile:privacy")
    kb.button(text="📄 Пользовательское соглашение", callback_data="profile:agreement")

    links = [
        ("shop_reviews_url", "⭐ Отзывы и логи"),
        ("shop_news_url", "📢 Новости магазина"),
        ("shop_chat_url", "💬 Чат магазина"),
        ("shop_support_url", "🎧 Поддержка"),
    ]
    for key, title in links:
        url = (await get_shop_setting(session, key) or "").strip()
        if url:
            kb.button(text=title, url=url)

    kb.button(text="🏠 Вернуться в главное меню", callback_data="menu:home")
    kb.adjust(1)
    return kb.as_markup()
