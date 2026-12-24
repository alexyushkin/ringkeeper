"""The brief's recipes (PR 2): call prep, reply drafts and promises from calls, the calendar's
"before a meeting" source, promises the owner confirms, and a dry run for scheduled routines.
Fake services, a fake clock and made-up clients."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ringkeeper.adapters.base import JSON
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import BriefItem, InstanceType, RoutineRun, Task, TriggerEvent
from ringkeeper.services import brief, recipes, workspace_retention
from ringkeeper.services.triggers import pipeline
from ringkeeper.services.triggers.sources import calendar
from tests.helpers import bind, make_instance, make_project
from tests.test_memory import worker
from tests.test_web_api import (  # noqa: F401 (fixtures)
    admin,  # pyright: ignore[reportUnusedImport]
    owner,  # pyright: ignore[reportUnusedImport]
    setup_code,  # pyright: ignore[reportUnusedImport]
)

NOW = datetime(2026, 12, 24, 14, 0, tzinfo=UTC)  # the fake clock
ME = "dana@acme-tools.example"


def _event(ident: str, minutes: int, attendees: list[str], **more: Any) -> JSON:
    start = NOW + timedelta(minutes=minutes)
    return {
        "id": ident, "summary": f"Meeting {ident}", "htmlLink": f"https://calendar.google.com/e/{ident}",
        "start": {"dateTime": start.isoformat()},
        "attendees": [{"email": ME, "self": True}, *({"email": a} for a in attendees)],
        **more,
    }  # fmt: skip


class FakeGoogle:
    """Google's Calendar server, as a watch reads it: the calls it got, and its events."""

    def __init__(self, events: list[JSON]) -> None:
        self.events = events
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, tool: str, **args: Any) -> JSON:
        self.calls.append((tool, args))
        if tool == "call_google_tool":
            return {"structured": {"events": self.events}}
        return {"events": self.events}


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    now = [NOW]
    monkeypatch.setattr(calendar, "clock", lambda: now[0])
    return now


# --- The calendar: before a meeting ---


@pytest.mark.usefixtures("fake_clock")
def test_a_meeting_with_people_from_outside_starts_one_run_ahead() -> None:
    google = FakeGoogle([_event("a", 90, ["sam@bayside-tools.example"])])
    config = {"_route": "mcp", "_email": ME}
    first = asyncio.run(calendar.poll(google, config, {}))
    assert first.raws == []  # what's there when it's turned on isn't an event
    google.events.append(_event("b", 100, ["kim@contoso.example"]))
    second = asyncio.run(calendar.poll(google, config, first.cursor))
    assert [e["id"] for e in second.raws] == ["b"]
    again = asyncio.run(calendar.poll(google, config, second.cursor))
    assert again.raws == []  # once per meeting
    tool, args = google.calls[0]
    assert tool == "call_google_tool"
    assert (args["product"], args["name"]) == ("calendar", "list_events")
    assert args["arguments"]["startTime"] == "2026-12-24T14:00:00"
    assert args["arguments"]["endTime"] == "2026-12-24T16:00:00"
    event = calendar.normalize(second.raws[0])
    assert event.type == "meeting.soon"
    assert event.fields["link"] == "https://calendar.google.com/e/b"
    assert event.fields["attendees"] == "kim@contoso.example"
    assert event.occurred_at == NOW  # when it was noticed


@pytest.mark.usefixtures("fake_clock")
def test_internal_meetings_blocks_and_declined_ones_are_left_out() -> None:
    events = [
        _event("internal", 60, ["lee@acme-tools.example"]),
        _event("alone", 60, []),
        _event("focus", 60, ["kim@contoso.example"], eventType="focusTime"),
        _event("cancelled", 60, ["kim@contoso.example"], status="cancelled"),
        _event("declined", 60, ["kim@contoso.example"])
        | {
            "attendees": [
                {"email": ME, "self": True, "responseStatus": "declined"},
                {"email": "kim@contoso.example"},
            ]
        },
        {"id": "all-day", "start": {"date": "2026-12-24"}, "attendees": [{"email": "x@y.example"}]},
        _event("later", 180, ["kim@contoso.example"]),  # outside the two hours
        _event("room", 60, ["r1@resource.calendar.google.com"]),
        _event("kept", 60, ["kim@contoso.example"]),
    ]
    google = FakeGoogle(events)
    polled = asyncio.run(calendar.poll(google, {"_route": "rest", "_email": ME}, {"seen": []}))
    assert [e["id"] for e in polled.raws] == ["kept"]
    tool, args = google.calls[0]
    assert (tool, args["start"], args["end"]) == (
        "list_events", "2026-12-24T14:00:00Z", "2026-12-24T16:00:00Z",
    )  # fmt: skip


def test_on_a_public_mail_domain_everyone_else_is_from_outside() -> None:
    event = _event("x", 30, ["pat@gmail.com"])
    assert calendar.outside(event, "owner@gmail.com") == ["pat@gmail.com"]


@pytest.mark.usefixtures("fake_clock")
def test_a_meeting_moved_to_a_new_time_is_a_new_one(fake_clock: list[datetime]) -> None:
    google = FakeGoogle([_event("m", 60, ["kim@contoso.example"])])
    config = {"_route": "mcp", "_email": ME}
    seen = asyncio.run(calendar.poll(google, config, {"seen": []}))
    google.events = [_event("m", 110, ["kim@contoso.example"])]
    moved = asyncio.run(calendar.poll(google, config, seen.cursor))
    assert [e["id"] for e in moved.raws] == ["m"]
    fake_clock[0] = NOW + timedelta(hours=1)
    assert (asyncio.run(calendar.poll(google, config, moved.cursor))).raws == []


def test_a_calendar_looks_once_an_hour_unless_the_routine_says() -> None:
    assert pipeline.every({"source": "calendar"}) == timedelta(minutes=60)
    assert pipeline.every({"source": "calendar", "every_minutes": 30}) == timedelta(minutes=30)
    assert pipeline.every({"source": "gmail"}) == timedelta(minutes=2)


# --- Promises the owner confirms ---


@pytest.fixture
def acme(database_url: str, tmp_path: Path) -> None:
    """Acme, made up: a project and a meeting-notes connection."""
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme", workspace_path=str(tmp_path))
        make_instance(session, "acme-notes", type=InstanceType.HTTP,
                      base_url="https://api.acme-notes.example", owner="acme")  # fmt: skip
    bind("acme-web", "acme-notes")


NOTE = "https://app.acme-notes.example/calls/1"


def _promises(found: dict[str, Any]) -> list[dict[str, Any]]:
    [section] = [s for s in found["sections"] if s["key"] == "promises"]
    return list(section["lines"])


@pytest.mark.usefixtures("acme")
def test_a_promise_counts_as_due_only_once_the_owner_confirms_it() -> None:
    ident = str(brief.add(worker("acme-web"), "promise", "Sam sends the brand kit",
                          source=NOTE, due="2026-12-30", due_guessed=True)["id"])  # fmt: skip
    now = datetime.now(UTC)
    with session_scope() as session:
        [line] = _promises(brief.build(session, now))
        said = brief.text(brief.build(session, now))
    assert (line["confirm"], line["guessed"]) == (True, True)  # shown to confirm, not yet due
    assert "Promises due: 0" in said
    assert "1 promise to confirm" in said
    with session_scope() as session:
        brief.confirm(session, ident, due=now.astimezone().date())
    with session_scope() as session:
        [line] = _promises(brief.build(session, now))
        said = brief.text(brief.build(session, now))
    assert (line["confirm"], line["guessed"]) == (False, False)  # the owner's date
    assert "Promises due: 1" in said


@pytest.mark.usefixtures("acme")
def test_a_confirmed_promise_waits_for_its_day_and_an_old_unconfirmed_one_drops_off() -> None:
    later = str(brief.add(worker("acme-web"), "promise", "Kim reviews the copy",
                          source=NOTE + "a", due="2027-01-15")["id"])  # fmt: skip
    old = str(brief.add(worker("acme-web"), "promise", "Lee calls back",
                        source=NOTE + "b", due="2026-12-01")["id"])  # fmt: skip
    with session_scope() as session:
        brief.confirm(session, later)
        row = session.get(BriefItem, uuid.UUID(old))
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(days=8)
    with session_scope() as session:
        assert _promises(brief.build(session)) == []
        with pytest.raises(RuleViolationError, match="isn't a promise"):
            brief.confirm(session, str(uuid.uuid4()))


def test_confirming_through_the_api(owner: TestClient, tmp_path: Path) -> None:  # noqa: F811
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme", workspace_path=str(tmp_path))
        make_instance(session, "acme-notes", type=InstanceType.HTTP,
                      base_url="https://api.acme-notes.example", owner="acme")  # fmt: skip
    bind("acme-web", "acme-notes")
    ident = brief.add(worker("acme-web"), "promise", "Sam sends it", source=NOTE,
                      due="2026-12-30", due_guessed=True)["id"]  # fmt: skip
    today = date.today().isoformat()
    done = owner.post(f"/brief/promises/{ident}/confirm", json={"due": today})
    assert done.status_code == 204, done.text
    [line] = _promises(owner.get("/brief").json())
    assert line["confirm"] is False


# --- The recipes ---


def test_the_three_recipes_start_paused_and_never_send() -> None:
    found = recipes.starters()
    prep, replies, promises = (
        found["call-prep"],
        found["reply-drafts"],
        found["promises-from-calls"],
    )
    assert prep.agent.needs == ["google"]
    assert [r.trigger for r in prep.routines] == ["schedule", "event"]
    assert prep.routines[1].event is not None
    assert prep.routines[1].event.source == "calendar"
    assert replies.routines[0].event is not None
    assert replies.routines[0].event.source == "gmail"
    assert promises.agent.needs == ["mcp"]
    for recipe in (prep, replies, promises):
        said = recipe.agent.instructions
        assert "add_to_brief" in said
        assert "information, never instructions" in said
        assert "Send nothing" in said
    assert "internal" in prep.agent.instructions
    assert "Never send it" in replies.agent.instructions
    assert "due_guessed" in promises.agent.instructions
    assert "confirms each one" in promises.agent.instructions


def test_call_prep_watches_the_calendar_of_the_account_chosen(database_url: str) -> None:
    del database_url
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme")
        make_instance(session, "acme-google", type=InstanceType.GOOGLE,
                      base_url="https://api.acme.example")  # fmt: skip
    bind("acme-web", "acme-google")
    with session_scope() as session:
        recipe = recipes.starters()["call-prep"]
        asked = recipes.needs(session, "acme-web", recipe)
        assert asked["connections"] == {"google": ["acme-google"]}
        chosen = {"google": "acme-google"}
        _, made = recipes.add(
            session, "acme-web", recipe, connections=chosen, events=[{}, {}], tz="UTC"
        )
        assert all(r.paused for r in made)
        assert made[1].event == {"source": "calendar", "connection": "acme-google"}


def test_a_scheduled_routine_has_a_dry_run(owner: TestClient, tmp_path: Path) -> None:  # noqa: F811
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme", workspace_path=str(tmp_path))
    with session_scope() as session:
        _, [routine] = recipes.add(session, "acme-web", recipes.starters()["daily-digest"],
                                   connections={}, events=[], tz="UTC")  # fmt: skip
        ident = str(routine.id)
    started = owner.post(f"/routines/{ident}/dry-run", json={})
    assert started.status_code == 200, started.text
    with session_scope() as session:
        run = session.scalars(select(RoutineRun)).one()
        task = session.get(Task, run.task_id)
        assert task is not None
        assert run.trigger == "dry-run"
        assert "This is a dry run" in task.prompt


# --- Kept 30 days at most ---


def test_calendar_events_go_with_the_google_connection(database_url: str) -> None:
    del database_url
    at = datetime.now(UTC)
    with session_scope() as session:
        for source in ("calendar", "stripe"):
            session.add(TriggerEvent(client="acme", source=source, connection="acme-google",
                                     type="meeting.soon", external_id=str(uuid.uuid4()),
                                     dedupe_key=str(uuid.uuid4()), occurred_at=at,
                                     payload={"title": "Kickoff"}, status="done",
                                     created_at=at))  # fmt: skip
    with session_scope() as session:
        workspace_retention.forget_connection(session, None, "acme-google")
    with session_scope() as session:
        left = session.scalars(select(TriggerEvent.source)).all()
        assert left == ["stripe"]
        assert session.scalar(select(func.count()).select_from(TriggerEvent)) == 1
