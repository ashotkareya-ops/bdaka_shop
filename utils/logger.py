import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_BOT_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")
_DB_PASSWORD_RE = re.compile(r"(://[^:/@\s]+:)[^@\s]+@")


class RedactingFormatter(logging.Formatter):
    """Mask credentials that could leak through exception messages or tracebacks."""

    def __init__(self, *args, secrets: list[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._secrets = sorted({s for s in (secrets or []) if s and len(s) >= 8}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        text = _BOT_TOKEN_RE.sub("***", text)
        return _DB_PASSWORD_RE.sub(r"\1***@", text)

    def format(self, record: logging.LogRecord) -> str:
        return self.redact(super().format(record))


def _configured_secrets() -> list[str]:
    from config.settings import settings
    return [settings.bot_token, settings.platega_secret, settings.crypto_pay_token,
            settings.database_url, settings.platega_merchant_id,
            settings.sandromania_api_key, settings.sandromania_api_secret,
            settings.api_secret_encryption_key]


def setup_logging():
    Path("logs").mkdir(exist_ok=True)
    formatter = RedactingFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                                   secrets=_configured_secrets())
    console = logging.StreamHandler()
    # 5 MB x 3 files: the old unbounded log file would eventually fill the disk.
    file_handler = RotatingFileHandler("logs/bot.log", maxBytes=5 * 1024 * 1024, backupCount=3,
                                       encoding="utf-8")
    for handler in (console, file_handler):
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[console, file_handler], force=True)
    # Every outgoing request was logged at INFO (noise + URLs with identifiers).
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
