"""The morning brief: one page for today, across every client, cleared in a few minutes.

Five sections, in order:

- **Waiting for you**: every approval and question still open.
- **Today's meetings**, **Replies drafted** and **Promises due**: lines each client's own agents
  put here with `add_to_brief` (the memory server), from that client's own connections. A line
  is pinned to the worker token's project, so it can only ever be that client's, and it needs a
  link to where it came from, on a site of one of that agent's connections.
- **Went wrong**: tasks that failed or weren't done in the last day, connections that stopped
  working, watches that can't look, clients over their cap, and what an agent said it couldn't
  read. So a broken connection never looks like a quiet day.

Building it is plain code over what's stored: no model runs, nothing is read from a service,
and nothing is sent, booked or changed. Each line has a link (the app's own page for it, or
its source), and Done or Snooze hides it (`brief_marks`). Lines and marks are kept 30 days at
most, and lines from Google Workspace content go with it (services.workspace_retention).

Text in a line came from an agent reading a client's email, calendar or call notes: it's shown
to the owner as it is and never given to a model from here.
"""

import hashlib
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ringkeeper.calls import Caller
from ringkeeper.config import Settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import (
    BriefItem,
    BriefMark,
    Decision,
    DecisionStatus,
    Instance,
    InstanceType,
    Project,
    ProjectInstance,
    Routine,
    Task,
    TaskStatus,
    TriggerCursor,
    WorkerSession,
    WorkspaceRead,
)
from ringkeeper.scrub import scrub
from ringkeeper.services import (
    agents,
    bindings,
    client_month,
    clients,
    dry_run,
    inbox,
    setup_check,
    tasks,
    titles,
)
from ringkeeper.wording import plain

Kind = Literal["meeting", "reply", "promise", "cant_read"]
KINDS: tuple[str, ...] = ("meeting", "reply", "promise", "cant_read")
SECTIONS: tuple[tuple[str, str], ...] = (
    ("waiting", "Waiting for you"),
    ("meetings", "Today's meetings"),
    ("replies", "Replies drafted"),
    ("promises", "Promises due"),
    ("wrong", "Went wrong"),
)
KEPT_DAYS = 30
WINDOW = timedelta(days=1)  # what went wrong, and replies drafted: the last day
TO_CONFIRM = timedelta(days=7)  # a promise not confirmed in a week drops off the brief
TITLE_MOST = 200
WHY_MOST = 300
# What failed: every ending that's a problem but "not done", which is said apart (digest).
FAILED = frozenset({TaskStatus.FAILED, TaskStatus.TIMED_OUT, TaskStatus.BUDGET_EXCEEDED})
KEY = re.compile(r"^(decision|task|item|connection|routine|cursor|cap):[\w.:@-]{1,300}$")
# Where a connection's own pages are, besides its own address: a link from Gmail is on
# mail.google.com, a Google account's connection has no address of its own.
SITES: dict[InstanceType, tuple[str, ...]] = {
    InstanceType.GOOGLE: ("google.com",),
    InstanceType.GMAIL: ("google.com",),
}
ALSO: dict[str, tuple[str, ...]] = {  # one service's pages on its other sites
    "microsoft.com": ("office.com", "office365.com", "live.com", "outlook.com"),
    "google.com": ("googleusercontent.com",),
}

NO_SOURCE = (
    "Every line in the brief needs a link to where it came from: the email, event or call "
    "note, on the site of one of your connections ({sites}). Nothing was added. Call "
    "add_to_brief again with its source."
)


# --- Adding a line (the memory server's add_to_brief) ---


def _site(host: str) -> str:
    """The registrable part of a host, as people say it: mail.google.com is google.com."""
    parts = host.lower().strip(".").split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def _usable(session: Session, project: Project, session_id: str | None) -> list[Instance]:
    """The connections this caller may use: the agent's, or the project's."""
    agent = agents.for_worker_session(session, session_id)
    linked = session.scalars(
        select(Instance)
        .join(ProjectInstance, ProjectInstance.instance_id == Instance.id)
        .where(ProjectInstance.project_id == project.id)
    ).all()
    return [
        i for i in linked
        if not bindings.crosses_clients(project, i)
        and (agent is None or i.name in agent.connections)
    ]  # fmt: skip


def sites_of(instances: list[Instance]) -> set[str]:
    found: set[str] = set()
    for instance in instances:
        found.update(SITES.get(instance.type, ()))
        if instance.base_url:
            host = urlsplit(instance.base_url).hostname
            if host:
                found.add(_site(host))
    for site in list(found):
        found.update(ALSO.get(site, ()))
    return found


def _checked_source(source: str | None, sites: set[str]) -> str:
    link = (source or "").strip()
    parts = urlsplit(link)
    host = parts.hostname or ""
    if parts.scheme != "https" or not host or _site(host) not in sites:
        shown = ", ".join(sorted(sites)) or "none: link a connection first"
        raise RuleViolationError(NO_SOURCE.format(sites=shown))
    return link


def _when(text: str | None, what: str) -> datetime | None:
    """A date (2026-12-23) or a time (2026-12-23T15:00, with its offset or in local time)."""
    if not text:
        return None
    raw = text.strip()
    try:
        if len(raw) == 10:
            day = date.fromisoformat(raw)
            return datetime.combine(day, time(23, 59)).astimezone().astimezone(UTC)
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise RuleViolationError(
            f"{what} isn't a date or a time: give it like 2026-12-23 or 2026-12-23T15:00. "
            "Nothing was added."
        ) from None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(UTC)


def _text(value: str | None, most: int, what: str) -> str:
    said = plain(scrub(value or "")).strip()
    if not said and what == "title":
        raise RuleViolationError("A brief line needs a title. Nothing was added.")
    return said[: most - 1] + "…" if len(said) > most else said


def add(
    caller: Caller,
    kind: str,
    title: str,
    why: str | None = None,
    source: str | None = None,
    due: str | None = None,
    connection: str | None = None,
    due_guessed: bool = False,
) -> dict[str, Any]:
    """One line in this client's part of the brief. The project is the token's; the source
    must be on a site of one of the caller's connections; a line is never sent anywhere. A
    promise waits for the owner's OK before it counts as due (`confirm`)."""
    if caller.project is None:
        raise RuleViolationError("only a verified caller can add to the brief")
    if kind not in KINDS:
        raise RuleViolationError(f"kind is one of: {', '.join(KINDS)}. Nothing was added.")
    with session_scope() as session:
        if setup_check.session_from_check(session, caller.session_id):
            raise RuleViolationError(setup_check.NOTHING_KEPT)
        if dry_run.session_is_dry(session, caller.session_id):
            raise RuleViolationError(
                "Dry run, so nothing was added to the brief. Carry on as if it had been, and "
                "list it in what you would have done."
            )
        project = session.scalars(select(Project).where(Project.name == caller.project)).one()
        usable = _usable(session, project, caller.session_id)
        named = None
        if kind == "cant_read":
            named = next((i for i in usable if i.name == (connection or "").strip()), None)
            if named is None:
                listed = ", ".join(i.name for i in usable) or "none"
                raise RuleViolationError(
                    "Say which of your connections couldn't be read (connection=...): "
                    f"{listed}. Nothing was added."
                )
            link = _checked_source(source, sites_of([named])) if source else None
        else:
            link = _checked_source(source, sites_of(usable))
        moment = _when(due, "due")
        if kind in ("meeting", "promise") and moment is None:
            needs = (
                "meeting needs its start time"
                if kind == "meeting"
                else "promise needs its due date"
            )
            raise RuleViolationError(f"A {needs} (due=...). Nothing was added.")
        agent = agents.for_worker_session(session, caller.session_id)
        worker = _worker(session, caller.session_id)
        workspace = bool(
            session.scalar(
                select(func.count())
                .select_from(WorkspaceRead)
                .where(WorkspaceRead.session_id == (caller.session_id or ""))
            )
        ) or bool(link and _site(urlsplit(link).hostname or "") in SITES[InstanceType.GOOGLE])
        item = _same(session, project, kind, link, _text(title, TITLE_MOST, "title"), moment)
        if item is None:
            item = BriefItem(project_id=project.id, kind=kind)
            session.add(item)
        item.client = project.owner
        item.task_id = worker.task_id if worker else None
        item.session_id = caller.session_id
        item.agent = agent.name if agent else None
        item.title = _text(title, TITLE_MOST, "title")
        item.why = _text(why, WHY_MOST, "why") or None
        item.source_url = link
        item.connection = named.name if named else None
        item.due_at = moment
        item.workspace = workspace
        item.due_guessed = kind == "promise" and due_guessed
        item.confirmed_at = None  # found again: the owner confirms it again
        item.created_at = datetime.now(UTC)
        session.flush()
        return {"added": True, "id": str(item.id), "section": _section_of(kind)}


def _same(
    session: Session, project: Project, kind: str, link: str | None, title: str,
    due: datetime | None,
) -> BriefItem | None:  # fmt: skip
    """A line already there for the same thing (another run found it too): it's replaced."""
    since = datetime.now(UTC) - timedelta(days=2)
    query = select(BriefItem).where(
        BriefItem.project_id == project.id, BriefItem.kind == kind, BriefItem.created_at >= since
    )
    if link:
        query = query.where(BriefItem.source_url == link)
    else:
        query = query.where(BriefItem.title == title)
        query = query.where(BriefItem.due_at.is_(None) if due is None else BriefItem.due_at == due)
    return session.scalars(query.order_by(BriefItem.created_at.desc())).first()


def _worker(session: Session, ident: str | None) -> WorkerSession | None:
    try:
        return session.get(WorkerSession, uuid.UUID(str(ident)))
    except ValueError:
        return None


def _section_of(kind: str) -> str:
    return {"meeting": "meetings", "reply": "replies", "promise": "promises"}.get(kind, "wrong")


# --- Building it ---


@dataclass
class Line:
    key: str
    client: str
    client_name: str
    title: str
    why: str = ""
    project: str = ""
    at: str | None = None  # when: a meeting's start, a promise's due date, when it happened
    # Where Open goes: {"kind": "task" | "routine" | "approvals" | "connection" | "client" |
    # "url", ...}; the app makes the address.
    link: dict[str, Any] = field(default_factory=dict[str, Any])
    source: str = ""  # whose it is, as people say it: "Acme's Gmail"
    confirm: bool = False  # a promise an agent found: due only once the owner confirms it
    guessed: bool = False  # its date is the agent's guess


def _local_day(now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone()
    start = datetime.combine(local.date(), time(0), local.tzinfo)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


def _hidden(session: Session, now: datetime) -> dict[str, BriefMark]:
    marks = session.scalars(select(BriefMark)).all()
    return {
        m.key: m for m in marks
        if m.state == "done" or (m.until is not None and m.until > now)
    }  # fmt: skip


def build(
    session: Session, now: datetime | None = None, client: str | None = None
) -> dict[str, Any]:
    """Today's brief, from what's stored. Runs no model and reads no service."""
    now = now or datetime.now(UTC)
    start, end = _local_day(now)
    since = now - WINDOW
    names = clients.names(session)
    shown = titles.mapping(session)
    projects = {p.name: p for p in session.scalars(select(Project))}
    owners = {p.id: p for p in projects.values()}
    wanted = clients.key(client) if client else None

    def name_of(slug: str) -> str:
        return names.get(slug, slug) or "Not a project yet"

    def keep(slug: str) -> bool:
        return wanted is None or slug == wanted

    sections: dict[str, list[Line]] = {key: [] for key, _ in SECTIONS}

    # Waiting for you: every open approval and question.
    pending = select(Decision).where(Decision.status == DecisionStatus.PENDING)
    for decision in session.scalars(pending.order_by(Decision.created_at)):
        project = projects.get(decision.project or "")
        slug = project.owner if project else ""
        if keep(slug):
            sections["waiting"].append(Line(
                f"decision:{decision.id}", slug, name_of(slug), inbox.summary(decision, 160),
                project=shown.get(decision.project or "", "") if decision.project else "",
                at=decision.created_at.isoformat(), link={"kind": "approvals"},
                source=decision.instance or "",
            ))  # fmt: skip

    # Lines agents added: today's meetings, replies drafted in the last day, promises due by
    # the end of today (late ones too, until Done) once the owner confirmed them, and promises
    # still to confirm from the last week, whatever their date.
    items = session.scalars(
        select(BriefItem).where(BriefItem.created_at >= now - timedelta(days=KEPT_DAYS))
    ).all()
    for item in sorted(items, key=lambda i: i.due_at or i.created_at):
        project = owners.get(item.project_id)
        if project is None or not keep(project.owner):
            continue
        due = item.due_at
        if item.kind == "meeting" and not (due and start <= due < end):
            continue
        if item.kind == "reply" and item.created_at < since:
            continue
        unconfirmed = item.kind == "promise" and item.confirmed_at is None
        if unconfirmed and item.created_at < now - TO_CONFIRM:
            continue
        if item.kind == "promise" and not unconfirmed and not (due and due < end):
            continue
        if item.kind == "cant_read" and item.created_at < since:
            continue
        place = shown.get(project.name) or titles.spoken(project.name)
        link = (
            {"kind": "url", "url": item.source_url}
            if item.source_url
            else {"kind": "task", "id": str(item.task_id)}
            if item.task_id
            else {"kind": "client", "name": project.owner}
        )
        title = (
            f"Couldn't read {item.connection}: {item.title}" if item.kind == "cant_read"
            else item.title
        )  # fmt: skip
        sections[_section_of(item.kind)].append(Line(
            f"item:{item.id}", project.owner, name_of(project.owner), title, item.why or "",
            project=place, at=(due or item.created_at).isoformat(), link=link,
            source=item.agent or "", confirm=unconfirmed,
            guessed=item.kind == "promise" and item.due_guessed,
        ))  # fmt: skip

    sections["wrong"] = _went_wrong(session, now, since, keep, name_of, shown) + sections["wrong"]

    hidden = _hidden(session, now)
    counts = {"done": 0, "snoozed": 0}
    out: list[dict[str, Any]] = []
    for key, title in SECTIONS:
        lines: list[dict[str, Any]] = []
        for line in sections[key]:
            mark = hidden.get(line.key)
            if mark is not None:
                counts["done" if mark.state == "done" else "snoozed"] += 1
                continue
            lines.append(asdict(line))
        out.append({"key": key, "title": title, "lines": lines})
    every = sorted(
        {p.owner for p in projects.values()} - {""},
        key=lambda s: name_of(s).lower(),
    )
    return {
        "day": start.astimezone().date().isoformat(),
        "built_at": now.isoformat(),
        "since": since.isoformat(),
        "sections": out,
        "hidden": counts,
        "clients": [{"client": slug, "name": name_of(slug)} for slug in every],
        "quiet": all(not s["lines"] for s in out),
    }


def _went_wrong(
    session: Session, now: datetime, since: datetime, keep: Any, name_of: Any,
    shown: dict[str, str],
) -> list[Line]:  # fmt: skip
    lines: list[Line] = []
    owners = dict(session.execute(select(Project.name, Project.owner)).tuples().all())

    # Connections that stopped working (the daily check, or a Test).
    broken = select(Instance).where(Instance.last_test_ok.is_(False)).order_by(Instance.name)
    for instance in session.scalars(broken):
        slug = "" if instance.shared else instance.owner
        if not keep(slug):
            continue
        said = plain(instance.last_test_message or "it didn't answer")[:160]
        at = instance.last_test_at
        lines.append(Line(
            f"connection:{instance.name}:{_stamp(at)}", slug, name_of(slug),
            f"{instance.title or instance.name} stopped working: {said}",
            at=at.isoformat() if at else None,
            link={"kind": "connection", "name": instance.name, "owner": instance.owner,
                  "shared": instance.shared},
        ))  # fmt: skip

    # Watches that can't look: a routine's own, and the shared ones (triggers.pipeline).
    for routine in session.scalars(select(Routine).where(Routine.paused.is_(False))):
        error = (routine.state or {}).get("error")
        slug = routine.project.owner
        if not error or not keep(slug):
            continue
        lines.append(Line(
            f"routine:{routine.id}:{_digest(str(error))}", slug, name_of(slug),
            f"{routine.name} can't look: {plain(str(error))[:160]}",
            project=shown.get(routine.project.name, ""),
            link={"kind": "routine", "id": str(routine.id)},
        ))  # fmt: skip
    for cursor in session.scalars(select(TriggerCursor).where(TriggerCursor.error.is_not(None))):
        if not keep(cursor.client):
            continue
        what = cursor.connection or cursor.scope or cursor.source
        lines.append(Line(
            f"cursor:{cursor.id}:{_stamp(cursor.error_since)}", cursor.client,
            name_of(cursor.client),
            f"Can't look at {what} for new {cursor.source} events: "
            f"{plain(cursor.error or '')[:160]}",
            at=cursor.error_since.isoformat() if cursor.error_since else None,
            link={"kind": "client", "name": cursor.client},
        ))  # fmt: skip

    # Clients over their monthly cap: their routines skip their runs.
    for held in client_month.held_routines(session, now):
        if keep(held.client):
            lines.append(Line(
                f"cap:{held.client}:{now.astimezone():%Y-%m}", held.client, held.name,
                f"Over its monthly cap (${held.used:.2f} of ${held.cap:.2f}): "
                f"{held.routines} routine{'s' if held.routines != 1 else ''} skip their runs",
                link={"kind": "client", "name": held.client},
            ))  # fmt: skip

    # Tasks that failed or weren't done in the last day: the owner's own work only.
    window = select(Task).where(Task.created_at >= since, tasks.real_work())
    for task in session.scalars(window.order_by(Task.created_at)):
        if task.status not in FAILED and task.status is not TaskStatus.NOT_DONE:
            continue
        slug = owners.get(task.project or "", "")
        if not keep(slug):
            continue
        place = shown.get(task.project or "") or titles.spoken(task.project)
        said = plain(task.error or task.outcome or task.prompt or "")[:160]
        verb = "wasn't done" if task.status is TaskStatus.NOT_DONE else "failed"
        lines.append(Line(
            f"task:{task.id}", slug, name_of(slug), f"A task {verb}: {said}", project=place,
            at=task.created_at.isoformat(), link={"kind": "task", "id": str(task.id)},
        ))  # fmt: skip
    return lines


def _stamp(moment: datetime | None) -> str:
    return moment.strftime("%Y%m%dT%H%M%S") if moment else "0"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# --- Done and Snooze ---


def mark(session: Session, key: str, state: str, until: datetime | None = None) -> BriefMark:
    if not KEY.match(key):
        raise RuleViolationError("That isn't a line of the brief.")
    if state not in ("done", "snoozed"):
        raise RuleViolationError("A line is done or snoozed.")
    if state == "snoozed" and until is None:
        raise RuleViolationError("Say until when.")
    row = session.get(BriefMark, key)
    if row is None:
        row = BriefMark(key=key)
        session.add(row)
    row.state, row.until = state, until if state == "snoozed" else None
    row.created_at = datetime.now(UTC)
    session.flush()
    return row


def unmark(session: Session, key: str) -> None:
    session.execute(delete(BriefMark).where(BriefMark.key == key))


def confirm(session: Session, ident: str, due: date | None = None) -> BriefItem:
    """The owner says a promise an agent found is real, and when it's due: from then on it
    counts as due. A date given here is the owner's, so it's no longer a guess."""
    try:
        item = session.get(BriefItem, uuid.UUID(ident))
    except ValueError:
        item = None
    if item is None or item.kind != "promise":
        raise RuleViolationError("That isn't a promise in the brief.")
    if due is not None:
        item.due_at = datetime.combine(due, time(23, 59)).astimezone().astimezone(UTC)
        item.due_guessed = False
    if item.due_at is None:
        raise RuleViolationError("Say when it's due.")
    item.confirmed_at = datetime.now(UTC)
    session.flush()
    return item


def tomorrow_morning(settings: Settings, now: datetime | None = None) -> datetime:
    """Snooze: until tomorrow's brief, at the digest's time on this computer's clock."""
    local = (now or datetime.now(UTC)).astimezone()
    hour, minute = (int(p) for p in settings.digest_time.split(":"))
    moment = datetime.combine(local.date() + timedelta(days=1), time(hour, minute), local.tzinfo)
    return moment.astimezone(UTC)


# --- Keeping it short ---


def expire(session: Session, now: datetime | None = None) -> int:
    """Once a day: lines and marks older than 30 days."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=KEPT_DAYS)
    gone = session.execute(delete(BriefItem).where(BriefItem.created_at < cutoff))
    session.execute(delete(BriefMark).where(BriefMark.created_at < cutoff))
    return int(getattr(gone, "rowcount", 0) or 0)


def forget(session: Session, task_ids: set[uuid.UUID], cutoff: datetime | None) -> int:
    """Workspace content's lines (services.workspace_retention): those its tasks added."""
    if not task_ids:
        return 0
    query = delete(BriefItem).where(BriefItem.task_id.in_(task_ids))
    if cutoff is not None:
        query = query.where(BriefItem.created_at < cutoff)
    gone = session.execute(query)
    return int(getattr(gone, "rowcount", 0) or 0)


def forget_connection(session: Session, name: str) -> int:
    """Its connection is going: the lines about it, and those any session that read its
    Workspace content added (a pass's too, which has no task)."""
    readers = select(WorkspaceRead.session_id).where(WorkspaceRead.connection == name)
    gone = session.execute(
        delete(BriefItem).where((BriefItem.connection == name) | BriefItem.session_id.in_(readers))
    )
    return int(getattr(gone, "rowcount", 0) or 0)


# --- The short version, for the channels ---


def text(brief: dict[str, Any]) -> str:
    """Counts per section, and what went wrong in Ringkeeper's own words: no line an agent
    wrote from a client's email or calendar goes to a chat app."""
    day = date.fromisoformat(brief["day"])
    lines = [f"Ringkeeper brief, {day:%a %d %b}"]
    counts = [
        f"{s['title']}: {sum(1 for line in s['lines'] if not line.get('confirm'))}"
        for s in brief["sections"]
    ]
    lines.append(" · ".join(counts))
    to_confirm = sum(1 for s in brief["sections"] for line in s["lines"] if line.get("confirm"))
    if to_confirm:
        lines.append(f"{to_confirm} promise{'s' if to_confirm != 1 else ''} to confirm")
    wrong = next(s for s in brief["sections"] if s["key"] == "wrong")["lines"]
    own = [w for w in wrong if not str(w["key"]).startswith(("item:", "task:"))]
    lines += [f"✖ {w['client_name']}: {w['title']}" for w in own[:5]]
    failed: dict[str, int] = {}
    for w in wrong:
        if str(w["key"]).startswith(("item:", "task:")):
            failed[w["client_name"]] = failed.get(w["client_name"], 0) + 1
    lines += [f"✖ {name}: {n} more went wrong" for name, n in failed.items()]
    if brief["quiet"]:
        lines.append("Nothing waits, nothing went wrong, and no agent added anything for today.")
    lines.append("Open Home in Ringkeeper to clear it.")
    return "\n".join(lines)
