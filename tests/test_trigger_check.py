"""Check match, the dry run, the event log and a trigger's numbers (services.triggers.check,
services.dry_run): the latest real event and why it would or wouldn't run, for free; a run
on it where every change is refused and said; and what each event did."""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from sqlalchemy import select

from ringkeeper.adapters import vendor
from ringkeeper.api import routines_routes
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import (
    AuditEvent,
    AuditOutcome,
    AuthMode,
    InstanceType,
    RoutineRun,
    SessionRole,
    Task,
    TaskStatus,
    WorkerSession,
)
from ringkeeper.services import dry_run, routines
from ringkeeper.services.calls import RefusalError, run_call
from ringkeeper.services.routines import TEMPLATES, RoutineIn
from ringkeeper.vault import get_vault
from tests.helpers import bind, make_instance
from tests.test_trigger_pipeline import ACME, Mailbox, at, box, tick, trigger

__all__ = ["box"]  # the fixture, shared with test_trigger_pipeline


def checked(ident: str) -> dict[str, Any]:
    return asyncio.run(routines_routes.check_match(ident))


# --- Check match ---


def test_check_match_shows_the_newest_event_that_would_run_and_why(box: Mailbox) -> None:
    replies = trigger("Client replies", filters={"sender": "@northwind.example"})
    box.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal", at(-60))
    box.arrive("m2", "Billing <billing@contoso.example>", "Invoice 42", at(-30))
    look = checked(replies)
    assert look["found"] is True
    assert look["passes"] is True
    assert look["why"] == "the sender is @northwind.example"
    assert look["what"] == "An email from Anna <anna@northwind.example>: Re: the proposal"
    assert look["note"] == "The latest from the account itself."
    # Free: it read the mailbox through the gateway's reads, and nothing ran.
    assert [c[0] for c in box.calls] == ["search_mail"]
    with session_scope(commit=False) as session:
        assert session.scalars(select(Task)).all() == []
        assert session.scalars(select(RoutineRun)).all() == []


def test_check_match_says_why_the_newest_wouldnt_run(box: Mailbox) -> None:
    invoices = trigger("Invoices", filters={"subject": "invoice"})
    box.arrive("m1", "Anna <anna@northwind.example>", "Lunch?", at(-10))
    look = checked(invoices)
    assert (look["found"], look["passes"]) == (True, False)
    assert look["why"] == 'the subject doesn\'t contain "invoice"'


def test_check_match_with_nothing_there_says_so(box: Mailbox) -> None:
    look = checked(trigger("Anything"))
    assert look == {**look, "found": False,
                    "why": "Nothing has happened yet that this trigger would see."}  # fmt: skip


def test_check_match_says_when_it_wont_run_now(box: Mailbox) -> None:
    ident = trigger("Paused one")
    with session_scope() as session:
        routines.set_paused(session, ident, True)
    box.arrive("m1", "anna@northwind.example", "Hello", at(-5))
    assert checked(ident)["note"].endswith("It won't run now: the routine is paused.")


def test_only_an_event_routine_can_be_checked(box: Mailbox) -> None:
    del box
    data = RoutineIn("Daily", "mailer", "x", "schedule", schedule={"every": "day", "time": "08:00"})
    with session_scope() as session:
        made = str(routines.create_routine(session, ACME, data, tz="UTC").id)
    with pytest.raises(RuleViolationError, match="when something happens has events"):
        checked(made)


# --- The dry run ---


def test_a_dry_run_runs_on_the_checked_event_and_isnt_counted(box: Mailbox) -> None:
    ident = trigger("Client replies")
    with session_scope() as session:
        routines.set_paused(session, ident, True)  # a dry run works while it's off
    box.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal", at(-5))
    started = asyncio.run(routines_routes.dry_run_routine(ident))
    assert started["task_id"] is not None
    assert started["what"] == "An email from Anna <anna@northwind.example>: Re: the proposal"
    with session_scope(commit=False) as session:
        run = session.scalars(select(RoutineRun)).one()
        task = session.get(Task, run.task_id)
        assert task is not None
        assert run.trigger == dry_run.TRIGGER
        assert run.event_key is None  # the real event can still run it later
        assert task.prompt.endswith(dry_run.NOTE)
        assert dry_run.from_task(session, task)
        routine = routines.get_routine(session, ident)
        assert routines.runs_today(session, routine, datetime.now(UTC)) == 0


def test_a_dry_run_needs_an_event(box: Mailbox) -> None:
    with pytest.raises(RuleViolationError, match="Nothing has happened yet"):
        asyncio.run(routines_routes.dry_run_routine(trigger("Empty")))


@pytest.fixture
def lemon(box: Mailbox) -> Iterator[list[httpx2.Request]]:
    """Acme's Lemon Squeezy, through the gateway, and a dry run's worker session."""
    del box
    sent: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json={"data": []})

    before = vendor.transport
    vendor.transport = httpx2.MockTransport(handle)
    ref = "file://acme/lemon"
    get_vault().store(ref, json.dumps({"vendor": "lemonsqueezy", "api_key": "lsk-not-real"}))
    with session_scope() as session:
        make_instance(session, "acme-lemon", type=InstanceType.VENDOR, secret_ref=ref,
                      config={"vendor": "lemonsqueezy"})  # fmt: skip
    bind(ACME, "acme-lemon")
    yield sent
    vendor.transport = before


def worker(trigger_kind: str) -> str:
    """A worker session of a routine's run of this kind (a dry run, or a real one)."""
    ident = trigger("Billing")
    with session_scope() as session:
        task = Task(project=ACME, prompt="p", status=TaskStatus.RUNNING, max_turns=5,
                    max_runtime_s=60, changed_files=[], auth_mode=AuthMode.API_KEY)  # fmt: skip
        session.add(task)
        session.flush()
        session.add(RoutineRun(routine_id=routines.get_routine(session, ident).id,
                               trigger=trigger_kind, task_id=task.id))  # fmt: skip
        row = WorkerSession(task_id=task.id, ordinal=1, role=SessionRole.WORKER,
                            status=TaskStatus.RUNNING, prompt="p", state_volume="v")  # fmt: skip
        session.add(row)
        session.flush()
        return str(row.id)


def lemon_call(session_id: str, operation: str, **args: Any) -> Any:
    caller = Caller(ACME, session_id, "token-1")
    made = ToolCall(caller, InstanceType.VENDOR, "call_operation", "acme-lemon",
                    {"operation": operation, **args})  # fmt: skip
    return asyncio.run(run_call(made, get_vault()))


def test_a_dry_run_reads_and_every_change_is_refused_with_what_it_would_do(
    lemon: list[httpx2.Request],
) -> None:
    session_id = worker(dry_run.TRIGGER)
    lemon_call(session_id, "lemonsqueezy.list_stores")  # reading runs
    assert len(lemon) == 1
    body = {"data": {"type": "customers", "attributes": {"name": "Anna"}}}
    with pytest.raises(RefusalError) as refused:
        lemon_call(session_id, "lemonsqueezy.create_customer", body=body)
    said = str(refused.value)
    assert said.startswith("Dry run, so nothing was changed: it would have run "
                           "lemonsqueezy.create_customer on acme-lemon with ")  # fmt: skip
    assert '"Anna"' in said
    assert len(lemon) == 1  # nothing reached Lemon Squeezy
    with session_scope(commit=False) as session:
        audit = session.scalars(
            select(AuditEvent).where(AuditEvent.outcome == AuditOutcome.REFUSED)
        ).one()
        assert str(audit.reason).startswith("dry run: would have run lemonsqueezy.create_customer")
        assert session.scalars(select(Task).where(Task.prompt == "p")).one() is not None


def test_a_real_runs_change_still_waits_for_approval(lemon: list[httpx2.Request]) -> None:
    session_id = worker("event")
    body = {"data": {"type": "customers", "attributes": {"name": "Anna"}}}
    held = lemon_call(session_id, "lemonsqueezy.create_customer", body=body)
    assert "approval" in json.dumps(held).lower()
    assert lemon == []


# --- The event log and the numbers ---


def test_the_event_log_says_what_each_event_did_and_why(box: Mailbox) -> None:
    replies = trigger("Client replies", filters={"sender": "@northwind.example"})
    tick(at(0.5))
    box.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal", at(1))
    box.arrive("m2", "Billing <billing@contoso.example>", "Invoice 42", at(1.5))
    tick(at(3))
    with session_scope(commit=False) as session:
        routine = routines.get_routine(session, replies)
        log = routines_routes.check.log_of(session, routine)
        numbers = routines_routes.check.numbers(session, routine)
    assert [(e["what"], e["result"], e["why"]) for e in log] == [
        ("An email from Billing <billing@contoso.example>: Invoice 42", "skipped",
         "the sender (billing@contoso.example) isn't @northwind.example"),
        ("An email from Anna <anna@northwind.example>: Re: the proposal", "ran",
         "the sender is @northwind.example"),
    ]  # fmt: skip
    assert log[1]["task"] is not None
    assert numbers["event_runs"] == 1
    assert numbers["fired_at"] is not None
    assert numbers["looked_at"] == at(3).isoformat()
    assert numbers["error"] is None


def test_another_clients_routine_doesnt_see_this_log(box: Mailbox) -> None:
    trigger("Client replies")
    tick(at(0.5))
    box.arrive("m1", "anna@northwind.example", "Hello", at(1))
    tick(at(3))
    data = RoutineIn("Theirs", "mailer", "x", "event", event={"source": "website",
                     "url": "https://globex.example"})  # fmt: skip
    with session_scope() as session:
        theirs = routines.create_routine(session, "globex-portal", data, tz="UTC")
        assert routines_routes.check.log_of(session, theirs) == []


# --- Templates ---


GMAIL_TEMPLATES = [
    k for k, t in TEMPLATES.items() if t["trigger"] == "event" and t["event"]["source"] == "gmail"
]


@pytest.mark.parametrize("key", GMAIL_TEMPLATES)
def test_every_event_template_saves_as_it_is(box: Mailbox, key: str) -> None:
    del box
    template = dict(TEMPLATES[key])
    event = {**template["event"], "connection": "acme-info"}
    data = RoutineIn(template["name"], "mailer", template["prompt"], "event", event=event,
                     max_runs_per_hour=template.get("max_runs_per_hour"),
                     notify=template.get("notify", "app"))  # fmt: skip
    with session_scope() as session:
        assert routines.create_routine(session, ACME, data, tz="UTC").name == template["name"]
