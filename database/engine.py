from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from config.settings import COMMUNITY_SETTINGS, settings
from database.base import Base


def normalize_database_url(url: str) -> str:
    """Accept a plain Neon/Postgres connection string and make it asyncpg-compatible."""
    url = (url or "").strip()
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+asyncpg://" + url[len(prefix):]
            break
    if not url.startswith("postgresql+asyncpg://"):
        return url
    parts = urlsplit(url)
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":          # asyncpg uses "ssl"
            key = "ssl"
        elif key == "channel_binding":  # not supported by asyncpg
            continue
        query.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


_DATABASE_URL = normalize_database_url(settings.database_url)
_engine_kwargs = {"echo": False, "pool_pre_ping": True, "hide_parameters": True}
if _DATABASE_URL.startswith("postgresql"):
    # Neon closes idle connections; recycle before that happens.
    _engine_kwargs.update(pool_size=5, max_overflow=5, pool_recycle=1800)

engine = create_async_engine(_DATABASE_URL, **_engine_kwargs)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def _migrate_existing_installation(sync_conn) -> None:
    """Lightweight additive migration (create_all() never alters tables that already exist).

    Every step runs once. The old version re-ran "markup 30 -> 0" on EVERY start, which silently
    erased a 30% markup an admin had chosen on purpose and made products sell at cost.
    """
    from sqlalchemy import case, inspect, update
    from database.models.shop_setting import ShopSetting

    # Only existing routing keys are migrated. Never touch support or purchased goods.
    destination = case(COMMUNITY_SETTINGS, value=ShopSetting.key, else_=ShopSetting.value)
    sync_conn.execute(
        update(ShopSetting)
        .where(ShopSetting.key.in_(tuple(COMMUNITY_SETTINGS)), ShopSetting.value != destination)
        .values(value=destination)
    )

    inspector = inspect(sync_conn)
    order_columns = {column["name"] for column in inspector.get_columns("orders")}
    if "quantity" not in order_columns:
        # Existing orders predate multiple-key delivery. Each represented one unit.
        sync_conn.exec_driver_sql("ALTER TABLE orders ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")

    columns = {column["name"] for column in inspector.get_columns("products")}
    # Older installs and other clients may still insert rows without these columns.
    for name, definition in (
        ("catalog_position", "INTEGER NULL"),
        ("category_locked", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("activation_prompt", "TEXT NULL"),
        ("activation_quantity", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("activation_stars_only", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ):
        if name not in columns:
            sync_conn.exec_driver_sql(f"ALTER TABLE products ADD COLUMN {name} {definition}")
    for name, definition in (
        ("recipient_username", "VARCHAR(32) NULL"),
        ("activation_title", "VARCHAR(180) NULL"),
        ("activation_by", "BIGINT NULL"),
    ):
        if name not in order_columns:
            sync_conn.exec_driver_sql(f"ALTER TABLE orders ADD COLUMN {name} {definition}")
    first_upgrade = "manual_price" not in columns
    if first_upgrade:
        sync_conn.exec_driver_sql("ALTER TABLE products ADD COLUMN manual_price FLOAT NULL")
    done = sync_conn.exec_driver_sql(
        "SELECT 1 FROM shop_settings WHERE key = 'migration_markup_default_zero'"
    ).first()
    if done is None:
        if first_upgrade:
            # The implicit 30% default was removed; keep explicit non-30 markups untouched.
            sync_conn.exec_driver_sql(
                "UPDATE products SET markup_percent = 0 WHERE markup_percent = 30 AND manual_price IS NULL"
            )
        sync_conn.exec_driver_sql(
            "INSERT INTO shop_settings (key, value) VALUES ('migration_markup_default_zero', 'done')"
        )


async def init_db():
    import database.models  # noqa
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_existing_installation)
        from database.delivery_upgrade import upgrade
        await conn.run_sync(upgrade)
    from services.team import reload_team
    async with SessionLocal() as session:
        await reload_team(session)


async def close_db():
    await engine.dispose()
