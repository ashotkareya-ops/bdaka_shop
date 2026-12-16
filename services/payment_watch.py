"""In-memory list of unfinished provider payments.

Why it exists: polling the database every few seconds keeps a serverless Postgres (Neon)
awake 24/7 and burns the monthly compute allowance. Instead the bot remembers, in RAM,
which invoices it created; the poller asks the *payment provider's API* about them (no
database involved) and only touches the database when a payment actually changes state.
"""
import time

DEFAULT_TTL = 3 * 3600  # keep checking an invoice for 3 hours; the webhook is the primary path

_WATCH: dict[str, tuple[str, float]] = {}   # external_id -> (provider, deadline)


def watch(provider: str, external_id: str | None, ttl: float = DEFAULT_TTL) -> None:
    if external_id:
        _WATCH[str(external_id)] = (provider, time.monotonic() + ttl)


def unwatch(external_id: str | None) -> None:
    if external_id:
        _WATCH.pop(str(external_id), None)


def items() -> list[tuple[str, str]]:
    """[(provider, external_id)] of everything still worth checking; expired ones are dropped."""
    now = time.monotonic()
    for key in [k for k, (_, deadline) in _WATCH.items() if deadline < now]:
        _WATCH.pop(key, None)
    return [(provider, ext) for ext, (provider, _) in _WATCH.items()]


def clear() -> None:
    _WATCH.clear()
