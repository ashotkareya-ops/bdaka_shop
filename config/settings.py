from functools import lru_cache
from pathlib import Path
from typing import ClassVar

from pydantic import Field, PrivateAttr
from pydantic_settings import BaseSettings, SettingsConfigDict


# One forum. Use the same IDs for public links, membership and purchase delivery.
# Do not read obsolete channel settings from a local .env or hosting environment.
FORUM_CHAT = "@bdaka_chat"
FORUM_URL = f"https://t.me/{FORUM_CHAT[1:]}"
REVIEWS_THREAD_ID = 21
NEWS_THREAD_ID = 30
REVIEWS_URL = f"{FORUM_URL}/{REVIEWS_THREAD_ID}"
NEWS_URL = f"{FORUM_URL}/{NEWS_THREAD_ID}"
COMMUNITY_SETTINGS = {
    "shop_chat_url": FORUM_URL,
    "shop_reviews_url": REVIEWS_URL,
    "shop_news_url": NEWS_URL,
    "required_chat_url": FORUM_URL,
    "required_chat_id": FORUM_CHAT,
    "required_channel_url": "",
    "required_channel_id": "",
}


class Settings(BaseSettings):
    bot_token: str = Field(alias="BOT_TOKEN")
    admin_ids: str = ""
    database_url: str = Field(alias="DATABASE_URL")
    currency: str = "RUB"
    shop_reviews_url: ClassVar[str] = REVIEWS_URL
    shop_news_url: ClassVar[str] = NEWS_URL
    shop_chat_url: ClassVar[str] = FORUM_URL
    shop_support_url: str = ""

    sandromania_base_url: str = "https://api.sandromania.shop"
    sandromania_api_key: str = ""
    sandromania_api_secret: str = ""
    supplier_low_balance_rub: float = Field(default=500.0, alias="SUPPLIER_LOW_BALANCE_RUB")
    api_secret_encryption_key: str = Field(default="", alias="API_SECRET_ENCRYPTION_KEY")
    api_public_url: str = Field(default="", alias="API_PUBLIC_URL")
    sandromania_poll_attempts: int = 8
    sandromania_poll_interval: float = 2.0
    # False keeps newly imported items hidden until an administrator enables them.
    supplier_auto_publish: bool = Field(default=True, alias="SUPPLIER_AUTO_PUBLISH")
    supplier_sync_interval_seconds: int = Field(default=14400, ge=60, alias="SUPPLIER_SYNC_INTERVAL_SECONDS")

    platega_base_url: str = "https://api.payplatform.cc"
    platega_merchant_id: str = ""
    platega_secret: str = ""
    platega_return_url: str = "https://t.me/bdakastore_bot"
    platega_failed_url: str = "https://t.me/bdakastore_bot"
    platega_webhook_host: str = "0.0.0.0"
    platega_webhook_port: int = 80
    platega_webhook_path: str = "/api/payments/platega/webhook"
    # Re-ask Platega's API before trusting a CONFIRMED callback (defence if the shared secret ever leaks).
    platega_verify_callback: bool = Field(default=True, alias="PLATEGA_VERIFY_CALLBACK")
    # How often unfinished Platega/Crypto Pay payments are re-checked via API.
    # This is the safety net for lost or unreachable webhooks.
    payment_poll_interval: float = Field(default=20.0, alias="PAYMENT_POLL_INTERVAL")
    partner_worker_poll_interval: float = Field(default=10.0, alias="PARTNER_WORKER_POLL_INTERVAL")
    # While no partner orders arrive, check this rarely (seconds). Each check wakes a serverless DB
    # for ~5 minutes, so a long interval = big savings. After an order it polls fast for 10 minutes.
    partner_worker_idle_interval: float = Field(default=1800.0, alias="PARTNER_WORKER_IDLE_INTERVAL")
    # Set to false if you do not use the partner API: the worker polls the database and keeps Neon awake.
    partner_worker_enabled: bool = Field(default=True, alias="PARTNER_WORKER_ENABLED")
    # Safety-net scan for "paid but never fulfilled" orders (startup + this interval, seconds).
    stuck_orders_check_interval: float = Field(default=21600.0, alias="STUCK_ORDERS_CHECK_INTERVAL")

    # Crypto Pay (Crypto Bot): https://help.crypt.bot/crypto-pay-api
    crypto_pay_token: str = Field(default="", alias="CRYPTO_PAY_TOKEN")
    crypto_pay_testnet: bool = Field(default=False, alias="CRYPTO_PAY_TESTNET")
    # Comma-separated list, e.g. "USDT,TON,BTC". Empty = every asset enabled in your Crypto Pay app.
    crypto_pay_accepted_assets: str = Field(default="USDT,TON", alias="CRYPTO_PAY_ACCEPTED_ASSETS")
    crypto_pay_expires_in: int = Field(default=3600, alias="CRYPTO_PAY_EXPIRES_IN")
    crypto_pay_webhook_path: str = Field(
        default="/api/payments/cryptobot/webhook", alias="CRYPTO_PAY_WEBHOOK_PATH"
    )
    # Run the local aiohttp server (webhooks + /health). Not required for Crypto Pay: polling works without it.
    webhook_server_enabled: bool = Field(default=False, alias="WEBHOOK_SERVER_ENABLED")

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent.parent / ".env",
        extra="ignore",
        populate_by_name=True,
    )

    _shop_admins: frozenset[int] = PrivateAttr(default_factory=frozenset)

    def set_shop_admins(self, ids: frozenset[int]) -> None:
        self._shop_admins = frozenset(ids)

    @property
    def admins(self) -> set[int]:
        return self.owner_ids | self._shop_admins

    @property
    def owner_ids(self) -> set[int]:
        return {
            int(x.strip())
            for x in self.admin_ids.split(",")
            if x.strip().isdigit()
        }

    @property
    def platega_enabled(self) -> bool:
        return bool(self.platega_merchant_id and self.platega_secret)

    @property
    def crypto_pay_enabled(self) -> bool:
        return bool(self.crypto_pay_token)

    @property
    def crypto_accepted_assets(self) -> list[str]:
        return [a.strip().upper() for a in self.crypto_pay_accepted_assets.split(",") if a.strip()]

    @property
    def sandromania_enabled(self) -> bool:
        return bool(
            self.sandromania_api_key and self.sandromania_api_secret
        )


@lru_cache
def get_settings():
    return Settings()


settings = get_settings()
