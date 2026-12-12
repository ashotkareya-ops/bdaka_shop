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


def normalize_telegram_url(value: str) -> str:
    """Accept @username, username or a Telegram URL and return a t.me URL."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("@"):
        value = value[1:]
    if value.startswith("t.me/"):
        value = "https://" + value
    if value.startswith("https://t.me/"):
        return value.rstrip("/")
    if value.startswith("https://telegram.me/"):
        return "https://t.me/" + value.split("telegram.me/", 1)[1].rstrip("/")
    if value and all(ch.isalnum() or ch == "_" for ch in value) and len(value) <= 64:
        return f"https://t.me/{value}"
    raise ValueError("Укажи @username или ссылку https://t.me/username")


def support_username(url: str) -> str:
    """Return a readable @username for public Telegram links."""
    value = (url or "").strip().rstrip("/")
    if value.startswith("https://t.me/"):
        tail = value.split("https://t.me/", 1)[1]
        if tail and not tail.startswith(("+", "joinchat/")) and "/" not in tail:
            return "@" + tail
    return value
