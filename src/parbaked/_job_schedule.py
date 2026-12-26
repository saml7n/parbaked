"""UTC recurrence parsing shared by decorators and persisted schedules."""

import re
from datetime import UTC, datetime, timedelta

from croniter import croniter

from parbaked._time import as_utc

_INTERVAL = re.compile(r"([1-9][0-9]*)([smhd])")
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


def parse_schedule(cron: str | None, every: str | None, at: str | None) -> str | None:
    if cron is not None:
        if every is not None or at is not None:
            raise ValueError("cron cannot be combined with every or at")
        cron = " ".join(cron.split())
        if len(cron.split()) != 5 or not croniter.is_valid(cron):
            raise ValueError("cron must be a valid five-field expression")
        schedule = f"cron {cron}"
    elif every is not None:
        schedule = f"every {every}"
        if at is not None:
            schedule += f" at {' '.join(at.split())}"
    elif at is not None:
        raise ValueError("at requires every")
    else:
        return None

    try:
        next_run(schedule, datetime(2000, 1, 1, tzinfo=UTC))
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"invalid recurring schedule: {schedule}") from exc
    return schedule


def _interval_seconds(schedule: str) -> int | None:
    kind, _, value = schedule.partition(" ")
    interval = _INTERVAL.fullmatch(value) if kind == "every" else None
    if interval:
        count, unit = interval.groups()
        return int(count) * _SECONDS[unit]
    return None


def schedules_equivalent(first: str, second: str) -> bool:
    seconds = _interval_seconds(first)
    return first == second or (seconds is not None and seconds == _interval_seconds(second))


def next_run(schedule: str, now: datetime) -> datetime:
    now = as_utc(now)
    kind, _, value = schedule.partition(" ")
    if kind == "cron":
        return croniter(value, now).get_next(datetime)
    every, sep, at = value.partition(" at ")
    seconds = _interval_seconds(schedule)
    if seconds is not None:
        return now + timedelta(seconds=seconds)
    if every == "weekly":
        weekday, _, at = (at if sep else "Mon 00:00").partition(" ")
        if weekday.lower() not in _WEEKDAYS:
            raise ValueError("weekly at must be a weekday and HH:MM")
        day = f"* * {_WEEKDAYS.index(weekday.lower())}"
    elif every == "monthly":
        if not sep:
            at = "00:00"
        date, _, time = at.partition(" ")
        if time:
            if not re.fullmatch(r"[1-9]|[12][0-9]|3[01]", date):
                raise ValueError("monthly day must be 1 through 31")
            at = time
        else:
            date = "1"
        day = f"{date} * *"
    elif every == "1d" and sep:
        day = "* * *"
    else:
        raise ValueError("every must be a positive interval, weekly, or monthly")
    clock = _TIME.fullmatch(at)
    if clock is None:
        raise ValueError("at time must be HH:MM in UTC")
    hour, minute = map(int, clock.groups())
    return croniter(f"{minute} {hour} {day}", now).get_next(datetime)
