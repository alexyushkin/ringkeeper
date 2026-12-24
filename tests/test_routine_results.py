"""Is a routine worth keeping (PR 4): what became of its approvals over 30 days (accepted as
is, edited, denied, ignored), its runs and cost, and a suggestion to take a look below half
accepted after at least 10. Nothing is ever paused by it. Made-up clients, a fixed clock."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ringkeeper.db import session_scope
from ringkeeper.models import (
    AuthMode,
    Decision,
    DecisionKind,
    DecisionStatus,
    InstanceType,
    Routine,
    RoutineRun,
    SessionRole,
    Task,
    TaskStatus,
    WorkerSession,
)
from ringkeeper.services import recipes, routine_results
from tests.helpers import make_project
from tests.test_web_api import (  # noqa: F401 (fixtures)
    admin,  # pyright: ignore[reportUnusedImport]
    owner,  # pyright: ignore[reportUnusedImport]
    setup_code,  # pyright: ignore[reportUnusedImport]
)

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _routine(tmp_path: Path) -> uuid.UUID:
    with session_scope() as session:
        make_project(session, "acme-web", owner="acme", workspace_path=str(tmp_path))
    with session_scope() as session:
        _, [routine] = recipes.add(session, "acme-web", recipes.starters()["daily-digest"],
                                   connections={}, events=[], tz="UTC")  # fmt: skip
        return routine.id


def _run(routine: uuid.UUID, at: datetime, cost: float | None = 0.05) -> uuid.UUID:
    with session_scope() as session:
        task = Task(project="acme-web", prompt="run", status=TaskStatus.SUCCEEDED, max_turns=5,
                    max_runtime_s=60, changed_files=[], auth_mode=AuthMode.API_KEY,
                    created_at=at)  # fmt: skip
        session.add(task)
        session.flush()
        session.add(WorkerSession(task_id=task.id, ordinal=1, role=SessionRole.WORKER,
                                  status=TaskStatus.SUCCEEDED, prompt="p", state_volume="v",
                                  cost_usd=cost))  # fmt: skip
        session.add(RoutineRun(routine_id=routine, task_id=task.id, trigger="schedule",
                               created_at=at))  # fmt: skip
        return task.id


def _held(task: uuid.UUID, status: DecisionStatus, **fields: Any) -> uuid.UUID:
    at = NOW - timedelta(days=1)
    with session_scope() as session:
        decision = Decision(
            kind=DecisionKind.APPROVE, status=status, project="acme-web", session_id="s",
            token_id="t", instance="acme-mail", service=InstanceType.MAILBOX, tool="send_email",
            args={"body": "Hi"}, args_hash="h", task_id=task, created_at=at,
            expires_at=at + timedelta(days=1),
            decided_at=None if status is DecisionStatus.PENDING else at, **fields,
        )  # fmt: skip
        session.add(decision)
        session.flush()
        return decision.id


def _results(routine: uuid.UUID) -> routine_results.Results:
    with session_scope() as session:
        return routine_results.for_routines(session, [routine], NOW)[routine]


def test_each_approval_counts_once_by_what_you_did(database_url: str, tmp_path: Path) -> None:
    del database_url
    routine = _routine(tmp_path)
    task = _run(routine, NOW - timedelta(days=2), cost=0.10)
    for _ in range(3):
        _held(task, DecisionStatus.EXECUTED)
    _held(task, DecisionStatus.FAILED)  # approved as is; the service failed
    replaced = _held(task, DecisionStatus.DENIED, reason="Replaced by the version you edited")
    _held(task, DecisionStatus.EXECUTED, payload={"edited_from": str(replaced)})
    with session_scope() as session:
        row = session.get(Decision, replaced)
        assert row is not None
        row.payload = {"replaced_by": "x"}
    _held(task, DecisionStatus.DENIED, reason="not now")
    _held(task, DecisionStatus.DENIED)
    _held(task, DecisionStatus.EXPIRED)
    _held(task, DecisionStatus.DENIED, reason="task stopped")  # not a verdict on its work
    _held(task, DecisionStatus.PENDING)  # not decided yet
    old = _run(routine, NOW - timedelta(days=31), cost=9.0)  # outside the 30 days
    _held(old, DecisionStatus.DENIED)
    _run(routine, NOW - timedelta(days=3), cost=None)  # a run with no cost said
    found = _results(routine)
    assert (found.accepted, found.edited, found.denied, found.ignored) == (4, 1, 2, 1)
    assert found.total == 8
    assert found.runs == 2
    assert found.cost_usd == pytest.approx(0.10)
    assert found.review is False  # fewer than 10 results


def test_a_look_is_suggested_below_half_after_ten(database_url: str, tmp_path: Path) -> None:
    del database_url
    routine = _routine(tmp_path)
    task = _run(routine, NOW - timedelta(days=1))
    for _ in range(4):
        _held(task, DecisionStatus.EXECUTED)
    for _ in range(6):
        _held(task, DecisionStatus.DENIED, reason="too long")
    found = _results(routine)
    assert (found.total, found.review) == (10, True)
    assert found.out()["accepted_share"] == 0.4
    _held(task, DecisionStatus.EXECUTED)  # 5 of 11: still below half
    assert _results(routine).review is True
    _held(task, DecisionStatus.EXECUTED)  # 6 of 12: half, not below
    assert _results(routine).review is False
    with session_scope() as session:  # it never pauses anything itself
        row = session.get(Routine, routine)
        assert row is not None
        assert row.paused is True  # as the recipe left it: paused until turned on
        row.paused = False
    for _ in range(10):
        _held(task, DecisionStatus.EXPIRED)
    assert _results(routine).review is True
    with session_scope() as session:
        row = session.get(Routine, routine)
        assert row is not None
        assert row.paused is False


def test_a_routine_with_nothing_to_approve_has_no_share(database_url: str, tmp_path: Path) -> None:
    del database_url
    routine = _routine(tmp_path)
    _run(routine, NOW - timedelta(days=1))
    found = _results(routine).out()
    assert (found["total"], found["accepted_share"], found["review"]) == (0, None, False)
    assert found["runs"] == 1


def test_the_routine_page_shows_them(owner: TestClient, tmp_path: Path) -> None:  # noqa: F811
    routine = _routine(tmp_path)
    task = _run(routine, datetime.now(UTC) - timedelta(days=1))
    _held(task, DecisionStatus.EXECUTED)
    shown = owner.get(f"/routines/{routine}").json()["results"]
    assert (shown["accepted"], shown["total"], shown["days"]) == (1, 1, 30)
    listed = owner.get("/routines").json()
    assert listed[0]["results"]["runs"] == 1
