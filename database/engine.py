from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from config.settings import settings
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
_engine_kwargs = {"echo": False, "pool_pre_ping": True}
if _DATABASE_URL.startswith("postgresql"):
    # Neon closes idle connections; recycle before that happens.
    _engine_kwargs.update(pool_size=5, max_overflow=5, pool_recycle=1800)

engine = create_async_engine(_DATABASE_URL, **_engine_kwargs)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db():
    import database.models  # noqa
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # Lightweight additive migration for existing installations.
        # create_all() does not add columns to tables that already exist.
        def migrate(sync_conn):
            from sqlalchemy import inspect
            columns = {column["name"] for column in inspect(sync_conn).get_columns("products")}
            if "manual_price" not in columns:
                sync_conn.exec_driver_sql("ALTER TABLE products ADD COLUMN manual_price FLOAT NULL")
            # Remove the old implicit 30% default from existing products.
            # Explicit custom markup values other than 30% are preserved.
            sync_conn.exec_driver_sql(
                "UPDATE products SET markup_percent = 0 WHERE markup_percent = 30 AND manual_price IS NULL"
            )
        await conn.run_sync(migrate)


async def close_db():
    await engine.dispose()
