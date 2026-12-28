from aiogram.utils.keyboard import InlineKeyboardBuilder


def admin_keyboard(*, owner=False):
    kb = InlineKeyboardBuilder()
    kb.button(text="📁 Управление категориями", callback_data="admin:categories")
    kb.button(text="📦 Управление товарами", callback_data="admin:products")
    kb.button(text="🚨 Проблемы выдачи", callback_data="issue:list:0")
    kb.button(text="⭐ Оплаченные активации", callback_data="activate:list:0")
    kb.button(text="📢 Публикации покупок", callback_data="notices:list:0")
    kb.button(text="🎁 Акции", callback_data="pr:home")
    kb.button(text="💰 Управление ценами", callback_data="admin:prices")
    kb.button(text="💱 Курс USD/RUB", callback_data="admin:fx_rate")
    kb.button(text="🔗 Ссылки профиля", callback_data="admin:profile_links")
    kb.button(text="📦 Последние заказы", callback_data="admin:orders")
    kb.button(text="📝 Описания товаров", callback_data="admin:descriptions")
    if owner:
        kb.button(text="📣 Рассылки", callback_data="bc:home")
        kb.button(text="👥 Администраторы", callback_data="team:list:0")
    kb.button(text="📚 Команды администратора", callback_data="admin:commands")
    kb.adjust(1)
    return kb.as_markup()
