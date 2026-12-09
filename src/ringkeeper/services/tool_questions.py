"""A tool that asks you something partway through a call (MCP elicitation).

Some servers stop in the middle of a call to ask: which account, a confirmation code, "really
delete all 40?". The call waits while the question is in Approvals (and wherever questions are
sent), as a short form, one box per thing it asks. Answer, and the tool gets it and carries on;
Decline, or no answer in time, and the tool is told so. The question names the connection that
asks; what a tool asks is its own words, shown as they are, and answering is always up to you.

A question that asks you to open a page (to sign in somewhere, say) shows the page's address,
and Done tells the tool you have. Nothing is opened by itself.
"""

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from ringkeeper.errors import RuleViolationError

JSON = dict[str, Any]

# How long a call waits for an answer: inside the call's own time limit (adapters.mcp).
WAIT_SECONDS = 240
POLL_SECONDS = 1.0
DECLINE = "decline"
DONE = "done"
MARK = "tool_question"  # in a question decision's payload: who asks, and the form
TYPES = ("string", "number", "integer", "boolean")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    type: str  # one of TYPES
    hint: str = ""
    options: tuple[tuple[str, str], ...] = ()  # (value, label): a choice
    required: bool = False

    def out(self) -> JSON:
        return {
            "key": self.key, "label": self.label, "type": self.type, "hint": self.hint,
            "options": [{"value": v, "label": label} for v, label in self.options],
            "required": self.required,
        }  # fmt: skip


def _options(spec: JSON) -> tuple[tuple[str, str], ...]:
    if isinstance(spec.get("enum"), list):
        values = [str(v) for v in cast(list[Any], spec["enum"])]
        names = cast(list[Any], spec.get("enumNames") or [])
        return tuple((v, str(names[i]) if i < len(names) else v) for i, v in enumerate(values))
    for key in ("oneOf", "anyOf"):
        items = [cast(JSON, i) for i in cast(list[Any], spec.get(key) or []) if isinstance(i, dict)]
        if items and all("const" in i for i in items):
            return tuple((str(i["const"]), str(i.get("title") or i["const"])) for i in items)
    return ()


def fields_of(schema: JSON | None) -> list[Field]:
    """The form a tool asks for: flat, with text, numbers, yes/no and choices (what MCP allows)."""
    props = cast(JSON, (schema or {}).get("properties") or {})
    required = set(cast(list[str], (schema or {}).get("required") or []))
    found: list[Field] = []
    for key, raw in props.items():
        spec = cast(JSON, raw) if isinstance(raw, dict) else {}
        kind = str(spec.get("type") or "string")
        options = _options(spec)
        found.append(
            Field(
                key=key, label=str(spec.get("title") or key.replace("_", " ").capitalize()),
                type=kind if kind in TYPES else "string",
                hint=str(spec.get("description") or "")[:300], options=options,
                required=key in required,
            )
        )  # fmt: skip
    return found


def _value(field: Field, given: Any) -> Any:
    text = given if not isinstance(given, str) else given.strip()
    if field.options and str(text) not in {v for v, _ in field.options}:
        names = {label.casefold(): v for v, label in field.options}
        if str(text).casefold() not in names:
            choices = ", ".join(label for _, label in field.options)
            raise RuleViolationError(f"{field.label}: pick one of {choices}.")
        text = names[str(text).casefold()]
    match field.type:
        case "boolean":
            if isinstance(text, bool):
                return text
            if str(text).casefold() in ("yes", "y", "true", "on", "1"):
                return True
            if str(text).casefold() in ("no", "n", "false", "off", "0"):
                return False
            raise RuleViolationError(f"{field.label}: answer yes or no.")
        case "integer" | "number":
            try:
                number = float(str(text).replace(",", ""))
            except ValueError:
                raise RuleViolationError(f"{field.label}: type a number.") from None
            if field.type == "integer":
                if not number.is_integer():
                    raise RuleViolationError(f"{field.label}: type a whole number.")
                return int(number)
            return number
        case _:
            return str(text)


def _given(fields: list[Field], reply: str) -> JSON:
    """What was typed: the web form's own answer (JSON), one field's value, or "label: value"
    lines (from Telegram or the command line)."""
    try:
        parsed = json.loads(reply)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return cast(JSON, parsed)
    if len(fields) == 1:
        return {fields[0].key: reply}
    by_name = {f.label.casefold(): f.key for f in fields}
    by_name |= {f.key.casefold(): f.key for f in fields}
    given: JSON = {}
    for line in reply.splitlines():
        name, sep, value = line.partition(":")
        if sep and (key := by_name.get(name.strip().casefold())):
            given[key] = value.strip()
    if not given:
        labels = ", ".join(f.label for f in fields)
        raise RuleViolationError(
            f"Answer each on its own line, like '{fields[0].label}: …' ({labels})."
        )
    return given


def answer_of(payload: JSON, reply: str) -> JSON | None:
    """The tool's answer: the form's values, checked; None when it's declined."""
    reply = reply.strip()
    if reply.casefold() == DECLINE:
        return None
    asked = cast(JSON, payload.get(MARK) or {})
    fields = [
        Field(
            key=str(f["key"]), label=str(f["label"]), type=str(f["type"]),
            options=tuple(
                (str(o["value"]), str(o["label"]))
                for o in cast(list[JSON], f.get("options") or [])
            ),
            required=bool(f.get("required")),
        )
        for f in cast(list[JSON], asked.get("fields") or [])
    ]  # fmt: skip
    if not fields:
        return {}  # a page to open: any answer but Decline means it's done
    given = _given(fields, reply)
    content: JSON = {}
    for field in fields:
        value = given.get(field.key)
        if value is None or value == "":
            if field.required:
                raise RuleViolationError(f"{field.label} is needed.")
            continue
        content[field.key] = _value(field, value)
    return content


def question_payload(connection: str, message: str, schema: JSON | None, url: str | None) -> JSON:
    fields = [f.out() for f in fields_of(schema)]
    asks = f"{connection} asks: {message.strip()[:2000]}"
    if url:
        asks += f"\n\nIt asks you to open this page: {url}\n\nAnswer **Done** once you have."
    return {"question": asks, MARK: {"connection": connection, "fields": fields, "url": url}}


@dataclass(frozen=True)
class Outcome:
    action: str  # accept, decline or cancel (MCP's words)
    content: JSON | None = None


def _create(connection: str, project: str | None, payload: JSON, wait: float) -> str:
    from ringkeeper.config import get_settings  # noqa: PLC0415 (no cycle at import)
    from ringkeeper.db import session_scope  # noqa: PLC0415
    from ringkeeper.models import DecisionKind  # noqa: PLC0415
    from ringkeeper.services import inbox  # noqa: PLC0415

    with session_scope() as session:
        decision = inbox.create(
            session, get_settings(), DecisionKind.QUESTION, payload, project=project
        )
        decision.expires_at = datetime.now(UTC) + timedelta(seconds=wait)
        return str(decision.id)


def _state(ident: str, give_up: bool) -> Outcome | None:
    """The answer once there is one; with give_up, the question is closed unanswered."""
    from ringkeeper.db import session_scope  # noqa: PLC0415
    from ringkeeper.models import Decision, DecisionStatus  # noqa: PLC0415

    with session_scope(commit=give_up) as session:  # only giving up writes
        decision = session.get(Decision, uuid.UUID(ident))
        if decision is None:
            return Outcome("cancel")
        if decision.status is DecisionStatus.ANSWERED:
            reply = str((decision.answer or {}).get("text") or "")
            try:
                content = answer_of(decision.payload or {}, reply)
            except RuleViolationError:
                return Outcome("cancel")  # checked when it was answered; never expected here
            return Outcome("decline") if content is None else Outcome("accept", content)
        if decision.status is not DecisionStatus.PENDING:
            return Outcome("cancel")
        if give_up:
            decision.status = DecisionStatus.EXPIRED
            decision.decided_at = datetime.now(UTC)
            decision.decided_by = "ringkeeper"
            decision.reason = "not answered before the tool stopped waiting"
            return Outcome("cancel")
        return None


async def ask(
    connection: str, project: str | None, message: str, schema: JSON | None, url: str | None,
    *, wait: float = WAIT_SECONDS, poll: float = POLL_SECONDS,
) -> Outcome:  # fmt: skip
    """Put the question to you and wait for the answer (or the time to run out)."""
    payload = question_payload(connection, message, schema, url)
    ident = await asyncio.to_thread(_create, connection, project, payload, wait)
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        late = asyncio.get_running_loop().time() >= deadline
        outcome = await asyncio.to_thread(_state, ident, late)
        if outcome is not None:
            return outcome
        await asyncio.sleep(poll)
