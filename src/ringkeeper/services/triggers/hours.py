"""A trigger's working hours: the days and times a routine may run on what happens, in the
owner's time zone. Stored in the routine's event as

    {"hours": {"days": ["mon", ..., "fri"], "start": "08:00", "end": "18:00",
               "tz": "America/New_York", "outside": "later"}}

Outside them nothing is looked at for that routine, and no AI runs. What happened meanwhile
is `later`: run when the hours start (the first look of the morning finds it, since each
watch keeps its place), or `skip`: left alone, said so in the event log. A window may cross
midnight (22:00-06:00): it then belongs to the day it starts on.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ringkeeper.errors import RuleViolationError
from ringkeeper.schedules import DAY_NAMES, DAYS

Outside = Literal["later", "skip"]
OUTSIDE: tuple[Outside, ...] = ("later", "skip")
WEEKDAYS = DAYS[:5]


@dataclass(frozen=True)
class Hours:
    days: tuple[str, ...]
    start: time
    end: time
    tz: str
    outside: Outside = "later"

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    def as_json(self) -> dict[str, Any]:
        return {
            "days": list(self.days), "start": self.start.strftime("%H:%M"),
            "end": self.end.strftime("%H:%M"), "tz": self.tz, "outside": self.outside,
        }  # fmt: skip


def _clock(value: Any, which: str) -> time:
    try:
        hour, minute = (int(p) for p in str(value or "").split(":"))
        return time(hour, minute)
    except ValueError:
        raise RuleViolationError(f"Give the {which} time as HH:MM, like 08:00.") from None


def checked(given: Mapping[str, Any], default_tz: str) -> Hours:
    """The editor's choices, checked. Raises RuleViolationError saying what's wrong."""
    chosen = {str(d).lower() for d in cast(list[Any], given.get("days") or [])}
    days = tuple(d for d in DAYS if d in chosen)
    if not days or len(days) != len(chosen):
        raise RuleViolationError(f"Choose the days it may run ({', '.join(DAYS)}).")
    start, end = _clock(given.get("start"), "start"), _clock(given.get("end"), "end")
    if start == end:
        raise RuleViolationError("The hours start and end at different times.")
    tz = str(given.get("tz") or default_tz)
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise RuleViolationError(f"'{tz}' isn't a time zone (like America/New_York).") from None
    outside = str(given.get("outside") or "later")
    if outside not in OUTSIDE:
        raise RuleViolationError("Outside the hours, events run later or are skipped.")
    return Hours(days, start, end, tz, outside)


def of(config: Mapping[str, Any] | None) -> Hours | None:
    """A routine's hours, as stored (checked when saved). None: any time."""
    given = (config or {}).get("hours")
    if not isinstance(given, Mapping):
        return None
    return checked(cast(Mapping[str, Any], given), "UTC")


def _day(local: datetime) -> str:
    return DAYS[local.weekday()]


def is_open(hours: Hours, moment: datetime) -> bool:
    """Whether the routine may run at this moment."""
    local = moment.astimezone(hours.zone)
    now = local.time()
    if hours.start < hours.end:
        return _day(local) in hours.days and hours.start <= now < hours.end
    # Across midnight: the evening of a chosen day, or the early morning after one.
    yesterday = _day(local - timedelta(days=1))
    return (_day(local) in hours.days and now >= hours.start) or (
        yesterday in hours.days and now < hours.end
    )


def next_open(hours: Hours, moment: datetime) -> datetime:
    """When the hours next start (the moment itself, if they're open now)."""
    if is_open(hours, moment):
        return moment
    local = moment.astimezone(hours.zone)
    for ahead in range(8):
        day = (local + timedelta(days=ahead)).date()
        if DAYS[day.weekday()] not in hours.days:
            continue
        starts = datetime.combine(day, hours.start, hours.zone)
        if starts > local:
            return starts.astimezone(moment.tzinfo)
    return moment  # unreachable with at least one day chosen


def words(hours: Hours) -> str:
    """In words: "weekdays 8:00 AM to 6:00 PM (America/New_York)"."""
    if hours.days == DAYS:
        days = "every day"
    elif hours.days == WEEKDAYS:
        days = "weekdays"
    else:
        days = ", ".join(DAY_NAMES[d] for d in hours.days)
    start = hours.start.strftime("%I:%M %p").lstrip("0")
    end = hours.end.strftime("%I:%M %p").lstrip("0")
    return f"{days} {start} to {end} ({hours.tz})"


def opens_in_words(hours: Hours, moment: datetime) -> str:
    """When it next opens, as the owner reads it: "Mon 8:00 AM"."""
    starts = next_open(hours, moment).astimezone(hours.zone)
    return f"{DAY_NAMES[DAYS[starts.weekday()]]} {starts.strftime('%I:%M %p').lstrip('0')}"
