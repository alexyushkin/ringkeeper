"""Never run these (services.never_list): a connection's tools that never run, whatever a link
allows, whatever is approved, whatever a task asks. The same rules as Ringkeeper Connect's."""

import pytest
from sqlalchemy import select

from ringkeeper.adapters import ADAPTERS
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import AuditEvent, AuditOutcome, DecisionStatus, Env, Instance, InstanceType
from ringkeeper.services import never_list
from ringkeeper.services.calls import RefusalError, approve, authorize, run_call
from ringkeeper.vault import Vault
from tests.helpers import bind, make_instance, make_project

ACME = Caller("acme-web", "session-1", "token-1")
INSERT = "INSERT INTO notes (body) VALUES ('from agent')"


def test_names_and_patterns_match_ignoring_capitals() -> None:
    listed = ["delete_*", "*_DROP", "Execute", "re*set"]
    assert never_list.blocked(listed, "DELETE_record") == "DELETE_record"
    assert never_list.blocked(listed, "table_drop") == "table_drop"
    assert never_list.blocked(listed, "execute") == "execute"
    assert never_list.blocked(listed, "reset") == "reset"
    assert never_list.blocked(listed, "query", "list_tables") is None
    assert never_list.blocked(listed, "call_tool", "delete_page") == "delete_page"
    assert never_list.blocked(["re*set"], "rest") is None  # the two ends can't overlap
    assert never_list.blocked([], "delete_x") is None


def test_the_list_is_cleaned_as_connect_cleans_it() -> None:
    cleaned = never_list.clean([" orders__delete_* ", "DELETE_*", "", "drop"], "orders")
    assert cleaned == ["delete_*", "drop"]
    for bad, said in (("a b", "space"), ("a*b*", "more than one"), ("*", "every action")):
        with pytest.raises(RuleViolationError, match=said):
            never_list.clean([bad])
    # From Connect's copy: an entry that can't be used is left out, the rest kept.
    assert never_list.lenient(["delete_*", "*", 3, "a b", "DELETE_*"]) == ["delete_*"]
    assert never_list.loosened(["delete_*", "drop"], ["DROP"])
    assert not never_list.loosened(["drop"], ["drop", "delete_*"])


@pytest.fixture
def linked(database_url: str) -> None:
    with session_scope() as session:
        make_project(session, "acme-web")
        make_instance(session, "acme-db", env=Env.PROD, secret_ref="file://acme/supabase")
    bind("acme-web", "acme-db", allowed_tools=["execute", "query"], preapproved_writes=["execute"])


def set_never(name: str, entries: list[str]) -> None:
    with session_scope() as session:
        instance = session.scalars(select(Instance).where(Instance.name == name)).one()
        instance.never = entries


def check(tool: str) -> None:
    spec = ADAPTERS[InstanceType.SUPABASE].tool(tool)
    with session_scope() as session:
        authorize(session, ToolCall(ACME, InstanceType.SUPABASE, tool, "acme-db", {}), spec)


@pytest.mark.usefixtures("linked")
def test_a_listed_tool_is_refused_even_when_the_link_allows_and_preapproves_it() -> None:
    check("execute")  # allowed and preapproved on the link
    set_never("acme-db", ["EXEC*"])
    with pytest.raises(RefusalError, match="Blocked: execute is on the never list for acme-db"):
        check("execute")
    check("query")


@pytest.mark.anyio
async def test_a_held_call_is_refused_when_approved_once_its_tool_is_listed(
    registry: None, target_dsn: str, vault: Vault
) -> None:
    held = await run_call(
        ToolCall(ACME, InstanceType.SUPABASE, "execute", "acme-supabase-prod", {"sql": INSERT}),
        vault,
    )
    set_never("acme-supabase-prod", ["execute"])
    decision = await approve(str(held["decision_id"]), vault=vault)
    assert decision.status is DecisionStatus.FAILED
    with session_scope() as session:
        last = session.scalars(select(AuditEvent).order_by(AuditEvent.id.desc())).first()
        assert last is not None
        assert last.outcome is AuditOutcome.REFUSED
        # An approval says why it's no longer allowed: the never list.
        assert last.reason is not None
        assert last.reason.endswith("execute is on the connection's never list")
