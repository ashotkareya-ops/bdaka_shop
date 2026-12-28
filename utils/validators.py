import re

_AMOUNT_NOISE = re.compile(r"[\s,\u00a0]|руб\.?|рублей|р\.?|₽", re.IGNORECASE)


def parse_amount(text: str | None) -> int | None:
    """Parse a whole-ruble amount typed by a user: "750", "750 ₽", "1 000 руб." -> int.

    Returns None when the text is not a plain positive integer.
    """
    raw = _AMOUNT_NOISE.sub("", (text or "").strip().lower())
    if not raw.isdecimal() or len(raw) > 16:
        return None
    return int(raw) or None
