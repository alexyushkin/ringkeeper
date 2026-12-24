"""Google Workspace content is kept 30 days at most, and none of it once its connection goes
(Google's rules for AI tools: user data only for the task the user asked for, nothing kept
after they disconnect, and 30 days at most for what's built from it; docs/google.md).

Workspace content is Gmail, Drive, Calendar, Docs, Sheets, Slides, Chat and Tasks, read through
Google's servers or the app's own Google tools, and Gmail over IMAP (services.call_source).
What goes, after 30 days (`expire`, once a day) or at once when the connection is removed
(`forget_connection`):

- the transcripts of sessions that were given it (`workspace_reads`, written by the gateway),
  and their tasks' saved agent state;
- those tasks' summaries, and the prompts of tasks a Gmail or Calendar event started;
- the audit log's arguments and results for Workspace calls: who, what and when stay;
- held approvals' arguments and results for Workspace calls;
- the Gmail and Calendar event log, and what routine runs kept of such an event;
- memory notes those tasks wrote (in Notion, to its trash);
- the morning brief's lines those tasks added (services.brief);
- automatic backups past 4 (they're weekly: services.backup);
- on removal, also its long results still kept for read_more, and its undo copies.

A task still running keeps its transcript until 30 days have passed.
"""

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, null, select, update
from sqlalchemy.orm import Session

from ringkeeper.errors import RingkeeperError
from ringkeeper.models import (
    AuditEvent,
    Decision,
    DecisionStatus,
    Instance,
    InstanceType,
    MemoryNote,
    Project,
    Routine,
    RoutineRun,
    SessionEvent,
    Task,
    TriggerCursor,
    TriggerEvent,
    WorkerSession,
    WorkspaceRead,
)
from ringkeeper.services import call_source
from ringkeeper.vault import Vault

log = logging.getLogger(__name__)

DAYS = 30
BACKUP_COPIES = 4  # weekly: none much older than 4 weeks
READS_KEPT = timedelta(days=60)  # long after anything they point to has gone
SERVICES = (InstanceType.GOOGLE, InstanceType.GMAIL, InstanceType.MAILBOX)
GMAIL_SOURCE = "gmail"
# Event sources that read Workspace content: their event log and what runs kept of it go too.
WORKSPACE_SOURCES = (GMAIL_SOURCE, "calendar")
EXPIRED = "Removed after 30 days: Google Workspace content (Google's rules for AI tools)."
REMOVED = "Removed with its Google connection (Google's rules for AI tools)."
TERMINAL = (
    DecisionStatus.DENIED, DecisionStatus.EXECUTED, DecisionStatus.FAILED,
    DecisionStatus.EXPIRED, DecisionStatus.ANSWERED, DecisionStatus.APPROVED,
)  # fmt: skip


@dataclass
class Gone:
    """What a pass removed, by kind."""

    counts: dict[str, int] = field(default_factory=dict[str, int])

    def add(self, kind: str, count: int) -> None:
        if count:
            self.counts[kind] = self.counts.get(kind, 0) + count

    def __bool__(self) -> bool:
        return bool(self.counts)


def _gmail_mailboxes(session: Session, vault: Vault | None) -> set[str]:
    """Mailbox connections on Gmail's servers: their content is Workspace content too."""
    if vault is None:
        return set()
    found: set[str] = set()
    for name, ref in session.execute(
        select(Instance.name, Instance.secret_ref).where(Instance.type == InstanceType.MAILBOX)
    ).tuples():
        if call_source._is_gmail(_secret(vault, ref)):  # pyright: ignore[reportPrivateUsage]
            found.add(name)
    return found


def _secret(vault: Vault, ref: str) -> str:
    try:
        return vault.resolve(ref).reveal()
    except RingkeeperError:  # unreadable: not known to be Gmail
        return ""


def is_workspace(
    service: InstanceType | None, tool: str | None, args: dict[str, Any] | None,
    instance: str | None, mailboxes: set[str],
) -> bool:  # fmt: skip
    if service is InstanceType.MAILBOX:
        return (instance or "") in mailboxes
    return call_source.product_of(service, tool or "", dict(args or {}))[1]


def has_workspace(session: Session, vault: Vault | None) -> bool:
    """A connection that can reach Workspace content: backups are kept 4 weeks at most then."""
    for kind, config in session.execute(
        select(Instance.type, Instance.config).where(Instance.type.in_(SERVICES))
    ).tuples():
        if kind is InstanceType.GMAIL:
            return True
        if kind is InstanceType.GOOGLE:
            access = cast(list[str], (config or {}).get("access") or [])
            prefixes = tuple(call_source._BY_ACCESS)  # pyright: ignore[reportPrivateUsage]
            if any(str(key).startswith(prefixes) for key in access):
                return True
    return bool(_gmail_mailboxes(session, vault))


def copies_kept(session: Session, vault: Vault | None, keep: int) -> int:
    """How many automatic backups to keep: 4 at most (4 weeks) with Workspace connections."""
    return min(keep, BACKUP_COPIES) if has_workspace(session, vault) else keep


def expire(session: Session, vault: Vault | None, now: datetime | None = None) -> Gone:
    """Once a day: everything Workspace-made older than 30 days."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=DAYS)
    gone = _purge(session, vault, now, EXPIRED, cutoff=cutoff, connection=None)
    old = cast(
        CursorResult[Any],
        session.execute(delete(WorkspaceRead).where(WorkspaceRead.last_at < now - READS_KEPT)),
    )
    gone.add("reads", int(old.rowcount or 0))
    return gone


def forget_connection(
    session: Session, vault: Vault | None, name: str, now: datetime | None = None
) -> Gone:
    """Its connection is going: everything of it, whatever its age. Before the row goes, while
    its secret can still say whether a mailbox is Gmail."""
    from ringkeeper.services import continuations, undo  # noqa: PLC0415 (no cycle at import)

    now = now or datetime.now(UTC)
    gone = _purge(session, vault, now, REMOVED, cutoff=None, connection=name)
    gone.add("kept_results", continuations.forget_connection(name))
    gone.add("undo", undo.remove_connection(name))
    session.execute(
        delete(TriggerCursor).where(
            TriggerCursor.connection == name, TriggerCursor.source.in_(WORKSPACE_SOURCES)
        )
    )
    running = _running_tasks(session, name)
    left = delete(WorkspaceRead).where(WorkspaceRead.connection == name)
    if running:  # their reads stay, so their transcripts still go in 30 days
        left = left.where(
            (WorkspaceRead.task_id.is_(None)) | (WorkspaceRead.task_id.not_in(running))
        )
    session.execute(left)
    if gone:
        log.info("removed %s's Google Workspace content: %s", name, gone.counts)
    return gone


def _running_tasks(session: Session, name: str) -> set[uuid.UUID]:
    from ringkeeper.services.cleanup import ACTIVE  # noqa: PLC0415 (no cycle at import)

    ids = _read_tasks(session, name)
    if not ids:
        return set()
    return set(session.scalars(select(Task.id).where(Task.id.in_(ids), Task.status.in_(ACTIVE))))


def _read_tasks(session: Session, connection: str | None) -> set[uuid.UUID]:
    query = select(WorkspaceRead.task_id).where(WorkspaceRead.task_id.is_not(None))
    if connection is not None:
        query = query.where(WorkspaceRead.connection == connection)
    return {t for t in session.scalars(query) if t is not None}


def _read_sessions(session: Session, connection: str | None) -> set[uuid.UUID]:
    query = select(WorkspaceRead.session_id)
    if connection is not None:
        query = query.where(WorkspaceRead.connection == connection)
    found: set[uuid.UUID] = set()
    for text in session.scalars(query):
        try:
            found.add(uuid.UUID(text))
        except ValueError:  # a pass's session: the AI app keeps its own transcript
            continue
    return found


def _gmail_routines(session: Session, connection: str | None) -> list[uuid.UUID]:
    found: list[uuid.UUID] = []
    for ident, event in session.execute(select(Routine.id, Routine.event)).tuples():
        said: dict[str, Any] = event or {}
        if said.get("source") not in WORKSPACE_SOURCES:
            continue
        if connection is None or said.get("connection") == connection:
            found.append(ident)
    return found


def _purge(
    session: Session, vault: Vault | None, now: datetime, note: str, *,
    cutoff: datetime | None, connection: str | None,
) -> Gone:  # fmt: skip
    gone = Gone()
    sessions = _read_sessions(session, connection)
    tasks = _read_tasks(session, connection)
    from_gmail = _gmail_runs(session, gone, cutoff, connection)
    if sessions:
        lines = delete(SessionEvent).where(SessionEvent.session_id.in_(sessions))
        if cutoff is not None:
            lines = lines.where(SessionEvent.at < cutoff)
        done = cast(CursorResult[Any], session.execute(lines))
        gone.add("transcript_lines", int(done.rowcount or 0))
    mailboxes = _gmail_mailboxes(session, vault)
    gone.add("audit_entries", _redact_audit(session, now, cutoff, connection, mailboxes))
    gone.add("approvals", _redact_decisions(session, now, note, cutoff, connection, mailboxes))
    events = delete(TriggerEvent).where(TriggerEvent.source.in_(WORKSPACE_SOURCES))
    if connection is not None:
        events = events.where(TriggerEvent.connection == connection)
    if cutoff is not None:
        events = events.where(TriggerEvent.created_at < cutoff)
    done = cast(CursorResult[Any], session.execute(events))
    gone.add("gmail_events", int(done.rowcount or 0))
    _clear_tasks(session, gone, note, tasks, from_gmail, cutoff)
    gone.add("memory_notes", _forget_notes(session, tasks | from_gmail, cutoff))
    from ringkeeper.services import brief  # noqa: PLC0415 (no cycle at import)

    gone.add("brief_lines", brief.forget(session, tasks | from_gmail, cutoff))
    if connection is not None:
        gone.add("brief_lines", brief.forget_connection(session, connection))
    return gone


def _gmail_runs(
    session: Session, gone: Gone, cutoff: datetime | None, connection: str | None
) -> set[uuid.UUID]:
    """What routine runs kept of a Gmail event goes; returns the tasks those runs started."""
    routines = _gmail_routines(session, connection)
    if not routines:
        return set()
    query = select(RoutineRun).where(RoutineRun.routine_id.in_(routines))
    if cutoff is not None:
        query = query.where(RoutineRun.created_at < cutoff)
    tasks: set[uuid.UUID] = set()
    cleared = 0
    for run in session.scalars(query):
        if run.event is not None:
            run.event = None
            cleared += 1
        if run.task_id is not None:
            tasks.add(run.task_id)
    gone.add("routine_runs", cleared)
    return tasks


def _redact_audit(
    session: Session, now: datetime, cutoff: datetime | None, connection: str | None,
    mailboxes: set[str],
) -> int:  # fmt: skip
    """Content out of the audit log: the one change its guard takes (migration 0050)."""
    query = select(AuditEvent).where(
        AuditEvent.redacted_at.is_(None), AuditEvent.service.in_(SERVICES)
    )
    if cutoff is not None:
        query = query.where(AuditEvent.at < cutoff)
    if connection is not None:
        query = query.where(AuditEvent.instance == connection)
    found = [
        (event.id, event.reason)
        for event in session.scalars(query)
        if is_workspace(event.service, event.tool, event.args, event.instance, mailboxes)
    ]
    for ident, reason in found:
        repeats = bool(reason and reason.startswith("dry run"))  # it says the arguments
        session.execute(
            update(AuditEvent).where(AuditEvent.id == ident).values(
                args=null(), result=None, redacted_at=now,
                **({"reason": None} if repeats else {}),
            )
        )  # fmt: skip
    session.expire_all()
    return len(found)


def _redact_decisions(
    session: Session, now: datetime, note: str, cutoff: datetime | None,
    connection: str | None, mailboxes: set[str],
) -> int:  # fmt: skip
    query = select(Decision).where(Decision.service.in_(SERVICES))
    if cutoff is not None:
        query = query.where(Decision.created_at < cutoff, Decision.status.in_(TERMINAL))
    if connection is not None:
        query = query.where(Decision.instance == connection)
    count = 0
    for decision in session.scalars(query):
        args: dict[str, Any] = decision.args or {}
        if "removed" in args and len(args) == 1:
            continue  # done already
        if not is_workspace(decision.service, decision.tool, args, decision.instance, mailboxes):
            continue
        if decision.status is DecisionStatus.PENDING:  # its connection is going: it can't run
            decision.status = DecisionStatus.EXPIRED
            decision.decided_at = now
            decision.reason = note
        decision.args = {"removed": note}
        decision.result = None
        decision.error = None
        count += 1
    session.flush()
    return count


def _clear_tasks(
    session: Session, gone: Gone, note: str, read: set[uuid.UUID], from_gmail: set[uuid.UUID],
    cutoff: datetime | None,
) -> None:  # fmt: skip
    from ringkeeper.services import cleanup  # noqa: PLC0415 (no cycle at import)

    ids = read | from_gmail
    if not ids:
        return
    query = select(Task).where(Task.id.in_(ids))
    if cutoff is not None:
        query = query.where(Task.finished_at.is_not(None), Task.finished_at < cutoff)
    finished: list[Task] = []
    count = 0
    for task in session.scalars(query):
        if task.status in cleanup.ACTIVE:
            continue
        finished.append(task)
        changed = False
        for name in ("summary", "outcome", "partly_done"):
            if getattr(task, name) not in (None, note):
                setattr(task, name, note)
                changed = True
        if task.id in from_gmail:  # its prompt has the email in it
            if task.prompt != note:
                task.prompt, task.worker_prompt, changed = note, None, True
            for worker in session.scalars(
                select(WorkerSession).where(WorkerSession.task_id == task.id)
            ):
                worker.prompt = note
        count += changed
    gone.add("tasks", count)
    cleanup.queue_state(session, finished)  # their agents' saved transcripts


def _forget_notes(session: Session, tasks: Iterable[uuid.UUID], cutoff: datetime | None) -> int:
    from ringkeeper.services import memory  # noqa: PLC0415 (no cycle at import)

    names = [str(t) for t in tasks]
    if not names:
        return 0
    query = select(MemoryNote).where(MemoryNote.source_task.in_(names))
    if cutoff is not None:
        query = query.where(MemoryNote.created_at < cutoff)
    count = 0
    for note in session.scalars(query):
        if note.external_id and not _trashed(session, memory, note):
            continue  # Notion didn't take it: tried again tomorrow
        session.delete(note)
        count += 1
    return count


def _trashed(session: Session, memory: Any, note: MemoryNote) -> bool:
    """A note kept in Notion goes to Notion's trash first, or a sync would bring it back."""
    from ringkeeper.services import notion_api  # noqa: PLC0415

    project = session.get(Project, note.project_id) if note.project_id else None
    if project is not None:
        saved = cast(dict[str, Any], memory.settings_of(project).get("notion") or {})
    elif note.backend == memory.MINE:  # My memory, the owner's own
        saved = cast(dict[str, Any], memory.mine_settings(session))
    else:  # notes shared across clients
        saved = cast(dict[str, Any], memory.shared_settings(session))
    if not saved.get("connection"):
        return False
    try:
        token = memory._token(session, str(saved["connection"]))
        notion_api.trash(token, str(note.external_id))
    except Exception:
        log.warning("couldn't send memory note %s to Notion's trash", note.id)
        return False
    return True
