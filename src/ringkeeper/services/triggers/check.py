"""Check match: the latest real event a routine's trigger would see, and whether it passes,
in words. Free: reading only (through the gateway, as the routine's project), and no model.

A source that can say what's newest (`latest`: Gmail, Stripe, n8n) is asked now; the others
answer from the event log. Of the newest few, the newest that passes is shown, or the newest
one with why it doesn't. A dry run (services.dry_run) then runs the routine on that event.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ringkeeper.errors import RingkeeperError
from ringkeeper.models import Routine, RoutineRun, TriggerEvent
from ringkeeper.services.triggers import SOURCES, hours, pipeline
from ringkeeper.services.triggers.base import Event
from ringkeeper.services.triggers.filters import Verdict, verdict

FROM_LOG = 20
SELF = "the connected account did it itself (so a routine can't set itself off)"


@dataclass(frozen=True)
class Watched:
    """What a check needs from a routine, read before any slow call."""

    id: str
    project: str
    config: dict[str, Any]
    client: str | None
    blocked: str | None


@dataclass(frozen=True)
class Look:
    found: bool
    passes: bool = False
    why: str = ""
    event: Event | None = None
    note: str | None = None  # paused, or where the event came from
    fields: dict[str, Any] = field(default_factory=dict[str, Any])

    def as_json(self) -> dict[str, Any]:
        event = self.event
        return {
            "found": self.found, "passes": self.passes, "why": self.why, "note": self.note,
            "what": event.fields.get("what") if event else None,
            "type": event.type if event else None,
            "occurred_at": event.occurred_at.isoformat() if event else None,
            "fields": self.fields,
        }  # fmt: skip


def watched(session: Session, settings: Any, routine: Routine) -> Watched:
    from ringkeeper.services import routines  # noqa: PLC0415 (it imports this module's package)

    config = dict(routine.event or {})
    config.update(pipeline.route_of(session, str(config.get("connection") or "")))
    client = pipeline.client_of(session, routine.project, str(config.get("connection") or ""))
    blocked = routines.blocked(session, settings, routine)
    open_hours = hours.of(config)
    now = datetime.now(UTC)
    if blocked is None and open_hours is not None and not hours.is_open(open_hours, now):
        blocked = f"it's outside its hours, which start {hours.opens_in_words(open_hours, now)}"
    return Watched(str(routine.id), routine.project.name, config, client, blocked)


def judge(config: Mapping[str, Any], event: Event) -> Verdict:
    """Whether the routine would run on this event (its trigger turned on, within its limits)."""
    if event.from_self and not config.get("allow_self"):
        return Verdict(False, SELF)
    open_hours = hours.of(config)
    if (
        open_hours is not None and open_hours.outside == "skip"
        and not hours.is_open(open_hours, event.occurred_at)
    ):  # fmt: skip
        return Verdict(False, f"it came in outside its hours ({hours.words(open_hours)})")
    return verdict(cast(dict[str, Any] | None, config.get("filters")), event.fields)


def from_log(session: Session, routine: Routine, client: str | None) -> list[Event]:
    """The newest events already in the log that this routine's trigger watches."""
    key = pipeline.watch_key(routine)
    if key is None or client is None:
        return []
    source, connection, scope = key
    rows = session.scalars(
        select(TriggerEvent)
        .where(
            TriggerEvent.client == client, TriggerEvent.source == source,
            TriggerEvent.connection == connection, TriggerEvent.scope == scope,
            TriggerEvent.routine_id.is_(None),
        )
        .order_by(TriggerEvent.occurred_at.desc())
        .limit(FROM_LOG)
    ).all()  # fmt: skip
    return [
        Event(r.type, r.external_id, r.occurred_at, pipeline.fields_of(r), r.from_self)
        for r in rows
    ]


async def latest(watch: Watched) -> list[Event] | None:
    """The newest few events, asked of the service now. None: the source can't say."""
    source = SOURCES.get(str(watch.config.get("source")))
    ask = getattr(source, "latest", None)
    if source is None or ask is None:
        return None
    read = pipeline.reader(
        watch.project, f"check:{watch.id}", source.NAME, str(watch.config.get("connection") or "")
    )
    return [source.normalize(raw) for raw in await ask(read, watch.config)]


def pick(watch: Watched, events: list[Event], where: str) -> Look:
    if not events:
        return Look(False, why="Nothing has happened yet that this trigger would see.")
    judged = [(e, judge(watch.config, e)) for e in events]
    event, said = next(((e, v) for e, v in judged if v.passed), judged[0])
    note = where if watch.blocked is None else f"{where} It won't run now: {watch.blocked}."
    return Look(True, said.passed, said.why, event, note, event.fields)


async def check(watch: Watched, logged: list[Event]) -> Look:
    """The latest event and its verdict. `logged`: from_log, read beforehand."""
    if watch.client is None:
        return Look(False, why="This project can't use that connection.")
    try:
        asked = await latest(watch)
    except RingkeeperError as error:
        return Look(False, why=f"Couldn't read it just now: {error}")
    if asked is not None:
        return pick(watch, asked, "The latest from the account itself.")
    return pick(watch, logged, "The latest Ringkeeper has seen since the trigger was on.")


def at(look: Look) -> datetime | None:
    return look.event.occurred_at if look.event else None


# --- The event log, and a trigger's numbers ---

LOG_LIMIT = 50
NOT_YET = {"result": "waiting", "why": "not looked at yet: within half a minute"}


def log_of(session: Session, routine: Routine, limit: int = LOG_LIMIT) -> list[dict[str, Any]]:
    """What this routine's trigger saw, newest first, with what this routine did and why."""
    config = dict(routine.event or {})
    key = pipeline.watch_key(routine)
    client = pipeline.client_of(session, routine.project, str(config.get("connection") or ""))
    mine = TriggerEvent.routine_id == routine.id
    query = select(TriggerEvent)
    if key is not None and client is not None:
        source, connection, scope = key
        watched_too = (
            (TriggerEvent.client == client) & (TriggerEvent.source == source)
            & (TriggerEvent.connection == connection) & (TriggerEvent.scope == scope)
            & TriggerEvent.routine_id.is_(None)
        )  # fmt: skip
        query = query.where(mine | watched_too)
    else:
        query = query.where(mine)
    rows = session.scalars(
        query.order_by(TriggerEvent.occurred_at.desc(), TriggerEvent.created_at.desc()).limit(limit)
    ).all()
    found: list[dict[str, Any]] = []
    for row in rows:
        said = next(
            (o for o in cast(list[dict[str, Any]], row.outcomes or [])
             if o.get("routine") == str(routine.id)),
            NOT_YET if row.status == "new" else {"result": "skipped", "why": "it wasn't this "
                                                 "routine's to run when it came in"},
        )  # fmt: skip
        found.append({
            "id": str(row.id), "at": row.occurred_at.isoformat(), "type": row.type,
            "what": row.payload.get("what"), "link": row.payload.get("link"),
            "result": said.get("result"), "why": said.get("why"), "task": said.get("task"),
        })  # fmt: skip
    return found


def numbers(session: Session, routine: Routine) -> dict[str, Any]:
    """A trigger's numbers: when it last started a run, how many runs events started, when
    it last looked, and the last look's error."""
    state = dict(routine.state or {})
    runs = session.scalar(
        select(func.count()).select_from(RoutineRun).where(
            RoutineRun.routine_id == routine.id, RoutineRun.trigger == "event",
            RoutineRun.task_id.is_not(None),
        )
    ) or 0  # fmt: skip
    last = cast(dict[str, Any], state.get("last_event") or {})
    open_hours = hours.of(routine.event)
    now = datetime.now(UTC)
    opens = (
        hours.next_open(open_hours, now).isoformat()
        if open_hours is not None and not hours.is_open(open_hours, now)
        else None
    )
    return {
        "fired_at": last.get("at"), "event_runs": runs, "looked_at": state.get("polled_at"),
        "error": state.get("error"),
        "hours": hours.words(open_hours) if open_hours is not None else None,
        "opens_at": opens,
    }  # fmt: skip
