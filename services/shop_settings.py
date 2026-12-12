from sqlalchemy import select
from database.models.shop_setting import ShopSetting
from config.settings import settings

DEFAULTS = {
    "required_channel_id": "@bdaka_store",
    "required_channel_url": settings.shop_news_url,
    "required_chat_id": "",
    "required_chat_url": settings.shop_chat_url,
    "shop_news_url": settings.shop_news_url,
    "shop_chat_url": settings.shop_chat_url,
    "shop_support_url": settings.shop_support_url,
    "shop_reviews_url": settings.shop_reviews_url,
}

async def get_shop_setting(session, key: str) -> str:
    value = await session.scalar(select(ShopSetting.value).where(ShopSetting.key == key))
    return value if value is not None else DEFAULTS.get(key, "")

async def set_shop_setting(session, key: str, value: str) -> None:
    setting = await session.get(ShopSetting, key)
    if setting:
        setting.value = value
    else:
        session.add(ShopSetting(key=key, value=value))
    await session.commit()
