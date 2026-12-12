import time

from utils.ttl import TTLSet
from utils.validators import parse_amount


def test_parse_amount_accepts_human_input():
    assert parse_amount("750") == 750
    assert parse_amount("1 000") == 1000          # used to be rejected (broken regex)
    assert parse_amount("1,000 руб.") == 1000
    assert parse_amount("  750 ₽ ") == 750
    assert parse_amount("500р") == 500


def test_parse_amount_rejects_garbage():
    for bad in ("", None, "abc", "0", "-5", "12.5", "1e3", "стоп"):
        assert parse_amount(bad) is None


def test_ttl_set_expires():
    s = TTLSet(ttl_seconds=0.05)
    s.add(1)
    assert 1 in s
    time.sleep(0.08)
    assert 1 not in s
    s.add(2)
    s.discard(2)
    assert 2 not in s
