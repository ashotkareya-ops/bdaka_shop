from datetime import datetime, timezone


def utcnow() -> datetime:
    """Naive UTC "now" (the database columns are timezone-naive). Replacement for datetime.utcnow()."""
    return datetime.now(timezone.utc).replace(tzinfo=None)
