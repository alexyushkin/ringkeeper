"""The morning brief (services.brief): five sections built from what's stored, with no model;
lines an agent adds pinned to its own client, each with a link; Done and Snooze; nothing quiet
about a broken connection; the short version for chat apps; kept 30 days at most."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import (
    Agent,
    BriefItem,
    Instance,
    InstanceType,
    Task,
    TaskStatus,
    WorkerSession,
    WorkspaceRead,
)
from ringkeeper.services import brief, decisions, digest, tasks, workspace_retention
from tests.helpers import bind, make_instance, make_project
from tests.test_conveniences import keep_in
from tests.test_memory import worker
from tests.test_web_api import (  # noqa: F401 (fixtures)
    admin,  # pyright: ignore[reportUnusedImport]
    owner,  # pyright: ignore[reportUnusedImport]
    setup_code,  # pyright: ignore[reportUnusedImport]
)

# Wednesday 23 December 2026, 07:00 on this computer's clock.
MORNING = datetime(2026, 12, 23, 7, 0).astimezone().astimezone(UTC)
ACME_CAL = "https://calendar.acme-tools.example/event/1"


def _local(hour: int, days: int = 0) -> str:
    """A time on the morning's day (or a later one), as an agent writes it."""
    when = datetime(2026, 12, 23, hour, 0) + timedelta(days=days)
    return when.isoformat()


@pytest.fixture
def two_clients(database_url: str, tmp_path: Path) -> None:
    """Acme and Bayside, made up: each with a project and a connection of its own."""
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme", workspace_path=str(tmp_path / "a"))
        make_project(session, "bayside-site", owner="bayside", workspace_path=str(tmp_path / "b"))
        make_instance(session, "acme-cal", type=InstanceType.HTTP,
                      base_url="https://api.acme-tools.example", owner="acme")  # fmt: skip
        make_instance(session, "bayside-cal", type=InstanceType.HTTP,
                      base_url="https://api.bayside-tools.example", owner="bayside")  # fmt: skip
    bind("acme-web", "acme-cal")
    bind("bayside-site", "bayside-cal")


def _add(caller: Caller, kind: str, title: str, **fields: str | None) -> str:
    said = brief.add(
        caller, kind, title, why=fields.get("why"), source=fields.get("source"),
        due=fields.get("due"), connection=fields.get("connection"),
    )  # fmt: skip
    return str(said["id"])


def _section(found: dict[str, Any], key: str) -> list[str]:
    [section] = [s for s in found["sections"] if s["key"] == key]
    return [str(line["title"]) for line in section["lines"]]


def _lines(found: dict[str, Any]) -> list[dict[str, Any]]:
    return [line for s in found["sections"] for line in s["lines"]]


def _built(client: str | None = None, now: datetime = MORNING) -> dict[str, Any]:
    with session_scope() as session:
        return brief.build(session, now, client)


# --- Adding a line ---


@pytest.mark.usefixtures("two_clients")
def test_a_line_is_pinned_to_its_own_client_and_needs_a_link_on_its_own_connection() -> None:
    acme = worker("acme-web")
    ident = _add(acme, "meeting", "Kickoff with Dana", source=ACME_CAL, due=_local(15))
    with session_scope() as session:
        row = session.get(BriefItem, uuid.UUID(ident))
        assert row is not None
        assert (row.client, row.kind, row.source_url) == ("acme", "meeting", ACME_CAL)
    # A link on another client's site, on no site, or none at all: nothing is added.
    for source in ("https://calendar.bayside-tools.example/event/9", "http://acme-tools.example/x",
                   "", None):  # fmt: skip
        with pytest.raises(RuleViolationError, match="needs a link"):
            _add(acme, "reply", "Re: invoice", source=source)
    with pytest.raises(RuleViolationError, match="start time"):
        _add(acme, "meeting", "No time", source=ACME_CAL)
    with pytest.raises(RuleViolationError, match="kind is one of"):
        _add(acme, "note", "x", source=ACME_CAL)


@pytest.mark.usefixtures("two_clients")
def test_an_agent_links_only_to_its_own_connections_sites() -> None:
    with session_scope() as session:
        make_instance(session, "acme-notes", type=InstanceType.HTTP,
                      base_url="https://api.acme-notes.example", owner="acme")  # fmt: skip
    bind("acme-web", "acme-notes")
    caller = worker("acme-web", agent="prep")
    with session_scope() as session:
        agent = session.scalars(select(Agent).where(Agent.name == "prep")).one()
        agent.connections = ["acme-cal"]
    _add(caller, "reply", "Re: kickoff", source=ACME_CAL)
    with pytest.raises(RuleViolationError, match="needs a link"):
        _add(caller, "reply", "Re: notes", source="https://app.acme-notes.example/n/1")


@pytest.mark.usefixtures("two_clients")
def test_couldnt_read_names_one_of_its_own_connections() -> None:
    acme = worker("acme-web")
    with pytest.raises(RuleViolationError, match="acme-cal"):
        _add(acme, "cant_read", "Signed out", connection="bayside-cal")
    _add(acme, "cant_read", "Its sign-in expired", connection="acme-cal")
    found = _built(now=datetime.now(UTC))
    assert _section(found, "wrong") == ["Couldn't read acme-cal: Its sign-in expired"]


@pytest.mark.usefixtures("two_clients")
def test_the_same_thing_found_twice_is_one_line() -> None:
    acme = worker("acme-web")
    _add(acme, "meeting", "Kickoff", source=ACME_CAL, due=_local(15))
    _add(worker("acme-web"), "meeting", "Kickoff with Dana", source=ACME_CAL, due=_local(16))
    with session_scope() as session:
        assert session.scalar(select(func.count()).select_from(BriefItem)) == 1


# --- Building it ---


def _at(ident: str, moment: datetime) -> None:
    with session_scope() as session:
        row = session.get(BriefItem, uuid.UUID(ident))
        assert row is not None
        row.created_at = moment


@pytest.mark.usefixtures("two_clients")
def test_the_five_sections_in_order_each_line_with_a_link() -> None:
    acme, bayside = worker("acme-web"), worker("bayside-site")
    lines = [
        _add(acme, "meeting", "Kickoff with Dana", source=ACME_CAL, due=_local(15)),
        _add(acme, "meeting", "Tomorrow's call", source=ACME_CAL + "2", due=_local(10, days=1)),
        _add(acme, "reply", "Re: invoice 1042", source=ACME_CAL + "3"),
        _add(acme, "promise", "Dana sends the logo", source=ACME_CAL + "4", due="2026-12-22"),
        _add(acme, "promise", "Next week's thing", source=ACME_CAL + "5", due="2026-12-30"),
        _add(bayside, "reply", "Re: hours", source="https://mail.bayside-tools.example/m/7"),
    ]
    for ident in lines:
        _at(ident, MORNING - timedelta(hours=1))
    with session_scope() as session:  # promises count once the owner confirms them
        for ident in lines[3:5]:
            brief.confirm(session, ident)
    call = ToolCall(Caller("acme-web", "s1", "t1"), InstanceType.HTTP, "request", "acme-cal",
                    {"method": "POST", "path": "/events"})  # fmt: skip
    with session_scope() as session:
        decisions.hold(session, call, "acme-cal")
        broke = tasks.create_task(session, get_settings(), project="acme-web", prompt="Sync")
        broke.status, broke.created_at = TaskStatus.FAILED, MORNING - timedelta(hours=2)
    found = _built()
    assert [s["key"] for s in found["sections"]] == [
        "waiting", "meetings", "replies", "promises", "wrong",
    ]  # fmt: skip
    assert len(_section(found, "waiting")) == 1
    assert _section(found, "meetings") == ["Kickoff with Dana"]
    assert sorted(_section(found, "replies")) == ["Re: hours", "Re: invoice 1042"]
    assert _section(found, "promises") == ["Dana sends the logo"]  # late, until Done
    assert _section(found, "wrong") == ["A task failed: Sync"]
    every = _lines(found)
    assert all(line["link"] for line in every)
    meeting = next(line for line in every if line["title"] == "Kickoff with Dana")
    assert meeting["link"] == {"kind": "url", "url": ACME_CAL}
    assert meeting["client_name"] != ""
    assert found["quiet"] is False


@pytest.mark.usefixtures("two_clients")
def test_one_client_shows_only_its_own_lines() -> None:
    _add(worker("acme-web"), "reply", "Re: Acme", source=ACME_CAL)
    _add(worker("bayside-site"), "reply", "Re: Bayside",
         source="https://mail.bayside-tools.example/m/1")  # fmt: skip
    now = datetime.now(UTC)
    assert _section(_built("bayside", now), "replies") == ["Re: Bayside"]
    assert _section(_built("acme", now), "replies") == ["Re: Acme"]
    assert {c["client"] for c in _built(now=now)["clients"]} >= {"acme", "bayside"}


@pytest.mark.usefixtures("two_clients")
def test_a_broken_connection_is_never_a_quiet_day() -> None:
    with session_scope() as session:
        cal = session.scalars(select(Instance).where(Instance.name == "bayside-cal")).one()
        cal.last_test_ok, cal.last_test_message = False, "401: the key was revoked"
        cal.last_test_at = MORNING - timedelta(hours=3)
    found = _built()
    assert found["quiet"] is False
    [line] = _lines(found)
    assert line["client"] == "bayside"
    assert "stopped working: 401: the key was revoked" in line["title"]
    assert line["link"]["kind"] == "connection"
    said = brief.text(found)
    assert "stopped working" in said
    assert "Nothing waits" not in said


@pytest.mark.usefixtures("two_clients")
def test_rebuilding_it_runs_no_model_and_changes_nothing() -> None:
    _add(worker("acme-web"), "reply", "Re: Acme", source=ACME_CAL)
    with session_scope() as session:
        before = (session.scalar(select(func.count()).select_from(Task)),
                  session.scalar(select(func.count()).select_from(WorkerSession)))  # fmt: skip
    for _ in range(3):
        _built(now=datetime.now(UTC))
    with session_scope() as session:
        after = (session.scalar(select(func.count()).select_from(Task)),
                 session.scalar(select(func.count()).select_from(WorkerSession)))  # fmt: skip
    assert before == after


# --- Done and Snooze ---


@pytest.mark.usefixtures("two_clients")
def test_done_hides_a_line_and_snooze_hides_it_until_then() -> None:
    now = datetime.now(UTC)
    done = _add(worker("acme-web"), "reply", "Re: one", source=ACME_CAL)
    later = _add(worker("acme-web"), "reply", "Re: two", source=ACME_CAL + "b")
    with session_scope() as session:
        brief.mark(session, f"item:{done}", "done")
        brief.mark(session, f"item:{later}", "snoozed", now + timedelta(hours=2))
    found = _built(now=now)
    assert _section(found, "replies") == []
    assert found["hidden"] == {"done": 1, "snoozed": 1}
    assert _section(_built(now=now + timedelta(hours=3)), "replies") == ["Re: two"]
    with session_scope() as session:
        brief.unmark(session, f"item:{done}")
    assert "Re: one" in _section(_built(now=now), "replies")
    with session_scope() as session, pytest.raises(RuleViolationError):
        brief.mark(session, "anything at all", "done")


def test_snooze_lasts_until_tomorrows_brief() -> None:
    settings = get_settings().model_copy(update={"digest_time": "07:30"})
    until = brief.tomorrow_morning(settings, MORNING).astimezone()
    assert (until.date().isoformat(), until.strftime("%H:%M")) == ("2026-12-24", "07:30")


# --- The short version ---


@pytest.mark.usefixtures("two_clients")
def test_the_short_version_has_counts_and_no_text_from_a_clients_mail() -> None:
    _add(worker("acme-web"), "reply", "Re: the secret merger", source=ACME_CAL)
    found = _built(now=datetime.now(UTC))
    said = brief.text(found)
    assert "Replies drafted: 1" in said
    assert "merger" not in said


@pytest.mark.usefixtures("two_clients")
def test_the_morning_send_is_the_brief(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(digest.announce, "send", keep_in(sent))
    settings = get_settings().model_copy(update={"digest_enabled": True, "digest_time": "07:00"})
    with session_scope() as session:
        assert digest.send_if_due(session, settings, MORNING)
    [said] = sent
    assert said.startswith("Ringkeeper brief, Wed 23 Dec")
    assert "Waiting for you: 0" in said
    assert "Went wrong: 0" in said


# --- Kept 30 days at most ---


@pytest.mark.usefixtures("two_clients")
def test_lines_go_after_30_days_and_with_their_google_connection() -> None:
    old = _add(worker("acme-web"), "reply", "Re: old", source=ACME_CAL)
    _at(old, datetime.now(UTC) - timedelta(days=31))
    caller = worker("acme-web")
    kept = _add(caller, "reply", "Re: new", source=ACME_CAL + "n")
    with session_scope() as session:
        assert brief.expire(session) == 1
        row = session.scalars(select(BriefItem)).one()
        assert str(row.id) == kept
        task = session.get(WorkerSession, uuid.UUID(caller.session_id or ""))
        assert task is not None
        session.add(WorkspaceRead(session_id=caller.session_id, connection="acme-google",
                                  task_id=task.task_id))  # fmt: skip
    with session_scope() as session:
        gone = workspace_retention.forget_connection(session, None, "acme-google")
        assert gone.counts.get("brief_lines") == 1
        assert session.scalar(select(func.count()).select_from(BriefItem)) == 0


# --- The API ---


def test_the_api_builds_it_filters_it_and_marks_lines(
    owner: TestClient,  # noqa: F811
    tmp_path: Path,
) -> None:
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme", workspace_path=str(tmp_path))
        make_instance(session, "acme-cal", type=InstanceType.HTTP,
                      base_url="https://api.acme-tools.example", owner="acme")  # fmt: skip
    bind("acme-web", "acme-cal")
    ident = _add(worker("acme-web"), "reply", "Re: Acme", source=ACME_CAL)
    found = owner.get("/brief", params={"client": "acme"}).json()
    assert _section(found, "replies") == ["Re: Acme"]
    assert owner.get("/brief", params={"client": "bayside"}).json()["quiet"] is True
    key = f"item:{ident}"
    assert owner.post("/brief/marks", json={"key": key, "state": "snoozed"}).status_code == 204
    assert _section(owner.get("/brief").json(), "replies") == []
    assert owner.delete("/brief/marks", params={"key": key}).status_code == 204
    assert owner.post("/brief/marks", json={"key": key, "state": "done"}).status_code == 204
    assert owner.get("/brief").json()["hidden"]["done"] == 1
    assert owner.post("/brief/marks", json={"key": "x y", "state": "done"}).status_code >= 400
