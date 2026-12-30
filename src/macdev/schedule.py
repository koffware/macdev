"""Cron expressions: validation, launchd calendar intervals, and the next run time."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
MONTH_NAMES = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
MONTHS = {name: number for number, name in enumerate(MONTH_NAMES, start=1)}
WEEKDAYS = {name: number for number, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
SUNDAY_ALIAS = 7
FIELD_COUNT = 5
# launchd has no ranges, so each combination is written out; this keeps job files a sane size.
MAX_INTERVALS = 1500
# Long enough to reach the next 29 February, including across a skipped leap year such as 2100.
SEARCH_DAYS = 366 * 8 + 1


@dataclass(frozen=True)
class Schedule:
    """A parsed expression. None in a field means "every"; days follow cron's either-one rule."""

    expression: str
    minutes: tuple[int, ...] | None
    hours: tuple[int, ...] | None
    days: tuple[int, ...] | None
    months: tuple[int, ...] | None
    weekdays: tuple[int, ...] | None

    def matches_day(self, day: date) -> bool:
        if self.months is not None and day.month not in self.months:
            return False
        by_date = self.days is not None and day.day in self.days
        by_weekday = self.weekdays is not None and day.isoweekday() % 7 in self.weekdays
        return by_date or by_weekday or (self.days is None and self.weekdays is None)

    def next_run(self, after: datetime) -> datetime | None:
        """The first matching minute later than AFTER, or None if there is none for years."""
        start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for offset in range(SEARCH_DAYS):
            day = start.date() + timedelta(days=offset)
            if not self.matches_day(day):
                continue
            for hour in self.hours or range(24):
                for minute in self.minutes if self.minutes is not None else range(60):
                    moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=after.tzinfo)
                    if moment >= start:
                        return moment
        return None

    def calendar_intervals(self) -> list[dict[str, int]]:
        """The same schedule as launchd StartCalendarInterval entries."""
        minutes = self.minutes
        if minutes is None and self.hours is None and self.days is None and self.weekdays is None:
            # Never emit an entry without keys; spell out "every minute" instead.
            minutes = tuple(range(60))
        # "Day or weekday" becomes two sets of entries, since keys within one entry combine.
        day_sets: list[tuple[str, tuple[int, ...] | None]] = []
        if self.days is not None:
            day_sets.append(("Day", self.days))
        if self.weekdays is not None:
            day_sets.append(("Weekday", self.weekdays))
        entries: list[dict[str, int]] = []
        for day_key, days in day_sets or [("Day", None)]:
            combined: list[dict[str, int]] = [{}]
            for key, values in (("Month", self.months), (day_key, days), ("Hour", self.hours), ("Minute", minutes)):
                if values is not None:
                    combined = [{**entry, key: value} for entry in combined for value in values]
            entries.extend(combined)
        return entries


def _number(token: str, names: dict[str, int], label: str) -> int:
    if token.lower() in names:
        return names[token.lower()]
    if not re.fullmatch(r"[0-9]+", token):
        raise ValueError(f"Invalid {label} '{token}' in the cron expression.")
    return int(token)


def _field(text: str, low: int, high: int, label: str, names: dict[str, int] | None = None) -> tuple[int, ...] | None:
    names = names or {}
    values: set[int] = set()
    for part in text.split(","):
        base, slash, step_text = part.partition("/")
        step = _number(step_text, {}, f"{label} step") if slash else 1
        if step < 1:
            raise ValueError(f"The {label} step must be at least 1.")
        if base == "*":
            first, last = low, high
        else:
            start, dash, end = base.partition("-")
            first = _number(start, names, label)
            last = _number(end, names, label) if dash else (high if slash else first)
        if not low <= first <= last <= high:
            raise ValueError(f"The {label} '{part}' must be within {low}-{high}.")
        values.update(range(first, last + 1, step))
    return None if values >= set(range(low, high + 1)) else tuple(sorted(values))


def parse_cron(expression: str) -> Schedule:
    """Parse a five-field cron expression or an alias such as @daily."""
    text = " ".join(expression.split())
    fields = ALIASES.get(text.lower(), text).split()
    if len(fields) != FIELD_COUNT:
        raise ValueError(
            "Use five cron fields (minute hour day month weekday), such as '*/15 * * * *', or an alias like @daily."
        )
    minute, hour, day, month, weekday = fields
    if "*" not in {day, weekday} and (day.startswith("*") or weekday.startswith("*")):
        # cron requires both to match here, which launchd entries cannot express in general.
        raise ValueError("Steps such as */2 in the day or weekday field cannot be combined with the other day field.")
    weekdays = _field(weekday, 0, SUNDAY_ALIAS, "weekday", WEEKDAYS)
    if weekdays is not None:
        weekdays = tuple(sorted({value % 7 for value in weekdays}))
        if len(weekdays) == len(WEEKDAYS):
            weekdays = None
    schedule = Schedule(
        expression=text,
        minutes=_field(minute, 0, 59, "minute"),
        hours=_field(hour, 0, 23, "hour"),
        days=_field(day, 1, 31, "day"),
        months=_field(month, 1, 12, "month", MONTHS),
        weekdays=weekdays,
    )
    if schedule.next_run(datetime.now().astimezone()) is None:
        raise ValueError("This cron expression never matches a date.")
    if len(schedule.calendar_intervals()) > MAX_INTERVALS:
        raise ValueError(
            "This cron expression is too detailed for launchd. Use fewer separate minutes, hours, or days."
        )
    return schedule
