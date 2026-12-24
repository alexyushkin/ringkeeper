"""Try it: after the owner edits an approval and keeps a rule for next time, run the same
routine again on up to 5 of its past cases, as dry runs, to see whether the rule takes.

Only a routine's own past runs, so every case is the same client's, read through the same
agent and connections. Each is a dry run (services.dry_run): reading works, and anything it
would send or change is refused and listed instead. The cost is shown first, estimated from
what those runs cost before; nothing starts until the owner says so.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ringkeeper.config import Settings
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Decision, Routine, RoutineRun, WorkerSession
from ringkeeper.services import decisions, dry_run, routines

MOST = 5
SKIPPED_TRIGGERS = ("test", dry_run.TRIGGER)
NOT_A_ROUTINE = "Try it runs a routine on its past cases; this came from a request."


@dataclass
class Case:
    run_id: str
    when: datetime
    what: str


def _routine_of(session: Session, decision: Decision) -> Routine | None:
    if decision.task_id is None:
        return None
    run = session.scalar(select(RoutineRun).where(RoutineRun.task_id == decision.task_id))
    return session.get(Routine, run.routine_id) if run is not None else None


def _past(session: Session, routine: Routine, decision: Decision) -> list[RoutineRun]:
    query = (
        select(RoutineRun)
        .where(
            RoutineRun.routine_id == routine.id,
            RoutineRun.task_id.is_not(None),
            RoutineRun.task_id != decision.task_id,
            RoutineRun.trigger.not_in(SKIPPED_TRIGGERS),
        )
        .order_by(RoutineRun.created_at.desc())
    )
    found: list[RoutineRun] = []
    for run in session.scalars(query):
        if routine.trigger == "event" and not run.event:
            continue  # its event is gone (kept 30 days at most for Workspace content)
        found.append(run)
        if len(found) == MOST:
            break
    return found


def _cost(session: Session, runs: list[RoutineRun]) -> float | None:
    """What one of these runs cost, on average: None when none of them says."""
    costs: list[float] = []
    for run in runs:
        total = session.scalar(
            select(func.sum(WorkerSession.cost_usd)).where(WorkerSession.task_id == run.task_id)
        )
        if total is not None:
            costs.append(float(total))
    return sum(costs) / len(costs) if costs else None


def cases(session: Session, ident: str) -> dict[str, Any]:
    """What Try it would run, and roughly what it costs. Reads only."""
    decision = decisions.get_decision(session, ident)
    routine = _routine_of(session, decision)
    if routine is None:
        return {"available": False, "why": NOT_A_ROUTINE}
    runs = _past(session, routine, decision)
    if not runs:
        return {"available": False, "why": f"{routine.name} has no past cases to try yet."}
    each = _cost(session, runs)
    return {
        "available": True,
        "routine": routine.name,
        "routine_id": str(routine.id),
        "cases": [
            {
                "run_id": str(r.id),
                "when": r.created_at.isoformat(),
                "what": str((r.event or {}).get("what") or routine.name)[:200],
            }
            for r in runs
        ],
        "each_usd": round(each, 4) if each is not None else None,
        "estimate_usd": round(each * len(runs), 4) if each is not None else None,
    }


def start(
    session: Session, settings: Settings, ident: str, run_ids: list[str]
) -> list[dict[str, Any]]:
    """Dry runs of the routine on the cases chosen from `cases`: no more than 5, and only its
    own. Each counts toward the client's monthly cap, not toward the routine's daily limit."""
    decision = decisions.get_decision(session, ident)
    routine = _routine_of(session, decision)
    if routine is None:
        raise RuleViolationError(NOT_A_ROUTINE)
    allowed = {str(r.id): r for r in _past(session, routine, decision)}
    chosen = [allowed[i] for i in dict.fromkeys(run_ids) if i in allowed][:MOST]
    if not chosen:
        raise RuleViolationError("Choose at least one of the past cases shown.")
    started: list[dict[str, Any]] = []
    for run in chosen:
        begun = routines.start_run(session, settings, routine, dry_run.TRIGGER, event=run.event)
        started.append({
            "case": str(run.id), "task_id": str(begun.task.id) if begun.task else None,
            "skipped": begun.run.skipped,
        })  # fmt: skip
    return started
