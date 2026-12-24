"""From a look at a client's account to a routine's run.

1. `due_watches`: what to look at now. Routines watching the same thing (source, connection,
   scope) share one watch and one cursor; it's due when its shortest interval has passed
   (every 2 minutes unless a routine says otherwise). Only routines that can run count.
2. `fetch`: one look through the source, with no database transaction open (a call the
   gateway refuses writes the audit log, which the scheduler's write lock would hold up).
   It reads as the routine's project: only that client's connection, the same-client rule
   on every call, read tools only.
3. `store`: each event is written once (`trigger_events`, unique per client, source and
   key), and the cursor moves on. A new watch's cursor starts at "now", or where the older
   watch that it replaces left off (routines' own `seen` from before this table).
4. `match_pending`: each new event goes to every routine allowed to use that connection
   (bound to its project, same client), and each decides: paused, before the trigger was
   turned on, done by the connected account itself, not what its filters want, or a run.
   A run is keyed "<source>:<id>" (routines.start_run), so an event never runs a routine
   twice, whatever retries, overlapping looks or restarts do. Every decision is written on
   the event, in words, for the event log.

A webhook call or a new file in a project's folder is for one routine: `deliver` writes it
down and runs that routine at once. A service's own signed webhook (Stripe, on a server it
can reach) is `pushed`: written under the same key a look would use, so an event that comes
both ways counts once, and matched at once.
"""

import asyncio
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ringkeeper.adapters import ADAPTERS, google_mcp, vendor
from ringkeeper.adapters.base import JSON, ToolKind
from ringkeeper.adapters.vendor_spec import READ
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import Settings
from ringkeeper.errors import NotFoundError, RuleViolationError
from ringkeeper.models import (
    Instance,
    InstanceType,
    Project,
    Routine,
    RoutineRun,
    TriggerCursor,
    TriggerEvent,
)
from ringkeeper.services import bindings, clients
from ringkeeper.services.triggers import SOURCES, hours
from ringkeeper.services.triggers.base import Event, Polled, Read
from ringkeeper.services.triggers.filters import verdict
from ringkeeper.vault import get_vault

if TYPE_CHECKING:
    from ringkeeper.services.routines import Started

EVERY_MINUTES = 2  # how often a watch looks, unless a routine says otherwise
MCP_GMAIL_MINUTES = 10  # Gmail on Google's own servers: each look counts as 10
CALENDAR_MINUTES = 60  # a calendar reads two hours ahead: hourly is enough notice
MIN_MINUTES, MAX_MINUTES = 1, 60
TIMEOUT_SECONDS = 60.0
CLOCKS = timedelta(minutes=1)  # the service's clock and ours may differ this much
MATCH_BATCH = 200
HELD = "held"  # outside a routine's hours: decided again when they start
WATCH = "watch:"  # the looks' session id, in the audit log
SEARCH_MATCHES = "_search_matches"  # Gmail: the routines whose own search found it


def every(config: Mapping[str, Any]) -> timedelta:
    """How often a watch looks: the routine's own choice, or 2 minutes. Gmail on Google's
    own servers: 10, since each look there counts as 10 of Google's daily 5,000. A calendar:
    60, since each look reads the next two hours."""
    given = config.get("every_minutes")
    default = (
        MCP_GMAIL_MINUTES
        if config.get("_route") == "mcp" and config.get("source") == "gmail"
        else CALENDAR_MINUTES
        if config.get("source") == "calendar"
        else EVERY_MINUTES
    )
    try:
        minutes = default if given is None else int(given)
    except (TypeError, ValueError):
        minutes = default
    return timedelta(minutes=min(max(minutes, MIN_MINUTES), MAX_MINUTES))


def run_key(source: str, external_id: str) -> str:
    """The run's event key, as it was before the event log: a webhook's own key, a file's
    path, otherwise "<source>:<id>"."""
    if source == "webhook":
        return external_id
    if source == "folder":
        return f"file:{external_id}"
    return f"{source}:{external_id}"


# --- 1. What's due ---


@dataclass(frozen=True)
class Watcher:
    routine_id: uuid.UUID
    config: dict[str, Any]


@dataclass(frozen=True)
class Watch:
    client: str
    source: str
    connection: str
    scope: str
    project: str  # read as this project (every watcher's project is the same client's)
    reader: uuid.UUID  # its routine names the look in the audit log
    config: dict[str, Any]
    cursor: dict[str, Any] | None  # None: a new watch (its first look sets it)
    seed: dict[str, Any]  # a new watch: what the older routine watches had seen
    watchers: tuple[Watcher, ...]
    usable: bool = True  # False: the project can't use this connection (nothing is kept)


def client_of(session: Session, project: Project, connection: str) -> str | None:
    """Whose events these are: the connection's owner. None: the project can't use it."""
    if not connection:
        return clients.key(project.owner)
    instance = session.scalar(select(Instance).where(Instance.name == connection))
    if instance is None or bindings.crosses_clients(project, instance):
        return None
    if not any(b.instance.name == connection for b in project.bindings):
        return None
    return clients.key(instance.owner) if not instance.shared else clients.key(project.owner)


def route_of(session: Session, connection: str) -> dict[str, str]:
    """A Google account's route (Google's own servers, or the app's own tools) and address:
    how a watch on it reads, and its own mail (sources.gmail). Nothing for other kinds."""
    if not connection:
        return {}
    instance = session.scalar(select(Instance).where(Instance.name == connection))
    if instance is None or instance.type is not InstanceType.GOOGLE:
        return {}
    config = instance.config or {}
    return {"_route": str(config.get("route") or "rest"), "_email": str(config.get("email") or "")}


def watch_key(routine: Routine) -> tuple[str, str, str] | None:
    config = dict(routine.event or {})
    source = SOURCES.get(str(config.get("source")))
    if source is None:
        return None
    return source.NAME, str(config.get("connection") or ""), source.scope(config)


def due_watches(session: Session, settings: Settings, now: datetime) -> list[Watch]:
    from ringkeeper.services import routines  # noqa: PLC0415 (it imports this module)

    grouped: dict[tuple[str, str, str, str], list[Routine]] = {}
    refused: set[tuple[str, str, str, str]] = set()
    for routine in routines.list_routines(session):
        if routine.trigger != "event" or (key := watch_key(routine)) is None:
            continue
        if routines.blocked(session, settings, routine) is not None:
            continue
        if (open_hours := hours.of(routine.event)) is not None and not hours.is_open(
            open_hours, now
        ):
            continue  # outside its hours: no look for it (the next one finds what happened)
        # A connection the project can't use still gets its look: the gateway refuses it,
        # the audit log says so, and the routine shows why it can't look. (Its events, if
        # any, would still go to no other client's routine: see `candidates`.)
        client = client_of(session, routine.project, key[1])
        if client is None:
            refused.add((clients.key(routine.project.owner), *key))
            client = clients.key(routine.project.owner)
        grouped.setdefault((client, *key), []).append(routine)
    watches: list[Watch] = []
    for (client, source, connection, scope), watching in grouped.items():
        on = route_of(session, connection)
        row = session.scalar(
            select(TriggerCursor).where(
                TriggerCursor.client == client, TriggerCursor.source == source,
                TriggerCursor.connection == connection, TriggerCursor.scope == scope,
            )
        )  # fmt: skip
        interval = min(every({**(r.event or {}), **on}) for r in watching)
        if row is not None and row.polled_at is not None and now - row.polled_at < interval:
            continue
        first = sorted(watching, key=lambda r: r.created_at)[0]
        watches.append(
            Watch(
                client, source, connection, scope, first.project.name, first.id,
                {**(first.event or {}), **on},
                dict(row.cursor) if row is not None else None,
                _seed(watching), tuple(Watcher(r.id, {**(r.event or {}), **on}) for r in watching),
                (client, source, connection, scope) not in refused,
            )
        )  # fmt: skip
    return watches


def _seed(watching: list[Routine]) -> dict[str, Any]:
    """What the routines' own watches (before the event log) had already seen, so moving
    to a shared cursor runs nothing again: their seen ids, Airtable's last look, a website
    already down."""
    seed: dict[str, Any] = {}
    seen: list[str] = []
    for routine in watching:
        state = dict(routine.state or {})
        seen += [str(s) for s in cast(list[Any], state.get("seen") or []) if str(s) not in seen]
        if state.get("since"):
            seed["since"] = max(str(state["since"]), str(seed.get("since") or ""))
        if state.get("down_since"):
            seed["down_since"] = state["down_since"]
    if seen:
        seed["seen"] = seen
    return seed


# --- 2. One look ---


@dataclass
class Fetched:
    watch: Watch
    polled: Polled | None = None
    events: list[Event] = field(default_factory=list[Event])
    searched: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    error: str | None = None


def only_reads(kind: InstanceType, tool: str, args: Mapping[str, Any]) -> bool:
    """Whether this call only reads. A business system's one tool reads or changes by the
    operation it names (adapters.vendor)."""
    if kind is InstanceType.VENDOR and tool == "call_operation":
        found = vendor.operation(str(args.get("operation") or ""))
        return found is not None and found[1].level == READ
    if kind is InstanceType.GOOGLE and tool == "call_google_tool":  # Google's own servers
        return google_mcp.reads(str(args.get("product") or ""), str(args.get("name") or ""))
    return ADAPTERS[kind].tool(tool).kind is ToolKind.READ


def reader(project: str, session_id: str, source: str, connection: str) -> Read:
    kind = SOURCES[source].KIND
    caller = Caller(project, session_id, None)

    async def read(tool: str, **args: Any) -> JSON:
        from ringkeeper.services import calls  # noqa: PLC0415 (calls reaches much of the app)

        if kind is None:
            raise RuleViolationError("this watch has no connection to read")
        if not only_reads(kind, tool, args):
            raise RuleViolationError("a watch only reads")
        return await calls.run_call(ToolCall(caller, kind, tool, connection, args), get_vault())

    return read


async def _look(watch: Watch) -> Fetched:
    source = SOURCES[watch.source]
    read = reader(watch.project, f"{WATCH}{watch.reader}", watch.source, watch.connection)
    cursor = watch.cursor if watch.cursor is not None else watch.seed
    polled = await source.poll(read, watch.config, cursor)
    events = [source.normalize(raw) for raw in polled.raws]
    found = Fetched(watch, polled, events)
    narrow = getattr(source, "narrow", None)
    narrows = getattr(source, "narrows", None)
    if events and narrow is not None and narrows is not None:
        for watcher in watch.watchers:
            if narrows(watcher.config):
                found.searched[str(watcher.routine_id)] = sorted(
                    await narrow(read, watcher.config, events)
                )
    return found


def fetch(watch: Watch) -> Fetched:
    """One look, outside any transaction."""
    try:
        return asyncio.run(asyncio.wait_for(_look(watch), timeout=TIMEOUT_SECONDS))
    except Exception as error:
        return Fetched(watch, error=str(error)[:300] or type(error).__name__)


def fetch_all(watches: list[Watch]) -> list[Fetched]:
    return [fetch(watch) for watch in watches]


# --- 3. Writing it down ---


def ingest(
    session: Session, *, client: str, source: str, connection: str, scope: str,
    routine_id: uuid.UUID | None, event: Event, payload: dict[str, Any] | None = None,
) -> TriggerEvent | None:  # fmt: skip
    """The event, written once. None: it was already (the same client, source and key)."""
    dedupe = f"{connection}|{scope}|{event.external_id}"
    if routine_id is not None:
        dedupe = f"{routine_id}|{dedupe}"
    row = TriggerEvent(
        client=client, source=source, connection=connection, scope=scope, routine_id=routine_id,
        type=event.type, external_id=event.external_id, dedupe_key=dedupe,
        occurred_at=event.occurred_at, payload={**event.fields, **(payload or {})},
        from_self=event.from_self, status="new", outcomes=[],
    )  # fmt: skip
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        return None
    return row


def cursor_row(session: Session, watch: Watch) -> TriggerCursor | None:
    return session.scalar(
        select(TriggerCursor).where(
            TriggerCursor.client == watch.client, TriggerCursor.source == watch.source,
            TriggerCursor.connection == watch.connection, TriggerCursor.scope == watch.scope,
        )
    )  # fmt: skip


def _cursor_of(session: Session, watch: Watch) -> TriggerCursor:
    """The watch's cursor row, made if it's new. Another process may make it at the same
    moment (two schedulers on one database): then that one is used."""
    found = cursor_row(session, watch)
    if found is not None:
        return found
    made = TriggerCursor(
        client=watch.client, source=watch.source, connection=watch.connection,
        scope=watch.scope, cursor={},
    )  # fmt: skip
    try:
        with session.begin_nested():
            session.add(made)
            session.flush()
    except IntegrityError:
        found = cursor_row(session, watch)
        if found is None:
            raise
        return found
    return made


def store(session: Session, found: Fetched, now: datetime) -> list[TriggerEvent]:
    """What a look found: its events, written once, and where the next look starts."""
    watch = found.watch
    row = _cursor_of(session, watch)
    row.polled_at = now
    if found.error is not None or found.polled is None:
        row.error = found.error
        row.error_since = row.error_since or now
        _tell(session, watch, now, found.error)
        return []
    if not watch.usable:  # the gateway refused it; were it ever to answer, keep nothing
        refused = f"{watch.connection} isn't a connection this client's project can use"
        row.error, row.error_since = refused, row.error_since or now
        _tell(session, watch, now, refused)
        return []
    row.error, row.error_since = None, None
    row.cursor = dict(found.polled.cursor)
    written: list[TriggerEvent] = []
    for event in found.events:
        searched = [r for r, ids in found.searched.items() if event.external_id in ids]
        made = ingest(
            session, client=watch.client, source=watch.source, connection=watch.connection,
            scope=watch.scope, routine_id=None, event=event,
            payload={SEARCH_MATCHES: searched} if found.searched else None,
        )  # fmt: skip
        if made is not None:
            written.append(made)
    _tell(session, watch, now, None)
    return written


def _tell(session: Session, watch: Watch, now: datetime, error: str | None) -> None:
    """Each watching routine's own line (the routine page, Home's Automation watch)."""
    for watcher in watch.watchers:
        routine = session.get(Routine, watcher.routine_id)
        if routine is not None:
            routine.state = {**(routine.state or {}), "polled_at": now.isoformat(), "error": error}


# --- 4. Matching ---


@dataclass(frozen=True)
class Outcome:
    routine: Routine
    result: str  # ran, skipped
    why: str
    started: "Started | None" = None

    def as_json(self) -> dict[str, Any]:
        run = self.started.run if self.started is not None else None
        return {
            "routine": str(self.routine.id), "name": self.routine.name, "result": self.result,
            "why": self.why, "run": str(run.id) if run is not None else None,
            "task": str(run.task_id) if run is not None and run.task_id else None,
        }  # fmt: skip


def armed_at(routine: Routine) -> datetime:
    """When the trigger started watching: events before that aren't its."""
    stamp = (routine.state or {}).get("armed_at")
    return datetime.fromisoformat(str(stamp)) if stamp else routine.created_at


def candidates(session: Session, row: TriggerEvent) -> list[Routine]:
    """The routines this event may run: the one it's for, or every event routine watching
    this source on this connection, in a project of the same client allowed to use it."""
    if row.routine_id is not None:
        routine = session.get(Routine, row.routine_id)
        return [routine] if routine is not None else []
    found: list[Routine] = []
    for routine in session.scalars(select(Routine).where(Routine.trigger == "event")):
        if watch_key(routine) != (row.source, row.connection, row.scope):
            continue
        if client_of(session, routine.project, row.connection) != row.client:
            continue  # another client's routine never sees this client's events
        found.append(routine)
    return sorted(found, key=lambda r: r.created_at)


def why_not(
    session: Session, settings: Settings, routine: Routine, row: TriggerEvent
) -> str | None:
    """Why this routine doesn't run on this event, before its filters. None: it may."""
    from ringkeeper.services import routines  # noqa: PLC0415 (it imports this module)

    config = dict(routine.event or {})
    if (why := routines.blocked(session, settings, routine)) is not None:
        return why
    if row.routine_id is None and row.occurred_at < armed_at(routine) - CLOCKS:
        return "it happened before this trigger was turned on"
    if row.from_self and not config.get("allow_self"):
        return "the connected account did it itself (so a routine can't set itself off)"
    narrows = getattr(SOURCES.get(row.source), "narrows", None)
    searched = cast(list[str], row.payload.get(SEARCH_MATCHES) or [])
    if narrows is not None and narrows(config) and str(routine.id) not in searched:
        return f'its Gmail search ("{config.get("query")}") doesn\'t find it'
    return None


def fields_of(row: TriggerEvent) -> dict[str, Any]:
    """The event's fields, as the routine's prompt and filters see them."""
    return {k: v for k, v in row.payload.items() if not k.startswith("_")}


def _outside_hours(routine: Routine, row: TriggerEvent, now: datetime) -> Outcome | None:
    """A routine with working hours: an event from outside them is skipped (if it says so),
    and one it can't run on yet waits for the hours to start (`release_held`)."""
    open_hours = hours.of(routine.event)
    if open_hours is None:
        return None
    if open_hours.outside == "skip" and not hours.is_open(open_hours, row.occurred_at):
        return Outcome(
            routine, "skipped", f"it came in outside its hours ({hours.words(open_hours)})"
        )
    if not hours.is_open(open_hours, now):
        when = hours.opens_in_words(open_hours, now)
        return Outcome(routine, HELD, f"outside its hours: it runs {when}")
    return None


def decide(session: Session, settings: Settings, routine: Routine, row: TriggerEvent,
           now: datetime) -> Outcome:  # fmt: skip
    """What this routine does with this event, and why."""
    from ringkeeper.services import routines  # noqa: PLC0415 (it imports this module)

    if (why := why_not(session, settings, routine, row)) is not None:
        return Outcome(routine, "skipped", why)
    if (outside := _outside_hours(routine, row, now)) is not None:
        return outside
    fields = fields_of(row)
    passed = verdict(cast(dict[str, Any] | None, (routine.event or {}).get("filters")), fields)
    if not passed.passed:
        return Outcome(routine, "skipped", passed.why)
    started = routines.start_run(
        session, settings, routine, "event", now=now, event=fields,
        event_key=run_key(row.source, row.external_id),
    )  # fmt: skip
    if started.run.skipped:
        return Outcome(routine, "skipped", started.run.skipped, started)
    if started.task is None:  # the same event, run before
        return Outcome(routine, "skipped", "it already ran for this", started)
    routine.state = {
        **(routine.state or {}), "last_event": {"what": fields.get("what"), "at": now.isoformat()},
    }  # fmt: skip
    return Outcome(routine, "ran", passed.why, started)


def match(session: Session, settings: Settings, row: TriggerEvent, now: datetime) -> list[Outcome]:
    outcomes = [decide(session, settings, r, row, now) for r in candidates(session, row)]
    row.outcomes = [o.as_json() for o in outcomes] or [
        {"result": "skipped", "why": "no routine watches this any more"}
    ]
    row.status, row.matched_at = _status(row.outcomes), now
    return outcomes


def _status(outcomes: list[dict[str, Any]]) -> str:
    return HELD if any(o.get("result") == HELD for o in outcomes) else "done"


def _decide_again(session: Session, settings: Settings, row: TriggerEvent,
                  said: dict[str, Any], now: datetime) -> "Outcome | dict[str, Any]":  # fmt: skip
    """A held event, for one routine, now: its decision, or why it can't be decided."""
    routine = session.get(Routine, uuid.UUID(str(said.get("routine"))))
    if routine is None:
        return {**said, "result": "skipped", "why": "the routine was removed"}
    if client_of(session, routine.project, row.connection) != row.client:
        return {**said, "result": "skipped", "why": "its project can't use that connection now"}
    return decide(session, settings, routine, row, now)


def release_held(session: Session, settings: Settings, now: datetime) -> list["Started"]:
    """Events a routine was outside its hours for: decided again now, so each runs once its
    hours start. One that's still outside them stays held."""
    rows = session.scalars(
        select(TriggerEvent)
        .where(TriggerEvent.status == HELD)
        .order_by(TriggerEvent.created_at)
        .limit(MATCH_BATCH)
        .with_for_update(skip_locked=True)
    ).all()
    started: list[Started] = []
    for row in rows:
        decided: list[dict[str, Any]] = []
        for said in cast(list[dict[str, Any]], row.outcomes or []):
            again = (
                said
                if said.get("result") != HELD
                else _decide_again(session, settings, row, said, now)
            )
            if isinstance(again, Outcome):
                if again.started is not None and again.started.task is not None:
                    started.append(again.started)
                again = again.as_json()
            decided.append(again)
        row.outcomes = decided
        row.status = _status(decided)
    return started


def match_pending(session: Session, settings: Settings, now: datetime) -> list["Started"]:
    """Every new event, once (another process's claim is skipped, not waited for)."""
    rows = session.scalars(
        select(TriggerEvent)
        .where(TriggerEvent.status == "new")
        .order_by(TriggerEvent.created_at)
        .limit(MATCH_BATCH)
        .with_for_update(skip_locked=True)
    ).all()
    started: list[Started] = []
    for row in rows:
        started += [o.started for o in match(session, settings, row, now) if o.started is not None]
    return started


@dataclass(frozen=True)
class Held:
    """An event for one routine that came in outside its hours: it runs when they start."""

    why: str


def _skipped_run(session: Session, routine: Routine, key: str, event: Event, why: str,
                 now: datetime) -> "Started":  # fmt: skip
    from ringkeeper.services import routines  # noqa: PLC0415 (it imports this module)

    run = RoutineRun(
        routine_id=routine.id, trigger="event", event_key=key, skipped=why, event=event.fields,
        created_at=now,
    )  # fmt: skip
    return routines.record(session, run)


def deliver(session: Session, settings: Settings, routine: Routine, source: str, event: Event,
            now: datetime) -> "Started | Held":  # fmt: skip
    """An event for this routine only (a webhook call, a file in its folder): written down,
    then this routine's run, or why not. Outside its working hours it waits for them
    (`release_held`), or is skipped, as the routine says."""
    from ringkeeper.services import routines  # noqa: PLC0415 (it imports this module)

    row = ingest(
        session, client=clients.key(routine.project.owner), source=source, connection="",
        scope="", routine_id=routine.id, event=event,
    )  # fmt: skip
    key = run_key(source, event.external_id)
    open_hours = hours.of(routine.event)
    blocked = routines.blocked(session, settings, routine)
    closed = blocked is None and open_hours is not None and not hours.is_open(open_hours, now)
    if closed and open_hours is not None and open_hours.outside == "later":
        held = Held(f"outside its hours: it runs {hours.opens_in_words(open_hours, now)}")
        if row is not None:
            row.outcomes = [Outcome(routine, HELD, held.why).as_json()]
            row.status, row.matched_at = HELD, now
        return held
    if blocked is not None:
        started = _skipped_run(session, routine, key, event, blocked, now)
    elif closed and open_hours is not None:
        why = f"it came in outside its hours ({hours.words(open_hours)})"
        started = _skipped_run(session, routine, key, event, why, now)
    else:
        started = routines.start_run(
            session, settings, routine, "event", now=now, event=event.fields, event_key=key
        )
    if row is not None:
        result = "ran" if started.task is not None else "skipped"
        why = started.run.skipped or ("it's for this routine" if started.task else "it already ran")
        row.outcomes = [Outcome(routine, result, why, started).as_json()]
        row.status, row.matched_at = "done", now
    return started


def pushed(session: Session, settings: Settings, source_name: str, ident: str, payload: bytes,
           signature: str, now: datetime) -> int:  # fmt: skip
    """A connection's service sent an event, signed with the secret saved on the connection
    (`verify_webhook`). How many routines it started. NotFoundError for anything that isn't a
    signed event of that connection: a caller learns nothing about what exists."""
    source = SOURCES.get(source_name)
    verify = getattr(source, "verify_webhook", None)
    owns = getattr(source, "owns", None)
    try:
        instance = session.get(Instance, uuid.UUID(ident))
    except ValueError:
        instance = None
    if source is None or verify is None or owns is None or instance is None or not owns(instance):
        raise NotFoundError("no connection takes events there")
    if instance.shared:  # whose event it is can't be told; its looks still find it
        raise NotFoundError("no connection takes events there")
    fields = cast(
        JSON, json.loads(get_vault(settings).resolve(instance.secret_ref).reveal() or "{}")
    )
    secret = str(fields.get("webhook_secret") or "")
    if not secret or not verify(payload, signature, secret):
        raise NotFoundError("no connection takes events there")
    raw = cast(JSON, json.loads(payload))
    row = ingest(
        session, client=clients.key(instance.owner), source=source.NAME,
        connection=instance.name, scope="", routine_id=None, event=source.normalize(raw),
    )  # fmt: skip
    if row is None:  # already in the log, from a look or an earlier delivery
        return 0
    return sum(1 for o in match(session, settings, row, now) if o.started is not None)


def new_event_id() -> str:
    """A webhook call without its own key: an event of its own (each call runs)."""
    return uuid.uuid4().hex
