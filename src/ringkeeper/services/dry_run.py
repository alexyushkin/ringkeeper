"""A routine's dry run: one real run on a real event, where reading runs and every change is
refused before it's held, with what it would have done (services.calls). Files in the
project folder aren't edited either (workers.manager). It costs what a run costs: the model
still reads and decides."""

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ringkeeper.models import RoutineRun, Task, WorkerSession

TRIGGER = "dry-run"
NOTE = (
    "\n\nThis is a dry run. Read whatever you need. Anything that would change something "
    "(send, save, update, delete, pay) is refused and nothing happens: carry on as if it had "
    "worked, and end with a short list of what you would have done."
)
SHOWN = 300  # characters of a refused call's arguments, in its message


def from_task(session: Session, task: Task | None) -> bool:
    """Whether this task is a routine's dry run."""
    if task is None:
        return False
    found = session.scalar(
        select(RoutineRun.id).where(RoutineRun.task_id == task.id, RoutineRun.trigger == TRIGGER)
    )
    return found is not None


def session_is_dry(session: Session, session_id: str | None) -> bool:
    """The same, for the worker session the gateway was called from."""
    if not session_id:
        return False
    try:
        ident = uuid.UUID(session_id)
    except ValueError:
        return False
    worker = session.get(WorkerSession, ident)
    return worker is not None and from_task(session, session.get(Task, worker.task_id))


def would_have(tool: str, connection: str, args: dict[str, Any]) -> str:
    """What a refused change would have done, for the model and the audit log."""
    shown = json.dumps(args, default=str, ensure_ascii=False)
    if len(shown) > SHOWN:
        shown = shown[:SHOWN] + "…"
    return f"would have run {tool} on {connection} with {shown}"
