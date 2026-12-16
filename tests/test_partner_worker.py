from services.partner_order_worker import next_sleep


def test_idle_is_slow_and_busy_is_fast():
    assert next_sleep(now=1000, active_until=900, poll_interval=10, idle_interval=1800) == 1800
    assert next_sleep(now=1000, active_until=1500, poll_interval=10, idle_interval=1800) == 10


def test_idle_interval_never_faster_than_poll_interval():
    assert next_sleep(now=1000, active_until=0, poll_interval=10, idle_interval=1) == 10
