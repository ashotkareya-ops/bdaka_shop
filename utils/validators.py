import re

_AMOUNT_NOISE = re.compile(r"[\s,\u00a0]|руб\.?|рублей|р\.?|₽", re.IGNORECASE)


def valid_amount(value: float) -> bool:
    return 0 < value < 10_000_000


def parse_amount(text: str | None) -> int | None:
    """Parse a whole-ruble amount typed by a user: "750", "750 ₽", "1 000 руб." -> int.

    Returns None when the text is not a plain positive integer.
    """
    raw = _AMOUNT_NOISE.sub("", (text or "").strip().lower())
    return int(raw) if raw.isdigit() and int(raw) > 0 else None
