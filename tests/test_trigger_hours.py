"""A trigger's working hours and how often it checks (services.triggers.hours): outside the
hours nothing is looked at for the routine and no AI runs; what happened meanwhile runs when
they start, or is skipped, as the routine says."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import RoutineRun, TriggerEvent
from ringkeeper.schedules import DAYS
from ringkeeper.services import routines
from ringkeeper.services.routines import RoutineIn
from ringkeeper.services.triggers import hours, pipeline
from tests.test_trigger_pipeline import ACME, Mailbox, at, box, outcomes, ran, tick, trigger

__all__ = ["box"]  # the fixture, shared with test_trigger_pipeline

# T0 (tests.test_trigger_pipeline) is Wednesday 2 December 2026, 9:00 UTC.
OFFICE = {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "08:00", "end": "18:00",
          "tz": "UTC"}  # fmt: skip
EVENING = at(9 * 60 + 30)  # Wednesday 18:30
NIGHT = at(10 * 60)  # Wednesday 19:00
MORNING = at(23 * 60 + 1)  # Thursday 8:01


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def office(**more: Any) -> hours.Hours:
    return hours.checked({**OFFICE, **more}, "UTC")


# --- The hours themselves ---


def test_open_on_the_days_and_between_the_times() -> None:
    weekdays = office()
    assert hours.is_open(weekdays, utc(2, 9))  # Wednesday morning
    assert not hours.is_open(weekdays, utc(2, 18))  # the end is when it closes
    assert not hours.is_open(weekdays, utc(2, 7, 59))
    assert not hours.is_open(weekdays, utc(5, 10))  # Saturday
    assert hours.next_open(weekdays, utc(4, 19)) == utc(7, 8)  # Friday night: Monday 8:00
    assert hours.next_open(weekdays, utc(2, 9)) == utc(2, 9)  # open now: now
    assert hours.words(weekdays) == "weekdays 8:00 AM to 6:00 PM (UTC)"
    assert hours.opens_in_words(weekdays, utc(4, 19)) == "Mon 8:00 AM"


def test_a_window_across_midnight_belongs_to_the_day_it_starts() -> None:
    nights = hours.checked({"days": ["fri"], "start": "22:00", "end": "06:00", "tz": "UTC"}, "UTC")
    assert hours.is_open(nights, utc(4, 23))  # Friday night
    assert hours.is_open(nights, utc(5, 5))  # early Saturday, still Friday's
    assert not hours.is_open(nights, utc(5, 23))  # Saturday night isn't chosen
    assert not hours.is_open(nights, utc(4, 5))  # early Friday is Thursday's night


def test_hours_in_another_time_zone() -> None:
    new_york = office(tz="America/New_York")
    assert not hours.is_open(new_york, utc(2, 9))  # 4:00 there
    assert hours.is_open(new_york, utc(2, 14))  # 9:00 there


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ({**OFFICE, "days": []}, "Choose the days"),
        ({**OFFICE, "days": ["someday"]}, "Choose the days"),
        ({**OFFICE, "start": "8am"}, "Give the start time"),
        ({**OFFICE, "end": "18:00", "start": "18:00"}, "different times"),
        ({**OFFICE, "tz": "Mars/Olympus"}, "isn't a time zone"),
        ({**OFFICE, "outside": "queue"}, "run later or are skipped"),
    ],
)
def test_hours_that_dont_make_sense_are_refused(given: dict[str, Any], says: str) -> None:
    with pytest.raises(RuleViolationError, match=says):
        hours.checked(given, "UTC")


# --- On a routine ---


def test_outside_its_hours_nothing_is_looked_at_and_the_morning_runs_it(box: Mailbox) -> None:
    ident = trigger("Client replies", hours=OFFICE)
    tick(at(0.5))  # the first look, in hours
    box.arrive("m1", "anna@northwind.example", "After hours", EVENING)
    looked = len(box.calls)
    assert tick(NIGHT) == []
    assert len(box.calls) == looked  # not looked at: no read, no AI
    assert ran(tick(MORNING), ident) == ["m1"]  # the first look of the morning finds it


def test_skip_leaves_what_happened_outside_its_hours(box: Mailbox) -> None:
    ident = trigger("Live only", hours={**OFFICE, "outside": "skip"})
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "After hours", EVENING)
    box.arrive("m2", "anna@northwind.example", "First thing", at(23 * 60 + 0.5))  # Thu 8:00:30
    assert ran(tick(MORNING), ident) == ["m2"]
    assert outcomes("m1")["Live only"] == (
        "skipped", "it came in outside its hours (weekdays 8:00 AM to 6:00 PM (UTC))"
    )  # fmt: skip


def test_one_mailbox_two_routines_one_waits_for_its_hours(box: Mailbox) -> None:
    always = trigger("Always")
    office_hours = trigger("Office", hours=OFFICE)
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Evening note", EVENING)
    started = tick(NIGHT)  # looked at for "Always"; "Office" waits
    assert ran(started, always) == ["m1"]
    assert ran(started, office_hours) == []
    assert outcomes("m1")["Office"] == ("held", "outside its hours: it runs Thu 8:00 AM")
    with session_scope(commit=False) as session:
        row = session.scalars(select(TriggerEvent)).one()
        assert row.status == "held"
    assert tick(at(20 * 60)) == []  # still night: it keeps waiting
    morning = tick(MORNING)
    assert ran(morning, office_hours) == ["m1"]
    assert ran(morning, always) == []  # it ran once, last night
    assert outcomes("m1")["Office"][0] == "ran"
    with session_scope(commit=False) as session:
        assert session.scalars(select(TriggerEvent)).one().status == "done"


def test_a_routine_says_its_hours(box: Mailbox) -> None:
    ident = trigger("Client replies", hours=OFFICE)
    with session_scope(commit=False) as session:
        when = routines.describe_when(routines.get_routine(session, ident))
    assert when == "When a matching email arrives, weekdays 8:00 AM to 6:00 PM (UTC)"


def closed_now(outside: str = "later") -> tuple[dict[str, Any], datetime]:
    """Hours that are closed right now (they start in two hours, every day), and a moment
    inside them: for what runs on the real clock, like a webhook call."""
    now = datetime.now(UTC)
    start, end = now + timedelta(hours=2), now + timedelta(hours=3)
    given = {"days": list(DAYS), "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
             "tz": "UTC", "outside": outside}  # fmt: skip
    return given, start + timedelta(minutes=5)


def webhook_routine(name: str, given: dict[str, Any]) -> tuple[str, str]:
    data = RoutineIn(name, "mailer", "New lead: {{event.name}}", "event",
                     event={"source": "webhook", "hours": given})  # fmt: skip
    with session_scope() as session:
        made = routines.create_routine(session, ACME, data, tz="UTC")
        routines.set_paused(session, str(made.id), False)
        return str(made.id), str(made.hook_secret)


def test_a_webhook_outside_its_hours_runs_when_they_start(box: Mailbox) -> None:
    del box
    given, inside = closed_now()
    ident, secret = webhook_routine("Leads", given)
    with session_scope() as session:
        held = routines.hook(session, get_settings(), ident, secret, {"name": "Anna"}, "k1")
        assert isinstance(held, pipeline.Held)
        assert held.why.startswith("outside its hours: it runs ")
        again = routines.hook(session, get_settings(), ident, secret, {"name": "Anna"}, "k1")
        assert isinstance(again, pipeline.Held)  # the same call again: still waiting, once
        assert session.scalars(select(RoutineRun)).all() == []
    with session_scope() as session:
        started = pipeline.release_held(session, get_settings(), inside)
        assert [s.run.event for s in started] == [{"name": "Anna"}]
    with session_scope() as session:
        assert pipeline.release_held(session, get_settings(), inside) == []  # once


def test_a_webhook_outside_its_hours_can_be_skipped(box: Mailbox) -> None:
    del box
    given, _ = closed_now("skip")
    ident, secret = webhook_routine("Leads", given)
    with session_scope() as session:
        done = routines.hook(session, get_settings(), ident, secret, {"name": "Anna"}, "k1")
        assert isinstance(done, routines.Started)
        assert done.task is None
        assert str(done.run.skipped).startswith("it came in outside its hours")


# --- Many routines at once ---


def test_the_same_hours_on_every_routine_of_a_project_keep_their_place(box: Mailbox) -> None:
    one, two = trigger("Replies"), trigger("Invoices", filters={"subject": "invoice"})
    tick(at(0.5))
    with session_scope() as session:
        before = dict(routines.get_routine(session, one).state or {})
        changed = routines.apply_hours(session, OFFICE, project=ACME, tz="UTC")
        assert sorted(r.name for r in changed) == ["Invoices", "Replies"]
    with session_scope(commit=False) as session:
        for ident in (one, two):
            routine = routines.get_routine(session, ident)
            assert (routine.event or {})["hours"]["days"] == OFFICE["days"]
        assert routines.get_routine(session, one).state == before  # not started again
        assert (routines.get_routine(session, two).event or {})["filters"] == {"subject": "invoice"}
    with session_scope() as session:
        routines.apply_hours(session, None, project=None, tz="UTC")  # any time again
    with session_scope(commit=False) as session:
        assert "hours" not in (routines.get_routine(session, one).event or {})


def test_editing_the_hours_keeps_the_routines_place(box: Mailbox) -> None:
    ident = trigger("Replies")
    tick(at(0.5))
    with session_scope() as session:
        routine = routines.get_routine(session, ident)
        armed = (routine.state or {})["armed_at"]
        data = RoutineIn(routine.name, "mailer", routine.prompt, "event",
                         event={**(routine.event or {}), "hours": OFFICE})  # fmt: skip
        routines.update_routine(session, ident, data)
    with session_scope(commit=False) as session:
        assert (routines.get_routine(session, ident).state or {})["armed_at"] == armed


def test_hours_without_a_zone_take_the_owners(box: Mailbox) -> None:
    del box
    given = {k: v for k, v in OFFICE.items() if k != "tz"}
    event = {"source": "gmail", "connection": "acme-info", "hours": given}
    data = RoutineIn("Replies", "mailer", "x", "event", event=event)
    with session_scope() as session:
        made = routines.create_routine(session, ACME, data, tz="Europe/Lisbon")
        assert (made.event or {})["hours"]["tz"] == "Europe/Lisbon"
        assert (made.event or {})["hours"]["outside"] == "later"


# --- How often it checks ---


def test_a_routine_can_check_less_often(box: Mailbox) -> None:
    ident = trigger("Every ten minutes", every_minutes=10)
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Hello", at(1))
    assert tick(at(3)) == []  # not due yet
    assert ran(tick(at(11)), ident) == ["m1"]
