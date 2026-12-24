"""Agents and routines (services.agents, services.routines), and routines' webhooks.

A webhook call needs no sign-in: the routine's secret, in its address, is the
check. On the desktop it answers only on this computer (desktop.server); outside
webhooks come with the cloud hub.
"""

import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from ringkeeper.api.auth import AdminDep
from ringkeeper.api.deps import OWNER, SessionDep, WriteSessionDep, require_owner
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Agent, Instance, Routine
from ringkeeper.schemas import Input, ModelId
from ringkeeper.services import (
    admin_audit,
    agents,
    dry_run,
    projects,
    routine_results,
    routines,
    triggers,
)
from ringkeeper.services.agents import AgentIn
from ringkeeper.services.routines import RoutineIn
from ringkeeper.services.triggers import check, pipeline

router = APIRouter(dependencies=[AdminDep, Depends(require_owner)])
hooks = APIRouter()

MAX_HOOK_BYTES = 64_000

# --- Agents ---


class AgentBody(Input):
    name: Annotated[str, Field(min_length=1, max_length=63)]
    instructions: Annotated[str, Field(max_length=agents.MAX_INSTRUCTIONS)] = ""
    connections: list[Annotated[str, Field(max_length=63)]] = Field(default_factory=list[str])
    model: ModelId | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    autonomy: Literal["strict", "standard", "relaxed"] | None = None
    memory: Literal["local", "notion"] | None = None

    def data(self) -> AgentIn:
        return AgentIn(
            self.name, self.instructions, tuple(self.connections), self.model, self.effort,
            self.autonomy, self.memory,
        )  # fmt: skip


class AgentOut(BaseModel):
    name: str
    instructions: str
    connections: list[str]
    model: str | None
    effort: str | None
    autonomy: str | None
    memory: str | None = None
    routines: int = 0
    project: str = ""
    client: str = ""


def _agent_out(agent: Agent, routine_count: int = 0) -> AgentOut:
    return AgentOut(
        name=agent.name, instructions=agent.instructions, connections=list(agent.connections),
        model=agent.model, effort=agent.effort, autonomy=agent.autonomy, memory=agent.memory,
        routines=routine_count,
    )  # fmt: skip


@router.get("/projects/{name}/agents")
def list_agents(name: str, session: SessionDep) -> list[AgentOut]:
    counts: dict[str, int] = {}
    for routine in routines.list_routines(session, name):
        counts[routine.agent.name] = counts.get(routine.agent.name, 0) + 1
    return [_agent_out(a, counts.get(a.name, 0)) for a in agents.list_agents(session, name)]


@router.get("/agents")
def list_all_agents(
    session: SessionDep, client: str | None = None, project: str | None = None
) -> list[AgentOut]:
    """Every project's agents (the Agents page), narrowed like the switcher."""
    counts: dict[object, int] = {}
    for routine in routines.list_routines(session, project, client):
        counts[routine.agent_id] = counts.get(routine.agent_id, 0) + 1
    return [
        _agent_out(agent, counts.get(agent.id, 0)).model_copy(
            update={"project": found.name, "client": found.owner}
        )
        for agent, found in agents.list_all(session, client=client, project=project)
    ]


@router.post("/projects/{name}/agents", status_code=201)
def create_agent(name: str, data: AgentBody, session: WriteSessionDep) -> AgentOut:
    agent = agents.create_agent(session, name, data.data())
    admin_audit.record(session, "agent.create", f"added agent {agent.name}", by=OWNER, project=name)
    return _agent_out(agent)


@router.put("/projects/{name}/agents/{agent}")
def update_agent(name: str, agent: str, data: AgentBody, session: WriteSessionDep) -> AgentOut:
    changed = agents.update_agent(session, name, agent, data.data())
    admin_audit.record(
        session, "agent.update", f"changed agent {changed.name}", by=OWNER, project=name
    )
    return _agent_out(changed)


@router.delete("/projects/{name}/agents/{agent}", status_code=204)
def delete_agent(name: str, agent: str, session: WriteSessionDep) -> None:
    agents.delete_agent(session, name, agent)
    admin_audit.record(session, "agent.delete", f"removed agent {agent}", by=OWNER, project=name)


# --- Routines ---


class RoutineBody(Input):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    agent: Annotated[str, Field(min_length=1, max_length=63)]
    prompt: Annotated[str, Field(min_length=1, max_length=20_000)]
    trigger: Literal["schedule", "event", "manual"]
    schedule: dict[str, Any] | None = None
    event: dict[str, Any] | None = None
    budget_usd: Annotated[float, Field(gt=0, le=1000)] | None = None
    max_steps: Annotated[int, Field(ge=1, le=500)] = 40
    max_minutes: Annotated[int, Field(ge=1, le=240)] = 15
    max_runs_per_day: Annotated[int, Field(ge=1, le=500)] = 10
    max_runs_per_hour: Annotated[int, Field(ge=1, le=100)] | None = None  # event routines
    notify: Literal["app", "channels", "none"] = "app"
    catch_up: bool = True
    tz: Annotated[str, Field(max_length=64)] | None = None  # the browser's time zone

    def data(self) -> RoutineIn:
        return RoutineIn(
            self.name, self.agent, self.prompt, self.trigger, self.schedule, self.event,
            self.budget_usd, self.max_steps, self.max_minutes, self.max_runs_per_day,
            self.notify, self.catch_up, self.max_runs_per_hour,
        )  # fmt: skip


class RoutineOut(BaseModel):
    id: str
    project: str
    client: str
    agent: str
    name: str
    prompt: str
    trigger: str
    when: str  # in words
    schedule: dict[str, Any] | None
    event: dict[str, Any] | None
    budget_usd: float | None
    max_steps: int
    max_minutes: int
    max_runs_per_day: int
    max_runs_per_hour: int | None = None
    notify: str
    catch_up: bool
    paused: bool
    project_paused: bool
    next_run_at: datetime | None
    hook_path: str | None  # POST here (on the webhooks' address) to run it
    hook_url: str | None = None  # desktop: the whole address, on this computer
    # A server install: where the routine's Stripe account may send signed events.
    pushed_path: str | None = None
    # An event routine's numbers: last started a run, runs events started, last look, error.
    trigger_numbers: dict[str, Any] | None = None
    last_run_at: datetime | None = None
    last_status: str | None = None  # the last run's task status, or "skipped"
    # The last 30 days: what became of its approvals, its runs and cost, and whether to take
    # a look (services.routine_results). Nothing pauses by itself.
    results: dict[str, Any] | None = None


def _routine_out(session: SessionDep, routine: Routine) -> RoutineOut:
    last = routines.last_runs(session, [routine.id]).get(routine.id)
    settings = get_settings()
    hook = f"/hooks/{routine.id}/{routine.hook_secret}" if routine.hook_secret else None
    status = None
    if last is not None:
        task = session.get(routines.Task, last.task_id) if last.task_id else None
        status = task.status.value if task is not None else "skipped" if last.skipped else None
    return RoutineOut(
        id=str(routine.id), project=routine.project.name, client=routine.project.owner,
        agent=routine.agent.name, name=routine.name, prompt=routine.prompt,
        trigger=routine.trigger, when=routines.describe_when(routine),
        schedule=routine.schedule, event=routine.event, budget_usd=routine.budget_usd,
        max_steps=routine.max_steps, max_minutes=routine.max_minutes,
        max_runs_per_day=routine.max_runs_per_day, max_runs_per_hour=routine.max_runs_per_hour,
        notify=routine.notify,
        catch_up=routine.catch_up, paused=routine.paused,
        project_paused=routine.project.paused, next_run_at=routine.next_run_at,
        hook_path=hook,
        hook_url=f"http://127.0.0.1:{settings.hooks_port}{hook}"
        if hook and settings.mode == "desktop" and settings.hooks_port
        else None,
        pushed_path=_pushed_path(session, routine) if settings.mode != "desktop" else None,
        trigger_numbers=check.numbers(session, routine) if routine.trigger == "event" else None,
        last_run_at=last.created_at if last is not None else None, last_status=status,
        results=routine_results.for_routines(session, [routine.id])[routine.id].out(),
    )  # fmt: skip


def _pushed_path(session: SessionDep, routine: Routine) -> str | None:
    """Where the routine's connection takes signed events, for a source that does."""
    config = dict(routine.event or {})
    source = triggers.SOURCES.get(str(config.get("source")))
    if source is None or getattr(source, "verify_webhook", None) is None:
        return None
    found = session.scalar(select(Instance).where(Instance.name == config.get("connection")))
    return f"/hooks/{source.NAME}/{found.id}/events" if found is not None else None


@router.get("/routine-templates")
def templates() -> dict[str, dict[str, Any]]:
    """Starting points: daily digest, new-lead follow-up draft, weekly report, data sync check."""
    return routines.TEMPLATES


@router.get("/watching")
def watching(
    session: SessionDep, project: str | None = None, client: str | None = None
) -> dict[str, Any]:
    """Home's Automation watch line."""
    return routines.watching(session, project, client)


@router.get("/routines")
def list_routines(
    session: SessionDep, project: str | None = None, client: str | None = None
) -> list[RoutineOut]:
    return [_routine_out(session, r) for r in routines.list_routines(session, project, client)]


@router.post("/projects/{name}/routines", status_code=201)
def create_routine(name: str, data: RoutineBody, session: WriteSessionDep) -> RoutineOut:
    """A new routine starts paused: try it with a test run, then turn it on."""
    routine = routines.create_routine(session, name, data.data(), tz=data.tz)
    admin_audit.record(
        session, "routine.create", f"added routine {routine.name} (paused)", by=OWNER,
        project=name,
    )  # fmt: skip
    return _routine_out(session, routine)


@router.get("/routines/{ident}")
def get_routine(ident: str, session: SessionDep) -> RoutineOut:
    return _routine_out(session, routines.get_routine(session, ident))


@router.put("/routines/{ident}")
def update_routine(ident: str, data: RoutineBody, session: WriteSessionDep) -> RoutineOut:
    routine = routines.update_routine(session, ident, data.data())
    admin_audit.record(
        session, "routine.update", f"changed routine {routine.name}", by=OWNER,
        project=routine.project.name,
    )  # fmt: skip
    return _routine_out(session, routine)


class PauseIn(Input):
    paused: bool


@router.post("/routines/{ident}/paused")
def pause_routine(ident: str, data: PauseIn, session: WriteSessionDep) -> RoutineOut:
    routine = routines.set_paused(session, ident, data.paused)
    admin_audit.record(
        session, "routine.pause" if data.paused else "routine.resume",
        f"{'paused' if data.paused else 'turned on'} routine {routine.name}", by=OWNER,
        project=routine.project.name,
    )  # fmt: skip
    return _routine_out(session, routine)


@router.post("/projects/{name}/routines/paused")
def pause_project_routines(name: str, data: PauseIn, session: WriteSessionDep) -> dict[str, bool]:
    project = projects.get_project(session, name)
    project.paused = data.paused
    admin_audit.record(
        session, "routine.pause" if data.paused else "routine.resume",
        f"{'paused' if data.paused else 'resumed'} {project.title}'s routines", by=OWNER,
        project=name,
    )  # fmt: skip
    return {"paused": project.paused}


@router.delete("/routines/{ident}", status_code=204)
def delete_routine(ident: str, session: WriteSessionDep) -> None:
    routine = routines.get_routine(session, ident)
    name, project = routine.name, routine.project.name
    routines.delete_routine(session, ident)
    admin_audit.record(
        session, "routine.delete", f"removed routine {name}", by=OWNER, project=project
    )


class RunIn(Input):
    test: bool = False  # a test run: runs while paused, and isn't counted toward the day


@router.post("/routines/{ident}/run")
def run_routine(ident: str, data: RunIn, session: WriteSessionDep) -> dict[str, Any]:
    """Run now (or a test run): one run, as its agent, within its limits."""
    routine = routines.get_routine(session, ident)
    started = routines.start_run(
        session, get_settings(), routine, "test" if data.test else "manual"
    )
    admin_audit.record(
        session, "routine.run", f"{'test run' if data.test else 'ran'} routine {routine.name}",
        by=OWNER, project=routine.project.name,
    )  # fmt: skip
    return {
        "run": str(started.run.id),
        "task_id": str(started.task.id) if started.task else None,
        "skipped": started.run.skipped,
    }


async def _look(ident: str) -> tuple[check.Look, str]:
    """Check match's look for this routine, and its name. Reads the database before the
    service is asked, with no transaction open while it answers."""
    settings = get_settings()
    with session_scope(commit=False) as session:
        routine = routines.get_routine(session, ident)
        if routine.trigger != "event":
            raise RuleViolationError(
                "Only a routine that starts when something happens has events."
            )
        watch = check.watched(session, settings, routine)
        logged = check.from_log(session, routine, watch.client)
        name = routine.name
    return await check.check(watch, logged), name


@router.post("/routines/{ident}/check")
async def check_match(ident: str) -> dict[str, Any]:
    """The latest real event this trigger would see, and whether it passes and why. Reads
    only; no model runs, so it's free."""
    look, _ = await _look(ident)
    return look.as_json()


@router.post("/routines/{ident}/dry-run")
async def dry_run_routine(ident: str) -> dict[str, Any]:
    """One run on the event Check match shows: reading runs, and every change is refused and
    reported as what it would have done (services.dry_run). The model runs, so it costs what
    a run costs, and counts toward the client's monthly cap. A routine on a schedule (or run by
    hand) has no event: its dry run is one run of its prompt, the same way."""
    with session_scope(commit=False) as session:
        on_event = routines.get_routine(session, ident).trigger == "event"
    if not on_event:
        with session_scope() as session:
            routine = routines.get_routine(session, ident)
            started = routines.start_run(session, get_settings(), routine, dry_run.TRIGGER)
            admin_audit.record(
                session, "routine.run", f"dry run of routine {routine.name}", by=OWNER,
                project=routine.project.name,
            )  # fmt: skip
            return {
                "run": str(started.run.id),
                "task_id": str(started.task.id) if started.task else None,
                "skipped": started.run.skipped,
                "what": None,
            }
    look, name = await _look(ident)
    if not look.found:
        raise RuleViolationError(look.why)
    with session_scope() as session:
        routine = routines.get_routine(session, ident)
        started = routines.start_run(
            session, get_settings(), routine, dry_run.TRIGGER, event=look.fields
        )
        admin_audit.record(
            session, "routine.run", f"dry run of routine {name}", by=OWNER,
            project=routine.project.name,
        )  # fmt: skip
        return {
            "run": str(started.run.id),
            "task_id": str(started.task.id) if started.task else None,
            "skipped": started.run.skipped,
            "what": look.fields.get("what"),
        }


class HoursIn(BaseModel):
    hours: dict[str, Any] | None = None  # days, start, end, outside; None: any time
    project: str | None = None  # one project's routines; None: every routine
    tz: str = "UTC"  # the owner's, when `hours` doesn't say


@router.put("/routine-hours")
def apply_hours(data: HoursIn, session: WriteSessionDep) -> dict[str, Any]:
    """The same working hours on every routine that starts when something happens, in one
    project or everywhere. Each keeps its place and what's held for it."""
    if data.project is not None:
        projects.get_project(session, data.project)
    changed = routines.apply_hours(session, data.hours, project=data.project, tz=data.tz)
    where = f"in {data.project}" if data.project else "everywhere"
    said = "removed working hours" if not data.hours else "set working hours"
    admin_audit.record(
        session, "routine.update", f"{said} on {len(changed)} routines {where}", by=OWNER,
        project=data.project,
    )  # fmt: skip
    return {"changed": len(changed), "routines": [r.name for r in changed]}


@router.get("/routines/{ident}/events")
def routine_events(ident: str, session: SessionDep, limit: int = 50) -> list[dict[str, Any]]:
    """The event log: what this routine's trigger saw, newest first, and what it did and why."""
    routine = routines.get_routine(session, ident)
    return check.log_of(session, routine, min(max(limit, 1), 200))


@router.get("/routines/{ident}/runs")
def routine_runs(
    ident: str, session: SessionDep, response: Response, limit: int = 50, cursor: str | None = None
) -> list[dict[str, Any]]:
    """The headers say how many there are and how to get the next page."""
    page = routines.history_page(session, ident, min(max(limit, 1), 500), cursor)
    page.tell(response)
    return [r.__dict__ for r in page.items]


# --- Webhooks ---


@hooks.post("/hooks/{source}/{ident}/events", status_code=202)
async def pushed_event(
    source: str, ident: str, request: Request, session: WriteSessionDep
) -> dict[str, Any]:
    """An event a connection's service sends as it happens (Stripe, to a server it can
    reach), signed with the secret saved on that connection. Anything unsigned is 404."""
    raw = await request.body()
    if len(raw) > MAX_HOOK_BYTES:
        raise HTTPException(413, detail=f"at most {MAX_HOOK_BYTES} bytes")
    signature = request.headers.get("stripe-signature") or ""
    started = pipeline.pushed(
        session, get_settings(), source, ident, raw, signature, datetime.now(UTC)
    )
    return {"started": started}


@hooks.post("/hooks/{ident}/{secret}", status_code=202)
async def webhook(
    ident: str, secret: str, request: Request, session: WriteSessionDep
) -> dict[str, Any]:
    """Run the routine once with the call's body (JSON, or text) as its event. An
    `Idempotency-Key` header makes a repeated call the same event (one run)."""
    raw = await request.body()
    if len(raw) > MAX_HOOK_BYTES:
        raise HTTPException(413, detail=f"at most {MAX_HOOK_BYTES} bytes")
    try:
        body: Any = json.loads(raw) if raw else {}
    except ValueError:
        body = raw.decode("utf-8", "replace")
    key = request.headers.get("idempotency-key") or request.headers.get("x-request-id")
    started = routines.hook(
        session, get_settings(), ident, secret, body, key[:200] if key else None
    )
    if isinstance(started, pipeline.Held):  # outside its hours: it runs when they start
        return {"run": None, "started": False, "skipped": None, "later": started.why}
    return {"run": str(started.run.id), "started": started.task is not None,
            "skipped": started.run.skipped}  # fmt: skip
