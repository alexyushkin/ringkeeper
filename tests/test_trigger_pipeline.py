"""Event triggers' pipeline (services.triggers): one look per watched mailbox, each event
written once, matched against every routine allowed to use that connection, with filters,
loop protection, limits and client isolation. A fake mailbox stands in for the gateway's
reads here (test_automation_watch.py reads through the real gateway)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import func, select

from ringkeeper.adapters import google
from ringkeeper.adapters.base import JSON, Target
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import (
    Env,
    Instance,
    InstanceType,
    Project,
    ProjectInstance,
    RoutineRun,
    Task,
    TriggerCursor,
    TriggerEvent,
)
from ringkeeper.services import agents, routines
from ringkeeper.services.agents import AgentIn
from ringkeeper.services.routines import RoutineIn
from ringkeeper.services.triggers import pipeline
from ringkeeper.services.triggers.base import Event, Read
from ringkeeper.services.triggers.filters import checked, verdict
from ringkeeper.vault import Secret, get_vault
from tests.conftest import CLAUDE_API_KEY
from tests.helpers import bind, make_instance, make_project

ACME, GLOBEX = "acme-web", "globex-portal"
ACCOUNT = "info@acme.example"
T0 = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


class Mailbox:
    """A Gmail mailbox, as the gateway's reads of it answer."""

    def __init__(self) -> None:
        self.history = 100
        self.messages: list[JSON] = []
        self.expired = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def arrive(self, ident: str, sender: str, subject: str, when: datetime) -> None:
        self.history += 1
        self.messages.append({
            "id": ident, "thread_id": f"t-{ident}", "from": sender, "to": ACCOUNT,
            "subject": subject, "date": when.isoformat(), "labels": ["INBOX"],
            "received_ms": int(when.timestamp() * 1000), "preview": f"About {subject}.",
            "_history": self.history,
        })  # fmt: skip

    async def read(self, tool: str, **args: Any) -> JSON:
        self.calls.append((tool, args))
        if tool == "mail_changes":
            since = str(args.get("since") or "")
            if not since:
                return {"account": ACCOUNT, "history_id": str(self.history), "messages": []}
            if self.expired:
                return {"account": ACCOUNT, "expired": True, "messages": []}
            new = [m for m in self.messages if int(m["_history"]) > int(since)]
            return {"account": ACCOUNT, "history_id": str(self.history), "messages": new}
        if tool == "search_mail":
            query = (
                str(args.get("query") or "").replace("newer_than:2d", "").replace("in:inbox", "")
            )
            words = query.strip().lower()
            found = [m for m in self.messages if not words or words in str(m["subject"]).lower()]
            return {"account": ACCOUNT, "messages": list(reversed(found))}
        raise AssertionError(f"unexpected read {tool}")


@pytest.fixture
def box(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Mailbox:
    """Acme's project with its Google account; Globex's project (another client)."""
    del database_url
    mailbox = Mailbox()

    def reader(project: str, session_id: str, source: str, connection: str) -> Read:
        del project, session_id, source, connection
        return mailbox.read

    monkeypatch.setattr(pipeline, "reader", reader)
    get_vault().store(get_settings().claude_api_key_ref, CLAUDE_API_KEY)
    with session_scope() as session:
        make_project(session, ACME)
        make_project(session, GLOBEX, owner="globex")
        make_instance(session, "acme-info", type=InstanceType.GOOGLE,
                      config={"email": ACCOUNT, "access": ["mail_read"]})  # fmt: skip
    bind(ACME, "acme-info")
    with session_scope() as session:
        agents.create_agent(session, ACME, AgentIn("Mailer", connections=("acme-info",)))
        agents.create_agent(session, GLOBEX, AgentIn("Mailer"))
    return mailbox


def trigger(
    name: str, project: str = ACME, *, on: datetime = T0, hourly: int | None = None, **event: Any
) -> str:
    data = RoutineIn(
        name, "mailer", "Reply to: {{event.what}} ({{event.preview}})", "event",
        event={"source": "gmail", "connection": "acme-info", **event}, max_runs_per_hour=hourly,
    )  # fmt: skip
    with session_scope() as session:
        made = routines.create_routine(session, project, data, tz="UTC")
        routines.set_paused(session, str(made.id), False, now=on)
        return str(made.id)


def tick(now: datetime) -> list[routines.Started]:
    """As the scheduler does it: the looks first, then one transaction."""
    with session_scope(commit=False) as session:
        watches = pipeline.due_watches(session, get_settings(), now)
    fetched = pipeline.fetch_all(watches)
    with session_scope() as session:
        started = routines.tick(session, get_settings(), now, fetched)
        session.flush()
        for s in started:
            _ = s.run.event, s.run.skipped, s.run.routine_id
        session.expunge_all()
        return started


def outcomes(external_id: str) -> dict[str, tuple[str, str]]:
    """What each routine did with this event: {routine name: (result, why)}."""
    with session_scope(commit=False) as session:
        row = session.scalars(
            select(TriggerEvent).where(TriggerEvent.external_id == external_id)
        ).one()
        return {str(o["name"]): (str(o["result"]), str(o["why"])) for o in row.outcomes}


def ran(started: list[routines.Started], ident: str) -> list[str]:
    return [str((s.run.event or {}).get("message_id")) for s in started
            if str(s.run.routine_id) == ident and s.task is not None]  # fmt: skip


# --- Matching and filters ---


def test_one_mailbox_one_look_and_each_routine_runs_on_what_its_filters_want(box: Mailbox) -> None:
    replies = trigger("Client replies", filters={"sender": "@northwind.example"})
    invoices = trigger("Invoices", filters={"subject": "invoice"})
    assert tick(at(0.5)) == []  # the first look: from here on
    box.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal", at(1))
    box.arrive("m2", "Billing <billing@contoso.example>", "Invoice 42 is due", at(1.5))
    started = tick(at(3))
    assert ran(started, replies) == ["m1"]
    assert ran(started, invoices) == ["m2"]
    # One look for both routines: one cursor, one read of what's new.
    with session_scope(commit=False) as session:
        assert session.scalar(select(func.count()).select_from(TriggerCursor)) == 1
    assert [c for c in box.calls if c[0] == "mail_changes" and c[1].get("since")] == [
        ("mail_changes", {"since": "100", "limit": 50})
    ]
    # Every decision is written on the event, in words.
    assert outcomes("m1") == {
        "Client replies": ("ran", "the sender is @northwind.example"),
        "Invoices": ("skipped", 'the subject doesn\'t contain "invoice"'),
    }
    # The run gets the message's preview (it used to be empty).
    [first] = [s for s in started if str(s.run.routine_id) == replies]
    assert first.run.event is not None
    assert first.run.event["preview"] == "About Re: the proposal."
    assert first.run.event["snippet"] == "About Re: the proposal."
    with session_scope(commit=False) as session:
        prompts = sorted(t.prompt for t in session.scalars(select(Task)))
    assert prompts[0].startswith("Reply to: An email from Anna <anna@northwind.example>")


def test_mail_the_account_sent_itself_doesn_t_set_it_off(box: Mailbox) -> None:
    careful = trigger("Careful")
    allowed = trigger("Allowed", allow_self=True)
    tick(at(0.5))
    box.arrive("m1", f"Acme <{ACCOUNT}>", "Our reply", at(1))
    started = tick(at(3))
    assert ran(started, careful) == []
    assert ran(started, allowed) == ["m1"]
    assert outcomes("m1")["Careful"] == (
        "skipped", "the connected account did it itself (so a routine can't set itself off)"
    )  # fmt: skip


def test_what_happened_before_a_trigger_was_turned_on_isn_t_its(box: Mailbox) -> None:
    early = trigger("Early")
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Hello", at(0.7))
    late = trigger("Late", on=at(3))  # turned on after it arrived, before the next look
    started = tick(at(5))
    assert ran(started, early) == ["m1"]
    assert ran(started, late) == []
    assert outcomes("m1")["Late"] == ("skipped", "it happened before this trigger was turned on")


def test_an_event_runs_a_routine_once_whatever_the_looks_do(box: Mailbox) -> None:
    ident = trigger("Replies")
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Hello", at(1))
    assert ran(tick(at(3)), ident) == ["m1"]
    # The same messages again: an overlapping look, a restart from an older cursor.
    with session_scope() as session:
        cursor = session.scalars(select(TriggerCursor)).one()
        cursor.cursor = {"history_id": "100"}
    assert tick(at(6)) == []
    with session_scope(commit=False) as session:
        assert session.scalar(select(func.count()).select_from(Task)) == 1
        assert session.scalar(select(func.count()).select_from(TriggerEvent)) == 1
    # And the event table can't hold it twice, nor the runs run it twice.
    event = Event("email.received", "m1", at(1), {"what": "again"})
    with session_scope() as session:
        assert pipeline.ingest(
            session, client="acme", source="gmail", connection="acme-info", scope="",
            routine_id=None, event=event,
        ) is None  # fmt: skip
        routine = routines.get_routine(session, ident)
        again = routines.start_run(
            session, get_settings(), routine, "event", event={}, event_key="gmail:m1"
        )
        assert again.task is None
        assert session.scalar(select(func.count()).select_from(Task)) == 1


def test_a_run_recorded_meanwhile_makes_no_second_task(box: Mailbox) -> None:
    """Two looks racing on one event: the run is written before the task, so the loser stops
    there (on Postgres the unique key is what catches it)."""
    ident = trigger("Replies")
    with session_scope() as session:
        routine = routines.get_routine(session, ident)
        first = RoutineRun(routine_id=routine.id, trigger="event", event_key="gmail:m9",
                           created_at=at(1))  # fmt: skip
        routines.record(session, first)
        second = routines.record(
            session,
            RoutineRun(
                routine_id=routine.id, trigger="event", event_key="gmail:m9", created_at=at(1)
            ),
        )
        assert second.run is first
        assert session.scalar(select(func.count()).select_from(Task)) == 0


def test_the_hourly_limit(box: Mailbox) -> None:
    ident = trigger("Replies", hourly=1)
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "One", at(1))
    box.arrive("m2", "anna@northwind.example", "Two", at(1.2))
    assert ran(tick(at(3)), ident) == ["m1"]
    assert outcomes("m2")["Replies"] == ("skipped", "this hour's limit of 1 run was reached")


def test_another_client_s_routine_never_runs_on_this_client_s_mail(box: Mailbox) -> None:
    acme = trigger("Acme replies")
    with session_scope() as session:  # a link forced past the app's own check
        project = session.scalars(select(Project).where(Project.name == GLOBEX)).one()
        info = session.scalars(select(Instance).where(Instance.name == "acme-info")).one()
        session.add(ProjectInstance(project_id=project.id, instance_id=info.id,
                                    instance_type=info.type, instance_env=info.env))  # fmt: skip
    globex = trigger("Globex replies", GLOBEX)
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Hello", at(1))
    started = tick(at(3))
    assert ran(started, acme) == ["m1"]
    assert ran(started, globex) == []
    with session_scope(commit=False) as session:
        events = session.scalars(select(TriggerEvent)).all()
        assert {e.client for e in events} == {"acme"}  # nothing kept under Globex
        assert all(o["routine"] != globex for e in events for o in e.outcomes)
        refused = routines.get_routine(session, globex).state
        assert "isn't a connection this client's project can use" in str(refused["error"])


# --- Gmail's history, and when it expires ---


def test_an_expired_history_searches_once_and_runs_nothing_twice(box: Mailbox) -> None:
    ident = trigger("Replies")
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "First", at(1))
    assert ran(tick(at(3)), ident) == ["m1"]
    box.expired = True  # the app was off for a while
    box.arrive("m2", "anna@northwind.example", "Second", at(4))
    assert ran(tick(at(6)), ident) == ["m2"]  # m1 came back in the search: already done
    assert [c[1]["query"] for c in box.calls if c[0] == "search_mail"] == ["newer_than:2d"]
    with session_scope(commit=False) as session:
        cursor = session.scalars(select(TriggerCursor)).one().cursor
    assert cursor["history_id"] == str(box.history)  # where the mailbox is now
    box.expired = False
    box.arrive("m3", "anna@northwind.example", "Third", at(7))
    assert ran(tick(at(9)), ident) == ["m3"]
    assert len([c for c in box.calls if c[0] == "search_mail"]) == 1


def test_an_old_gmail_search_still_narrows_its_routine(box: Mailbox) -> None:
    ident = trigger("Invoices", query="invoice")
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Lunch?", at(1))
    box.arrive("m2", "billing@contoso.example", "Invoice 7", at(1.2))
    assert ran(tick(at(3)), ident) == ["m2"]
    assert outcomes("m1")["Invoices"] == (
        "skipped", 'its Gmail search ("invoice") doesn\'t find it'
    )  # fmt: skip


def test_mail_changes_reads_gmail_s_history(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        None: {"historyId": "205", "nextPageToken": "p2",
               "history": [{"messagesAdded": [{"message": {"id": "a1"}}]}]},
        "p2": {"historyId": "210", "history": [
            {"messagesAdded": [{"message": {"id": "a2"}}, {"message": {"id": "a1"}}]}
        ]},
    }  # fmt: skip
    expired = {"on": False}

    def answer(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/profile"):
            return httpx2.Response(200, json={"historyId": "200"})
        if path.endswith("/history"):
            if expired["on"]:
                return httpx2.Response(
                    404, json={"error": {"message": "Requested entity was not found."}}
                )
            assert request.url.params["startHistoryId"] == "200"
            return httpx2.Response(200, json=pages[request.url.params.get("pageToken")])
        ident = path.rsplit("/", 1)[-1]
        return httpx2.Response(200, json={
            "id": ident, "threadId": "t", "labelIds": ["INBOX"], "internalDate": "1764666000000",
            "snippet": f"Hello from {ident}",
            "payload": {"headers": [{"name": "From", "value": "anna@northwind.example"},
                                    {"name": "Subject", "value": f"About {ident}"}]},
        })  # fmt: skip

    monkeypatch.setattr(google, "transport", httpx2.MockTransport(answer))
    target = Target(
        "acme-info", Env.PROD, None, Secret("x", json.dumps({"access_token": "a"})),
        {"email": ACCOUNT, "access": ["mail_read"]},
    )  # fmt: skip
    handler = google.ADAPTER.tool("mail_changes").handler

    async def changes(**args: Any) -> JSON:
        return await handler(target, **args)

    now = asyncio.run(changes())
    assert (now["history_id"], now["messages"]) == ("200", [])
    found = asyncio.run(changes(since="200"))
    assert found["history_id"] == "210"
    messages: list[JSON] = found["messages"]
    assert [(m["id"], m["subject"], m["preview"]) for m in messages] == [
        ("a1", "About a1", "Hello from a1"), ("a2", "About a2", "Hello from a2"),
    ]  # fmt: skip
    expired["on"] = True
    assert asyncio.run(changes(since="200"))["expired"] is True


# --- Filters ---


def test_filters_say_why_in_plain_words() -> None:
    mail = {"sender": "anna@northwind.example", "subject": "Re: Invoice 42", "text": "Paid today"}
    assert verdict({}, mail).why == "no filters, so every new one runs it"
    assert verdict({"sender": "northwind.example"}, mail).passed
    assert verdict({"sender": "@northwind.example"}, mail).passed
    assert verdict({"sender": "bob@northwind.example, anna@northwind.example"}, mail).passed
    assert verdict({"sender": "@contoso.example"}, mail).why == (
        "the sender (anna@northwind.example) isn't @contoso.example"
    )
    assert verdict({"keyword": "paid"}, mail).why == 'it mentions "paid"'
    paid = {"amount": 120.0}
    assert verdict({"amount_over": 100}, paid).passed
    assert verdict({"amount_over": 500}, paid).why == "the amount (120) isn't over 500"
    assert verdict({"channel": "#sales"}, {"channel": "support"}).why == (
        "it's in #support, not #sales"
    )
    assert checked({"subject": "  invoice ", "keyword": ""}) == {"subject": "invoice"}
    with pytest.raises(RuleViolationError, match="no filter called"):
        checked({"python": "x"})
    with pytest.raises(RuleViolationError, match="a number"):
        checked({"amount_over": "lots"})


def test_a_trigger_s_filters_are_checked_when_saved(box: Mailbox) -> None:
    with pytest.raises(RuleViolationError, match="a number"):
        trigger("Bad", filters={"amount_over": "lots"})
    ident = trigger("Often", every_minutes=0)
    with session_scope(commit=False) as session:
        assert (routines.get_routine(session, ident).event or {})["every_minutes"] == 1


def test_a_cursor_another_process_just_made_is_used(
    box: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two schedulers on one database: the other one wrote this watch's cursor between this
    look's check for it and its save. The save uses that row instead of failing."""
    trigger("Client replies")
    tick(at(0.5))  # the cursor exists now
    seen = {"first": True}
    real = pipeline.cursor_row

    def not_yet(session: Any, watch: Any) -> Any:
        if seen["first"]:
            seen["first"] = False
            return None  # as if the other scheduler's row wasn't committed yet
        return real(session, watch)

    monkeypatch.setattr(pipeline, "cursor_row", not_yet)
    box.arrive("m1", "anna@northwind.example", "Hello", at(1))
    started = tick(at(3))
    assert [s.run.event["message_id"] for s in started if s.run.event] == ["m1"]
    with session_scope(commit=False) as session:
        assert session.scalar(select(func.count()).select_from(TriggerCursor)) == 1
