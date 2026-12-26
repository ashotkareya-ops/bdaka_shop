import logging
from aiogram.types import (
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
)

BUYER_COMMANDS = [
    BotCommand(command="start", description="Открыть главное меню магазина"),
    BotCommand(command="catalog", description="Открыть каталог товаров"),
    BotCommand(command="profile", description="Мой профиль и баланс"),
    BotCommand(command="balance", description="Пополнить баланс"),
    BotCommand(command="purchases", description="Мои покупки и заказы"),
    BotCommand(command="transactions", description="История операций"),
    BotCommand(command="links", description="Полезные ссылки и поддержка"),
    BotCommand(command="paysupport", description="Помощь с оплатой"),
    BotCommand(command="cancel", description="Отменить текущее действие"),
    BotCommand(command="help", description="Список команд покупателя"),
]

ADMIN_COMMANDS = BUYER_COMMANDS + [
    BotCommand(command="admin", description="Панель администратора"),
    BotCommand(command="adminhelp", description="Все команды администратора"),
    BotCommand(command="categories", description="Управление категориями"),
    BotCommand(command="deletecategory", description="Удалить пустую категорию"),
    BotCommand(command="products", description="Список товаров и их ID"),
    BotCommand(command="addcategory", description="Создать категорию"),
    BotCommand(command="addproduct", description="Добавить товар"),
    BotCommand(command="addkey", description="Добавить CDK на склад"),
    BotCommand(command="credit", description="Начислить баланс пользователю"),
    BotCommand(command="orders", description="Последние заказы"),
    BotCommand(command="linksupplier", description="Связать товар с поставщиком"),
    BotCommand(command="supplierbalance", description="Баланс Sandromania"),
    BotCommand(command="supplierproducts", description="Информация о каталоге поставщика"),
    BotCommand(command="syncsupplier", description="Синхронизировать каталог"),
    BotCommand(command="setprice", description="Установить розничную цену"),
    BotCommand(command="setmarkup", description="Установить наценку поставщика"),
    BotCommand(command="stuck", description="Оплачено, но не выдано"),
    BotCommand(command="checkpay", description="Перепроверить оплату заказа"),
    BotCommand(command="resend", description="Повторно отправить данные заказа"),
]

async def configure_admin_menu(bot, uid: int, active: bool) -> bool:
    try:
        scope = BotCommandScopeChat(chat_id=uid)
        if active:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=scope)
        else:
            await bot.delete_my_commands(scope=scope)
        return True
    except Exception as exc:
        # A former admin who blocked the bot must not prevent startup or revocation.
        logging.getLogger(__name__).warning("Telegram menu update failed (%s)", type(exc).__name__)
        return False


async def register_bot_commands(bot, admin_ids: set[int]):
    await bot.set_my_commands(BUYER_COMMANDS, scope=BotCommandScopeDefault())
    for admin_id in sorted(admin_ids):
        await configure_admin_menu(bot, admin_id, True)
