"""Tests for macdev.schedule."""

from datetime import datetime

import pytest

from macdev.schedule import parse_cron


@pytest.mark.parametrize(
    ("expression", "intervals"),
    [
        ("*/15 * * * *", [{"Minute": m} for m in (0, 15, 30, 45)]),
        ("17 3 * * *", [{"Hour": 3, "Minute": 17}]),
        ("0 9-11 * * mon", [{"Weekday": 1, "Hour": h, "Minute": 0} for h in (9, 10, 11)]),
        ("0 0 * * 7", [{"Weekday": 0, "Hour": 0, "Minute": 0}]),
        ("* 9 * * *", [{"Hour": 9}]),
        ("@monthly", [{"Day": 1, "Hour": 0, "Minute": 0}]),
        ("5/20 * * * *", [{"Minute": m} for m in (5, 25, 45)]),
        # cron runs when either day field matches, so they must not share an entry.
        ("0 0 13 * 5", [{"Day": 13, "Hour": 0, "Minute": 0}, {"Weekday": 5, "Hour": 0, "Minute": 0}]),
    ],
)
def test_calendar_intervals(expression, intervals):
    assert parse_cron(expression).calendar_intervals() == intervals


def test_every_minute_never_produces_an_empty_entry():
    assert parse_cron("* * * * *").calendar_intervals() == [{"Minute": m} for m in range(60)]
    assert all(parse_cron("* * * 2 *").calendar_intervals())


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("*/15 * * * *", datetime(2026, 12, 30, 10, 15)),
        ("0 10 * * *", datetime(2026, 12, 31, 10, 0)),  # 10:00 today is not later than now
        ("0 0 * * 0", datetime(2027, 1, 3)),
        ("0 0 1 * mon", datetime(2027, 1, 1)),
        ("0 0 29 2 *", datetime(2028, 2, 29)),
    ],
)
def test_next_run(expression, expected):
    # 30 December 2026 is a Wednesday.
    assert parse_cron(expression).next_run(datetime(2026, 12, 30, 10, 0, 30)) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "5-1 * * * *",
        "*/0 * * * *", "a * * * *", "1, * * * *", "0 0 31 2 *", "0 0 */2 * 1", "@reboot", "1-59/2 1-23/2 2-30 * *",
    ],
)  # fmt: skip
def test_rejects_invalid_or_unsupported(expression):
    with pytest.raises(ValueError):
        parse_cron(expression)
