from aiogram.utils.keyboard import InlineKeyboardBuilder

def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="🛍 Каталог", callback_data="menu:catalog")
    kb.button(text="👤 Профиль", callback_data="menu:profile")
    kb.button(text="🔗 Полезные ссылки", callback_data="menu:links")
    kb.button(text="🤝 Партнёрам / API", callback_data="partner:api")
    kb.adjust(2, 1, 1)
    return kb.as_markup()
