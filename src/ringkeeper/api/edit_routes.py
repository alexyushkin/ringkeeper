"""Editing an approval, and learning from it: the edited text as a new held call (every check
again, its own hash), "Remember this for next time?" (saved only when the owner saves it),
and Try it on up to 5 of the routine's past cases, cost first."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from ringkeeper.adapters.base import PlanLimitError, ToolError
from ringkeeper.api.auth import AdminDep
from ringkeeper.api.deps import OWNER, SessionDep, WriteSessionDep, require_owner
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Agent, Task
from ringkeeper.schemas import Input
from ringkeeper.scrub import scrub
from ringkeeper.services import admin_audit, calls, decisions, memory, try_it
from ringkeeper.vault import get_vault

router = APIRouter(dependencies=[AdminDep, Depends(require_owner)])


class EditIn(Input):
    # The text fields to change, by the path the card shows ("arguments.body"), and their words.
    fields: Annotated[dict[str, Annotated[str, Field(max_length=calls.EDIT_MOST)]],
                      Field(min_length=1, max_length=20)]  # fmt: skip


@router.post("/decisions/{decision_id}/edit")
async def edit_decision(decision_id: str, data: EditIn) -> dict[str, Any]:
    """The edited version waits for approval in its place; the one it replaces closes. One a
    check refuses changes nothing, and says why."""
    try:
        edited = await calls.edit_held(decision_id, data.fields, get_vault())
    except (calls.RefusalError, ToolError) as error:
        why = error.shown if isinstance(error, PlanLimitError) else str(error)
        raise HTTPException(422, detail=scrub(f"Your edit wasn't saved: {why}")) from None
    with session_scope() as session:
        decision = decisions.get_decision(session, edited)
        who = _learn(session, edited)
        decision.payload = {**(decision.payload or {}), "agent": who["agent"]}  # for the card
        admin_audit.record(
            session, "decision.edit",
            f"edited {', '.join(sorted(data.fields))} of a held call before approving",
            by=OWNER, project=decision.project,
        )  # fmt: skip
        return {"decision_id": edited, "replaces": decision_id, **who}


def _learn(session: Any, ident: str) -> dict[str, Any]:
    """Who to keep a rule for: the agent that made it, if one did, and its project."""
    decision = decisions.get_decision(session, ident)
    task = session.get(Task, decision.task_id) if decision.task_id else None
    agent = session.get(Agent, task.agent_id) if task is not None and task.agent_id else None
    return {"project": decision.project, "agent": agent.name if agent else None}


class RuleIn(Input):
    note: Annotated[str, Field(min_length=1, max_length=memory.MOST_CHARS)]
    scope: Literal["agent", "project", "mine"]


@router.post("/decisions/{decision_id}/remember", status_code=201)
def remember_rule(decision_id: str, data: RuleIn, session: SessionDep) -> dict[str, Any]:
    """Remember this for next time: for the agent that made it, its project, or My memory."""
    who = _learn(session, decision_id)
    decision = decisions.get_decision(session, decision_id)
    if not (decision.payload or {}).get("edited_from"):
        raise RuleViolationError("Keep a rule from an approval you edited.")
    if who["project"] is None:
        raise RuleViolationError("This approval has no project.")
    task = str(decision.task_id) if decision.task_id else None
    kept = memory.keep_rule(who["project"], data.note, data.scope, agent=who["agent"], task=task)
    with session_scope() as writing:
        admin_audit.record(
            writing, "memory.keep", f"kept a rule for next time ({data.scope})", by=OWNER,
            project=who["project"],
        )  # fmt: skip
    return kept


@router.get("/decisions/{decision_id}/try-it")
def try_it_cases(decision_id: str, session: SessionDep) -> dict[str, Any]:
    """What Try it would run, and roughly what it would cost. Reads only."""
    return try_it.cases(session, decision_id)


class TryIn(Input):
    cases: Annotated[list[str], Field(min_length=1, max_length=try_it.MOST)]


@router.post("/decisions/{decision_id}/try-it")
def try_it_start(decision_id: str, data: TryIn, session: WriteSessionDep) -> dict[str, Any]:
    """Dry runs of the routine on the chosen past cases, with the rule now in its memory."""
    started = try_it.start(session, get_settings(), decision_id, data.cases)
    decision = decisions.get_decision(session, decision_id)
    admin_audit.record(
        session, "routine.run", f"tried a rule on {len(started)} past case(s), as dry runs",
        by=OWNER, project=decision.project,
    )  # fmt: skip
    return {"started": started}
