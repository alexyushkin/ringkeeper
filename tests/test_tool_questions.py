"""A tool that asks you something partway through a call: the question waits in Approvals as a
short form, the answer goes back to the tool, and Decline or no answer is said to it plainly."""

import asyncio
import json
from dataclasses import dataclass
from typing import Any, cast

import mcp_types
import pytest
from fastmcp import Client, Context, FastMCP
from sqlalchemy import select

from ringkeeper.adapters import mcp
from ringkeeper.adapters.base import Target
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Decision, DecisionKind, DecisionStatus, Env
from ringkeeper.services import inbox, tool_questions
from ringkeeper.services.tool_questions import answer_of, fields_of, question_payload
from ringkeeper.vault import Secret

pytestmark = pytest.mark.anyio

SCHEMA = {
    "type": "object",
    "properties": {
        "account": {
            "type": "string",
            "title": "Account",
            "enum": ["a1", "a2"],
            "enumNames": ["Main store", "Outlet"],
        },
        "copies": {"type": "integer", "description": "How many"},
        "sure": {"type": "boolean", "title": "Really?"},
        "note": {"type": "string"},
    },
    "required": ["account", "sure"],
}


def test_the_form_is_what_the_tool_asks_for() -> None:
    fields = {f.key: f for f in fields_of(SCHEMA)}
    assert fields["account"].options == (("a1", "Main store"), ("a2", "Outlet"))
    assert fields["account"].required
    assert not fields["note"].required
    assert (fields["copies"].type, fields["copies"].label, fields["copies"].hint) == (
        "integer", "Copies", "How many")  # fmt: skip
    assert fields["sure"].label == "Really?"
    choices = {"type": "object", "properties": {"size": {"oneOf": [
        {"const": "s", "title": "Small"}, {"const": "l", "title": "Large"}]}}}  # fmt: skip
    assert fields_of(choices)[0].options == (("s", "Small"), ("l", "Large"))


def test_an_answer_is_checked_against_the_form() -> None:
    payload = question_payload("Acme's Shopify", "Which store?", SCHEMA, None)
    # The web form's own answer.
    given = json.dumps({"account": "a2", "copies": "3", "sure": True, "note": ""})
    assert answer_of(payload, given) == {"account": "a2", "copies": 3, "sure": True}
    # From Telegram: label lines, a choice by its name, yes for a yes/no.
    assert answer_of(payload, "Account: Outlet\nReally?: yes") == {"account": "a2", "sure": True}
    assert answer_of(payload, "decline") is None
    with pytest.raises(RuleViolationError, match="Really\\? is needed"):
        answer_of(payload, json.dumps({"account": "a1"}))
    with pytest.raises(RuleViolationError, match="pick one of Main store, Outlet"):
        answer_of(payload, json.dumps({"account": "a9", "sure": "yes"}))
    with pytest.raises(RuleViolationError, match="whole number"):
        answer_of(payload, json.dumps({"account": "a1", "sure": "no", "copies": "2.5"}))
    with pytest.raises(RuleViolationError, match="on its own line"):
        answer_of(payload, "the outlet one please")
    # One thing asked: the whole answer is it.
    one = question_payload("Acme's Shopify", "Code?", {"type": "object", "properties": {
        "code": {"type": "string"}}}, None)  # fmt: skip
    assert answer_of(one, "123 456") == {"code": "123 456"}


def test_a_page_to_open_is_shown_and_done_answers_it() -> None:
    payload = question_payload("Acme's Stripe", "Sign in first.", None, "https://x.example/go")
    assert "https://x.example/go" in payload["question"]
    assert answer_of(payload, "Done") == {}
    assert answer_of(payload, "decline") is None


@dataclass(frozen=True)
class Asked:
    id: str
    payload: dict[str, Any]
    project: str | None


def _pending() -> Asked:
    with session_scope(commit=False) as session:
        found = session.scalars(
            select(Decision).where(
                Decision.kind == DecisionKind.QUESTION, Decision.status == DecisionStatus.PENDING
            )
        ).all()
        assert len(found) == 1
        return Asked(str(found[0].id), dict(found[0].payload or {}), found[0].project)


def _answer(ident: str, text: str) -> None:
    with session_scope() as session:
        inbox.answer(session, get_settings(), ident, inbox.Answer(text=text), by="owner",
                     via=inbox.Via.API)  # fmt: skip


async def _wait_for_question() -> Asked:
    for _ in range(200):
        with session_scope(commit=False) as session:
            waiting = session.scalars(
                select(Decision).where(Decision.status == DecisionStatus.PENDING)
            ).first()
        if waiting is not None:
            return _pending()
        await asyncio.sleep(0.05)
    raise AssertionError("no question was asked")


@pytest.mark.usefixtures("engine")
async def test_the_call_waits_for_your_answer() -> None:
    asking = asyncio.create_task(
        tool_questions.ask("Acme's Shopify", None, "Which store?", SCHEMA, None, poll=0.05)
    )
    decision = await _wait_for_question()
    assert decision.payload["question"] == "Acme's Shopify asks: Which store?"
    # An answer that doesn't fit is refused, and the question stays open.
    with pytest.raises(RuleViolationError):
        _answer(str(decision.id), json.dumps({"account": "a1"}))
    _answer(str(decision.id), json.dumps({"account": "a1", "sure": "yes"}))
    outcome = await asking
    assert (outcome.action, outcome.content) == ("accept", {"account": "a1", "sure": True})


@pytest.mark.usefixtures("engine")
async def test_decline_and_no_answer_are_said_to_the_tool() -> None:
    asking = asyncio.create_task(
        tool_questions.ask("Acme's Shopify", None, "Sure?", SCHEMA, None, poll=0.05)
    )
    decision = await _wait_for_question()
    _answer(str(decision.id), "decline")
    assert (await asking).action == "decline"

    late = await tool_questions.ask("Acme's Shopify", None, "Sure?", SCHEMA, None, wait=0.2,
                                    poll=0.05)  # fmt: skip
    assert late.action == "cancel"
    with session_scope(commit=False) as session:
        statuses = {d.status for d in session.scalars(select(Decision))}
    assert DecisionStatus.EXPIRED in statuses  # the unanswered one is closed, not left waiting


@pytest.mark.usefixtures("engine")
async def test_a_real_tool_asks_mid_call_and_gets_the_answer() -> None:
    server: FastMCP[Any] = FastMCP("shop")

    sure = {"type": "object", "properties": {"sure": {"type": "boolean", "title": "Sure?"}},
            "required": ["sure"]}  # fmt: skip

    @server.tool
    async def delete_products(ctx: Context) -> str | mcp_types.InputRequiredResult:
        """Delete every product in the store (it asks first, as today's servers do)."""
        answers = ctx.input_responses
        if not answers:
            ask = mcp_types.ElicitRequest(params=mcp_types.ElicitRequestFormParams(
                message="Delete all 40 products?", requested_schema=sure))  # fmt: skip
            return mcp_types.InputRequiredResult(input_requests={"confirm": ask})
        got = cast(Any, answers["confirm"])
        return f"{got.action}: {got.content}"

    target = Target("acme-shop", Env.PROD, None, Secret("file://x/shop", "{}"),
                    {"title": "Acme's Shop"}, project="acme-site")  # fmt: skip
    async with Client(server, elicitation_handler=mcp._asker(target)) as client:  # pyright: ignore[reportPrivateUsage]
        calling = asyncio.create_task(client.call_tool("delete_products", {}))
        decision = await _wait_for_question()
        assert decision.project == "acme-site"
        assert decision.payload["question"] == "Acme's Shop asks: Delete all 40 products?"
        _answer(str(decision.id), "no")
        result = await calling
    assert result.data == "accept: {'sure': False}"
