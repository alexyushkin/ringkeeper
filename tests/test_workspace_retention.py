"""Google Workspace content: 30 days at most, and none once its connection goes
(services.workspace_retention; Google's rules for AI tools)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.models import (
    AuditEvent,
    AuditOutcome,
    Decision,
    DecisionStatus,
    InstanceType,
    MemoryNote,
    Project,
    SessionEvent,
    Setting,
    Task,
    TaskStatus,
    TriggerEvent,
    WorkspaceRead,
)
from ringkeeper.services import cleanup, instances, tasks, workspace_retention
from ringkeeper.vault import get_vault
from tests.helpers import bind, make_instance

NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=31)
RECENT = NOW - timedelta(days=2)
MAIL = "Invoice from Northwind Traders: $400 due Friday"


@pytest.fixture
def mail(task_registry: None) -> None:
    """Acme's Gmail on Google's servers, and its Supabase, both linked to acme-web."""
    del task_registry
    with session_scope() as session:
        make_instance(session, "acme-mail", type=InstanceType.GOOGLE,
                      config={"email": "info@acme.example", "access": ["mail_read"],
                              "route": "mcp"})  # fmt: skip
        make_instance(session, "acme-db", type=InstanceType.SUPABASE)
    bind("acme-web", "acme-mail")
    bind("acme-web", "acme-db")


def _task(session: Session, summary: str, *, finished: datetime, read: bool) -> Task:
    task = tasks.create_task(session, get_settings(), project="acme-web", prompt="Check mail")
    task.status = TaskStatus.SUCCEEDED
    task.finished_at = finished
    task.summary = summary
    worker = task.sessions[0]
    tasks.add_event(session, worker.id, 1, "sdk.user", {"tool_result": MAIL})
    tasks.add_event(session, worker.id, 2, "sdk.assistant", {"text": "done"})
    session.flush()
    session.execute(
        update(SessionEvent).where(SessionEvent.session_id == worker.id, SessionEvent.seq == 1)
        .values(at=finished)
    )  # fmt: skip
    if read:
        session.add(WorkspaceRead(session_id=str(worker.id), connection="acme-mail",
                                  task_id=task.id, first_at=finished,
                                  last_at=finished))  # fmt: skip
    return task


def _audit(session: Session, at: datetime, service: InstanceType, instance: str, tool: str,
           args: dict[str, Any]) -> int:  # fmt: skip
    event = AuditEvent(at=at, project="acme-web", session_id="s-1", token_id="t-1",
                       instance=instance, service=service, tool=tool,
                       outcome=AuditOutcome.EXECUTED, args=args, args_hash="h",
                       result=MAIL)  # fmt: skip
    session.add(event)
    session.flush()
    return event.id


def _decision(session: Session, at: datetime, status: DecisionStatus) -> uuid.UUID:
    decision = Decision(
        project="acme-web", session_id="s-1", token_id="t-1", instance="acme-mail",
        service=InstanceType.GOOGLE, tool="call_google_tool",
        args={"product": "gmail", "name": "send_message", "arguments": {"body": MAIL}},
        args_hash="h", status=status, created_at=at, expires_at=at + timedelta(days=1),
        decided_at=None if status is DecisionStatus.PENDING else at, result=MAIL,
    )  # fmt: skip
    session.add(decision)
    session.flush()
    return decision.id


def _gmail_event(session: Session, at: datetime, source: str = "gmail") -> None:
    session.add(TriggerEvent(client="acme", source=source, connection="acme-mail",
                             type="email.received", external_id=str(uuid.uuid4()),
                             dedupe_key=str(uuid.uuid4()), occurred_at=at,
                             payload={"subject": MAIL}, status="done", created_at=at))  # fmt: skip


def _note(session: Session, task: Task, at: datetime) -> uuid.UUID:
    project = session.scalars(select(Project).where(Project.name == "acme-web")).one()
    note = MemoryNote(project_id=project.id, backend="local", body=f"Northwind owes {MAIL}",
                      source_task=str(task.id), created_at=at)  # fmt: skip
    session.add(note)
    session.flush()
    return note.id


def test_workspace_content_goes_after_30_days_and_nothing_else(mail: None) -> None:
    with session_scope() as session:
        read = _task(session, f"Replied to: {MAIL}", finished=OLD, read=True)
        other = _task(session, "Added the index.", finished=OLD, read=False)
        fresh = _task(session, f"Read: {MAIL}", finished=RECENT, read=True)
        ids = (read.id, other.id, fresh.id)
        read_session, other_session = read.sessions[0].id, other.sessions[0].id
        sent: dict[str, Any] = {"product": "gmail", "name": "send_message", "arguments": {}}
        old_mail = _audit(session, OLD, InstanceType.GOOGLE, "acme-mail", "call_google_tool", sent)
        new_mail = _audit(session, RECENT, InstanceType.GOOGLE, "acme-mail", "send_mail", {})
        old_db = _audit(session, OLD, InstanceType.SUPABASE, "acme-db", "execute", {"sql": "x"})
        old_ads = _audit(session, OLD, InstanceType.GOOGLE, "acme-mail", "analytics_report", {})
        held = _decision(session, OLD, DecisionStatus.EXECUTED)
        waiting = _decision(session, OLD, DecisionStatus.PENDING)
        _gmail_event(session, OLD)
        _gmail_event(session, RECENT)
        _gmail_event(session, OLD, source="stripe")
        gone_note = _note(session, read, OLD)
        kept_note = _note(session, other, OLD)

    with session_scope() as session:
        gone = workspace_retention.expire(session, get_vault(), NOW)
    assert gone.counts["audit_entries"] == 1
    assert gone.counts["approvals"] == 1

    with session_scope() as session:
        by_task = {t.id: t for t in session.scalars(select(Task).where(Task.id.in_(ids)))}
        assert by_task[ids[0]].summary == workspace_retention.EXPIRED
        assert by_task[ids[1]].summary == "Added the index."  # it read no Workspace content
        assert by_task[ids[2]].summary == f"Read: {MAIL}"  # not 30 days yet
        lines = session.execute(select(SessionEvent.session_id, SessionEvent.seq)).tuples().all()
        assert (read_session, 1) not in lines
        assert (read_session, 2) in lines
        assert (other_session, 1) in lines  # the usual 90 days for anything else

        audit_old = session.get_one(AuditEvent, old_mail)
        assert audit_old.args is None
        assert audit_old.result is None
        assert audit_old.redacted_at is not None
        assert (audit_old.tool, audit_old.instance, audit_old.outcome) == (
            "call_google_tool",
            "acme-mail",
            AuditOutcome.EXECUTED,
        )  # who, what and when stay
        assert session.get_one(AuditEvent, new_mail).result == MAIL
        assert session.get_one(AuditEvent, old_db).result == MAIL
        assert session.get_one(AuditEvent, old_ads).result == MAIL  # Analytics isn't Workspace

        assert session.get_one(Decision, held).args == {"removed": workspace_retention.EXPIRED}
        assert session.get_one(Decision, held).result is None
        assert session.get_one(Decision, waiting).result == MAIL  # still waiting: kept for now

        sources = session.scalars(select(TriggerEvent.source)).all()
        assert sorted(sources) == ["gmail", "stripe"]  # the old Gmail one went
        assert session.get(MemoryNote, gone_note) is None
        assert session.get(MemoryNote, kept_note) is not None
        state = session.get(Setting, cleanup.PENDING_STATE_KEY)
        assert state is not None  # the task's saved agent state goes on the next sweep


def test_the_audit_log_takes_only_the_removal(mail: None) -> None:
    with session_scope() as session:
        entry = _audit(session, OLD, InstanceType.GOOGLE, "acme-mail", "send_mail", {"to": "x"})
    with session_scope() as session:
        workspace_retention.expire(session, get_vault(), NOW)
    with session_scope() as session, pytest.raises(DBAPIError, match="append-only"):
        session.execute(text(f"UPDATE audit_events SET outcome = 'refused' WHERE id = {entry}"))  # noqa: S608
    with session_scope() as session, pytest.raises(DBAPIError, match="append-only"):
        session.execute(
            text(f"UPDATE audit_events SET redacted_at = at WHERE id = {entry}")  # noqa: S608
        )  # once only
    with session_scope() as session, pytest.raises(DBAPIError, match="append-only"):
        session.execute(text(f"DELETE FROM audit_events WHERE id = {entry}"))  # noqa: S608
    with session_scope() as session:
        other = _audit(session, RECENT, InstanceType.SUPABASE, "acme-db", "execute", {})
    changed = text(
        "UPDATE audit_events SET args = NULL, result = NULL, tool = 'x', redacted_at = at "
        "WHERE id = :id"
    )  # a removal that changes what was done too
    with session_scope() as session, pytest.raises(DBAPIError, match="append-only"):
        session.execute(changed, {"id": other})


def test_removing_the_connection_takes_its_workspace_content_at_once(mail: None) -> None:
    with session_scope() as session:
        task = _task(session, f"Read: {MAIL}", finished=RECENT, read=True)
        task_id, worker = task.id, task.sessions[0].id
        entry = _audit(session, RECENT, InstanceType.GOOGLE, "acme-mail", "send_mail", {})
        waiting = _decision(session, RECENT, DecisionStatus.PENDING)
        _gmail_event(session, RECENT)
        note = _note(session, task, RECENT)
    with session_scope() as session:
        instances.remove_instance(session, "acme-mail", force=True)
    with session_scope() as session:
        assert session.get_one(Task, task_id).summary == workspace_retention.REMOVED
        assert session.scalar(
            select(func.count()).select_from(SessionEvent).where(
                SessionEvent.session_id == worker, SessionEvent.seq == 1
            )
        ) == 0  # fmt: skip
        assert session.get_one(AuditEvent, entry).args is None
        held = session.get_one(Decision, waiting)
        assert held.status is DecisionStatus.EXPIRED  # its connection is gone: it can't run
        assert held.args == {"removed": workspace_retention.REMOVED}
        assert session.scalar(select(func.count()).select_from(TriggerEvent)) == 0
        assert session.get(MemoryNote, note) is None
        assert session.scalar(select(func.count()).select_from(WorkspaceRead)) == 0


def test_backups_keep_four_weeks_with_workspace_connections(task_registry: None) -> None:
    del task_registry
    with session_scope() as session:
        assert workspace_retention.copies_kept(session, get_vault(), 10) == 10
        make_instance(session, "acme-yt", type=InstanceType.GOOGLE,
                      config={"access": ["youtube_read"]})  # fmt: skip
        assert workspace_retention.copies_kept(session, get_vault(), 10) == 10  # not Workspace
        make_instance(session, "acme-mail", type=InstanceType.GOOGLE,
                      config={"access": ["mail_read"]})  # fmt: skip
        assert workspace_retention.copies_kept(session, get_vault(), 10) == 4
        assert workspace_retention.copies_kept(session, get_vault(), 2) == 2
