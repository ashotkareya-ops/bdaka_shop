import re
import time

from sqlalchemy import select

from config.settings import COMMUNITY_SETTINGS, settings
from database.models.shop_setting import ShopSetting

DEFAULTS = {"shop_support_url": settings.shop_support_url}

# Only editable settings need database reads.
_CACHE_TTL = 30.0
_CACHE: dict[str, tuple[float, str | None]] = {}


def clear_cache() -> None:
    _CACHE.clear()


async def get_shop_setting(session, key: str) -> str:
    if key in COMMUNITY_SETTINGS:
        return COMMUNITY_SETTINGS[key]
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached and cached[0] > now:
        value = cached[1]
    elif key in DEFAULTS:
        # Only load the small fixed set of public settings, never arbitrary keys.
        missing = [k for k in DEFAULTS if _CACHE.get(k, (0.0, None))[0] <= now]
        rows = await session.execute(
            select(ShopSetting.key, ShopSetting.value).where(ShopSetting.key.in_(missing))
        )
        values = dict(rows.all())
        for name in missing:
            # Do not clobber a more recent administrative edit while awaiting SQL.
            if _CACHE.get(name, (0.0, None))[0] <= now:
                _CACHE[name] = (now + _CACHE_TTL, values.get(name))
        value = _CACHE[key][1]
    else:
        value = await session.scalar(select(ShopSetting.value).where(ShopSetting.key == key))
        _CACHE[key] = (now + _CACHE_TTL, value)
    return value if value is not None else DEFAULTS.get(key, "")


async def set_shop_setting(session, key: str, value: str) -> None:
    if key in COMMUNITY_SETTINGS:
        raise ValueError("Ссылки на чат и его темы заданы в config/settings.py.")
    setting = await session.get(ShopSetting, key)
    if setting:
        setting.value = value
    else:
        session.add(ShopSetting(key=key, value=value))
    await session.commit()
    _CACHE[key] = (time.monotonic() + _CACHE_TTL, value)


_TG_URL_RE = re.compile(r"https://t\.me/[A-Za-z0-9_+/\-]{2,128}")


def normalize_telegram_url(value: str) -> str:
    """Accept @username, username or a Telegram URL and return a clean t.me URL."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("@"):
        value = value[1:]
    if value.startswith("t.me/"):
        value = "https://" + value
    if value.startswith("https://telegram.me/"):
        value = "https://t.me/" + value.split("telegram.me/", 1)[1]
    if value.startswith("https://t.me/"):
        value = value.rstrip("/")
        # Only safe characters: the link is placed into buttons and HTML messages.
        if _TG_URL_RE.fullmatch(value):
            return value
    elif value and all(ch.isalnum() or ch == "_" for ch in value) and len(value) <= 64:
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
