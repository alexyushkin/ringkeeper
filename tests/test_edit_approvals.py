"""Editing an approval's text (PR 3): the edited call is a new held call with its own hash,
after every check again, and only its words can change. Then "Remember this for next time?"
for the agent, the project or My memory, and Try it on up to 5 of the routine's past cases.
Fake services and made-up clients."""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ringkeeper.adapters import smtp
from ringkeeper.adapters.base import PlanLimitError, ToolError
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import (
    Agent,
    AuthMode,
    Decision,
    DecisionStatus,
    Instance,
    InstanceType,
    MemoryNote,
    Routine,
    RoutineRun,
    SessionRole,
    Task,
    TaskStatus,
    WorkerSession,
)
from ringkeeper.services import (
    calls,
    decisions,
    holds,
    inbox,
    memory,
    projects,
    recipes,
    trusts,
    try_it,
)
from ringkeeper.services.calls import (
    RefusalError,
    approve,
    edit_held,
    editable_fields,
    run_call,
)
from ringkeeper.vault import Vault, get_vault
from tests.fake_services import FakeSmtp
from tests.test_drafts import (  # noqa: F401 (fixtures)
    ACME,
    server,  # pyright: ignore[reportUnusedImport]
    vault,  # pyright: ignore[reportUnusedImport]
)
from tests.test_web_api import (  # noqa: F401 (fixtures)
    admin,  # pyright: ignore[reportUnusedImport]
    owner,  # pyright: ignore[reportUnusedImport]
    setup_code,  # pyright: ignore[reportUnusedImport]
)

pytestmark = pytest.mark.anyio
MAIL: dict[str, Any] = {
    "to": ["anna@acme.example"], "subject": "Your invoice", "body": "Hi Anna, attached.",
}  # fmt: skip


async def _held() -> str:
    call = ToolCall(ACME, InstanceType.MAILBOX, "send_email", "acme-mail", dict(MAIL))
    answer = await run_call(call, get_vault())
    assert answer["status"] == "held_for_approval"
    return str(answer["decision_id"])


def _decision(ident: str) -> Decision:
    with session_scope() as session:
        found = decisions.get_decision(session, ident)
        session.expunge(found)
        return found


# --- What can be edited ---


def test_only_the_words_are_editable_never_who_or_what() -> None:
    fields = editable_fields({
        "to": ["anna@acme.example"], "subject": "Hi", "body": "Text", "thread_id": "t1",
        "arguments": {"body": "Nested", "recipients": "x@y.example", "id": "42"},
        "list": [{"body": "in a list"}],
    })  # fmt: skip
    assert {f["path"] for f in fields} == {"subject", "body", "arguments.body"}


@pytest.mark.usefixtures("server")
async def test_an_edit_is_a_new_held_call_with_its_own_hash(vault: Vault) -> None:  # noqa: F811
    first = await _held()
    edited = await edit_held(first, {"body": "Hi Anna, the invoice is attached. Thanks!"}, vault)
    old, new = _decision(first), _decision(edited)
    assert new.id != old.id
    assert new.args_hash != old.args_hash
    assert new.status is DecisionStatus.PENDING
    assert new.args == {**MAIL, "body": "Hi Anna, the invoice is attached. Thanks!"}
    assert (new.payload or {})["edited_from"] == first
    assert (new.payload or {})["edited"] == ["body"]
    assert old.status is DecisionStatus.DENIED
    assert (old.payload or {})["replaced_by"] == edited
    with session_scope() as session:  # an edited change always asks
        assert not inbox.trustable(decisions.get_decision(session, edited))
        with pytest.raises(RuleViolationError, match="always asks"):
            trusts.grant(session, decisions.get_decision(session, edited), by="owner")


@pytest.mark.usefixtures("server")
async def test_who_it_goes_to_cant_be_edited(vault: Vault) -> None:  # noqa: F811
    first = await _held()
    with pytest.raises(RuleViolationError, match="Only the text"):
        await edit_held(first, {"to": "someone@else.example"}, vault)
    with pytest.raises(RuleViolationError, match="Nothing changed"):
        await edit_held(first, {"body": MAIL["body"]}, vault)
    assert _decision(first).status is DecisionStatus.PENDING


@pytest.mark.usefixtures("server")
async def test_an_edit_goes_through_every_check_again(vault: Vault) -> None:  # noqa: F811
    first = await _held()
    card = "4242 4242 4242 4242"
    with pytest.raises(RefusalError):
        await edit_held(first, {"body": f"Pay with {card}"}, vault)
    assert _decision(first).status is DecisionStatus.PENDING  # nothing replaced
    with session_scope() as session:
        instance = session.scalars(select(Instance)).one()
        instance.never = ["send_email"]  # on the never list since it was held
    with pytest.raises(RefusalError, match="never"):
        await edit_held(first, {"body": "Hi Anna."}, vault)


@pytest.mark.usefixtures("vault", "server")
async def test_approving_the_edit_sends_the_edited_words(monkeypatch: pytest.MonkeyPatch) -> None:
    outbox = FakeSmtp()

    def any_smtp(*_args: object) -> FakeSmtp:
        return outbox

    monkeypatch.setattr(smtp, "smtp_factory", any_smtp)
    first = await _held()
    edited = await edit_held(first, {"subject": "Invoice 1042"}, get_vault())
    with pytest.raises(RuleViolationError):  # the replaced one can't be approved
        await approve(first, by="owner", vault=get_vault())
    done = await approve(edited, by="owner", vault=get_vault())
    assert done.status is DecisionStatus.EXECUTED, done.error
    [sent] = outbox.sent
    assert sent["Subject"] == "Invoice 1042"
    assert sent["To"] == "anna@acme.example"
    with session_scope() as session:
        rows = [decisions.get_decision(session, first), decisions.get_decision(session, edited)]
        said = holds.report(rows)
    assert "edited it before deciding" in said
    assert "approved as the user edited it (subject) and run" in said


@pytest.mark.usefixtures("server")
async def test_a_decided_one_cant_be_edited(vault: Vault) -> None:  # noqa: F811
    first = await _held()
    with session_scope() as session:
        decisions.deny(session, first, by="owner", reason="no")
    with pytest.raises(RuleViolationError, match="decided already"):
        await edit_held(first, {"body": "Hi."}, vault)


# --- Remember this for next time ---


def _worker(project: str, agent: str | None) -> uuid.UUID:
    with session_scope() as session:
        found = projects.get_project(session, project)
        ident = None
        if agent:
            row = Agent(project_id=found.id, name=agent, instructions="")
            session.add(row)
            session.flush()
            ident = row.id
        task = Task(project=project, prompt="p", status=TaskStatus.RUNNING, max_turns=5,
                    max_runtime_s=60, changed_files=[], auth_mode=AuthMode.API_KEY,
                    agent_id=ident)  # fmt: skip
        session.add(task)
        session.flush()
        return task.id


@pytest.mark.usefixtures("vault")
def test_a_rule_for_one_agent_reaches_only_that_agent() -> None:
    task = _worker("acme-web", "reply-drafter")
    with session_scope() as session:
        found = projects.get_project(session, "acme-web")
        session.add(Agent(project_id=found.id, name="call-prep", instructions=""))
    kept = memory.keep_rule("acme-web", "Sign replies Dana, never Daniel.", "agent",
                            agent="reply-drafter", task=str(task))  # fmt: skip
    assert "reply-drafter" in kept["where"]
    with session_scope() as session:
        project = projects.get_project(session, "acme-web")
        mine = session.scalars(select(Agent).where(Agent.name == "reply-drafter")).one()
        other = session.scalars(select(Agent).where(Agent.name == "call-prep")).one()
        assert "Sign replies Dana" in memory.project_block(session, project, mine)
        assert "Sign replies Dana" not in memory.project_block(session, project, other)
        assert "Sign replies Dana" not in memory.project_block(session, project, None)
        [note] = session.scalars(select(MemoryNote)).all()
        assert (note.for_agent, note.source_task) == ("reply-drafter", str(task))
    with pytest.raises(RuleViolationError, match="already noted"):
        memory.keep_rule("acme-web", "Sign replies Dana, never Daniel.", "agent",
                         agent="reply-drafter")  # fmt: skip


@pytest.mark.usefixtures("vault")
def test_a_project_rule_and_my_memory() -> None:
    memory.keep_rule("acme-web", "Invoices go out on the 1st.", "project")
    with session_scope() as session:
        project = projects.get_project(session, "acme-web")
        assert "Invoices go out on the 1st." in memory.project_block(session, project, None)
    with pytest.raises(RuleViolationError, match="My memory isn't set up"):
        memory.keep_rule("acme-web", "I like short emails.", "mine")
    with pytest.raises(RuleViolationError, match="No named agent"):
        memory.keep_rule("acme-web", "x", "agent", agent=None)


# --- Try it ---


def _routine_with_runs(count: int) -> tuple[Routine, list[RoutineRun]]:
    with session_scope() as session:
        _, [routine] = recipes.add(session, "acme-web", recipes.starters()["daily-digest"],
                                   connections={}, events=[], tz="UTC")  # fmt: skip
        runs: list[RoutineRun] = []
        for n in range(count):
            task = Task(project="acme-web", prompt=f"run {n}", status=TaskStatus.SUCCEEDED,
                        max_turns=5, max_runtime_s=60, changed_files=[],
                        auth_mode=AuthMode.API_KEY)  # fmt: skip
            session.add(task)
            session.flush()
            session.add(WorkerSession(task_id=task.id, ordinal=1, role=SessionRole.WORKER,
                                      status=TaskStatus.SUCCEEDED, prompt="p", state_volume="v",
                                      cost_usd=0.04))  # fmt: skip
            run = RoutineRun(routine_id=routine.id, task_id=task.id, trigger="schedule")
            session.add(run)
            session.flush()
            runs.append(run)
        session.expunge_all()
        return routine, runs


def _held_in(task_id: uuid.UUID) -> str:
    with session_scope() as session:
        worker = WorkerSession(task_id=task_id, ordinal=2, role=SessionRole.WORKER,
                               status=TaskStatus.RUNNING, prompt="p", state_volume="v")  # fmt: skip
        session.add(worker)
        session.flush()
        call = ToolCall(Caller("acme-web", str(worker.id), "t"), InstanceType.MAILBOX,
                        "send_email", "acme-mail", dict(MAIL))  # fmt: skip
        return str(decisions.hold(session, call, "acme-mail").id)


@pytest.mark.usefixtures("vault")
def test_try_it_offers_up_to_five_past_cases_with_the_cost_first() -> None:
    _, runs = _routine_with_runs(7)
    ident = _held_in(runs[-1].task_id or uuid.uuid4())
    with session_scope() as session:
        found = try_it.cases(session, ident)
    assert found["available"] is True
    assert len(found["cases"]) == 5
    assert str(runs[-1].id) not in {c["run_id"] for c in found["cases"]}  # not this one
    assert found["each_usd"] == pytest.approx(0.04)
    assert found["estimate_usd"] == pytest.approx(0.2)
    picked = [c["run_id"] for c in found["cases"][:2]] + [str(uuid.uuid4())]
    with session_scope() as session:
        started = try_it.start(session, get_settings(), ident, picked)
    assert len(started) == 2  # only its own cases
    with session_scope() as session:
        dry = session.scalars(select(RoutineRun).where(RoutineRun.trigger == "dry-run")).all()
        assert len(dry) == 2
        prompts = [session.get(Task, r.task_id) for r in dry]
        assert all(t is not None and "This is a dry run" in t.prompt for t in prompts)


@pytest.mark.usefixtures("vault")
def test_try_it_needs_a_routine() -> None:
    ident = _held_in(_worker("acme-web", None))
    with session_scope() as session:
        assert try_it.cases(session, ident)["available"] is False
        with pytest.raises(RuleViolationError):
            try_it.start(session, get_settings(), ident, [str(uuid.uuid4())])


# --- Through the API ---


@pytest.mark.usefixtures("server")
async def test_the_card_edits_then_keeps_a_rule(owner: TestClient, vault: Vault) -> None:  # noqa: F811
    first = await _held()
    card: dict[str, Any] = owner.get(f"/decisions/{first}").json()
    assert {f["path"] for f in card["editable"]} == {"subject", "body"}
    assert owner.post(f"/decisions/{first}/remember",
                      json={"note": "x", "scope": "project"}).status_code >= 400  # fmt: skip
    edited = owner.post(f"/decisions/{first}/edit", json={"fields": {"body": "Hi Anna!"}})
    assert edited.status_code == 200, edited.text
    new = edited.json()["decision_id"]
    shown = owner.get(f"/decisions/{new}").json()
    assert shown["payload"]["edited_from"] == first
    assert shown["trustable"] is False
    rule = {"note": "Start with Hi and the first name.", "scope": "project"}
    kept = owner.post(f"/decisions/{new}/remember", json=rule)
    assert kept.status_code == 201, kept.text
    assert owner.get(f"/decisions/{new}/try-it").json()["available"] is False  # not a routine


@pytest.mark.usefixtures("server", "vault")
async def test_a_refused_edit_says_why_and_changes_nothing(owner: TestClient) -> None:  # noqa: F811
    first = await _held()
    edit = {"fields": {"body": "Hi Anna, pay with 4242 4242 4242 4242"}}
    refused = owner.post(f"/decisions/{first}/edit", json=edit)
    assert refused.status_code == 422, refused.text
    said = refused.json()["detail"]
    assert said.startswith("Your edit wasn't saved: ")
    assert "card number" in said
    assert "4242" not in said
    assert _decision(first).status is DecisionStatus.PENDING
    with session_scope() as session:
        session.scalars(select(Instance)).one().never = ["send_email"]
    listed = owner.post(f"/decisions/{first}/edit", json={"fields": {"body": "Hi Anna."}})
    assert listed.status_code == 422, listed.text
    assert "never" in listed.json()["detail"]
    assert _decision(first).status is DecisionStatus.PENDING


@pytest.mark.usefixtures("server", "vault")
@pytest.mark.parametrize(
    ("error", "said"),
    [
        (ToolError("the key for this connection can't be read"), "can't be read"),
        (
            PlanLimitError("Your plan doesn't include sending."),
            "Your plan doesn't include sending.",
        ),
    ],
)
async def test_an_edit_the_service_refuses_says_why(
    owner: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    error: ToolError,
    said: str,
) -> None:
    first = await _held()

    async def refuse(*_args: Any) -> str:
        raise error

    monkeypatch.setattr(calls, "edit_held", refuse)
    answer = owner.post(f"/decisions/{first}/edit", json={"fields": {"body": "Hi Anna."}})
    assert answer.status_code == 422, answer.text
    assert said in answer.json()["detail"]
    assert "tell the user" not in answer.json()["detail"]  # that part is for the agent
