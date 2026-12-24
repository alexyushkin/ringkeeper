"""Is a routine worth keeping? What became of what it asked you to approve over the last 30
days, and what it cost.

Each approval one of its runs held counts once, by what you did with it:

- **accepted as is**: approved without a change (it ran, or it ran and failed);
- **edited**: you edited it before approving or denying it (the edited one counts; the one it
  replaced doesn't count again);
- **denied**: you said no;
- **ignored**: nobody answered before it ran out.

An approval closed because its task was stopped isn't a verdict on the routine's work, so it
isn't counted. Below half accepted as is, after at least 10 results, the routine's page
suggests a look: change its instructions, or pause it. Nothing is ever paused by this.

Cost is the AI cost of all its runs in the window (dry runs and test runs too), as the model
SDK estimates it from list prices: not a bill.
"""

import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ringkeeper.models import (
    Decision,
    DecisionKind,
    DecisionStatus,
    RoutineRun,
    WorkerSession,
)

DAYS = 30
AT_LEAST = 10  # results before a review is suggested
ACCEPTED_BELOW = 0.5
STOPPED = "task stopped"  # services.tasks: an approval closed because its task was stopped


@dataclass
class Results:
    accepted: int = 0
    edited: int = 0
    denied: int = 0
    ignored: int = 0
    runs: int = 0
    cost_usd: float | None = None
    days: int = DAYS

    @property
    def total(self) -> int:
        return self.accepted + self.edited + self.denied + self.ignored

    @property
    def review(self) -> bool:
        """Suggest a look: at least 10 results, and fewer than half accepted as is."""
        return self.total >= AT_LEAST and self.accepted / self.total < ACCEPTED_BELOW

    def out(self) -> dict[str, Any]:
        share = round(self.accepted / self.total, 2) if self.total else None
        return {**asdict(self), "total": self.total, "review": self.review, "accepted_share": share}


BY_STATUS = {
    DecisionStatus.EXECUTED: "accepted",
    DecisionStatus.FAILED: "accepted",  # approved as is; the service then failed
    DecisionStatus.DENIED: "denied",
    DecisionStatus.EXPIRED: "ignored",
}


def verdict(decision: Decision) -> str | None:
    """What the owner did with one held call: accepted, edited, denied, ignored, or None (it
    doesn't count: still open, replaced by its edit, or closed when its task was stopped)."""
    payload = decision.payload or {}
    kind = BY_STATUS.get(decision.status)
    if kind is None or payload.get("replaced_by"):
        return None
    if payload.get("edited_from"):
        return "edited"
    if kind == "denied" and decision.reason == STOPPED:
        return None
    return kind


def for_routines(
    session: Session, routine_ids: list[uuid.UUID], now: datetime | None = None
) -> dict[uuid.UUID, Results]:
    """Each routine's results over the last 30 days. Three queries, whatever the count."""
    since = (now or datetime.now(UTC)) - timedelta(days=DAYS)
    found = {ident: Results() for ident in routine_ids}
    if not routine_ids:
        return found
    runs = session.execute(
        select(RoutineRun.routine_id, RoutineRun.task_id).where(
            RoutineRun.routine_id.in_(routine_ids),
            RoutineRun.created_at >= since,
            RoutineRun.task_id.is_not(None),
        )
    ).tuples()
    owner_of: dict[uuid.UUID, uuid.UUID] = {}
    for routine_id, task_id in runs:
        if task_id is not None:
            owner_of[task_id] = routine_id
            found[routine_id].runs += 1
    if not owner_of:
        return found
    held = session.scalars(
        select(Decision).where(
            Decision.kind == DecisionKind.APPROVE, Decision.task_id.in_(list(owner_of))
        )
    )
    for decision in held:
        kind = verdict(decision)
        routine = owner_of.get(decision.task_id) if decision.task_id else None
        if kind is not None and routine is not None:
            results = found[routine]
            setattr(results, kind, getattr(results, kind) + 1)
    costs = session.execute(
        select(WorkerSession.task_id, func.sum(WorkerSession.cost_usd))
        .where(WorkerSession.task_id.in_(list(owner_of)))
        .group_by(WorkerSession.task_id)
    ).tuples()
    for task_id, cost in costs:
        if cost is None:
            continue
        results = found[owner_of[task_id]]
        results.cost_usd = round((results.cost_usd or 0.0) + float(cost), 4)
    return found
