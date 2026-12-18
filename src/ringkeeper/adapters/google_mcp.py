"""Google accounts on Google's own Workspace MCP servers (Gmail, Drive, Docs, Sheets, Slides,
Calendar, Tasks), the way Google's AI tools terms want agents to reach Workspace from Feb 1,
2027 (docs/google.md).

An account signed in through its Google app's AI-agent client (services.google_oauth, `via:
agent`) has `route: mcp`. The agent sees two tools: google_tools, which lists Google's tools
for a product as Google describes them, and call_google_tool, which calls one. Nothing is
renamed or rewritten: every answer says it came from Google's server, and which one. The
account's own token goes in each call; Google checks its scopes.

What a call needs is decided here, from Google's tool names: reading runs; a draft runs unless
the account holds drafts; every other change waits for approval (sending to more than 10
people needs the name typed, as for any email connection). A tool this file doesn't know is a
change. Each call is counted against the Google app's daily quota (services.google_quota); a
call past it isn't sent, and the agent gets plain data with the time it resets.

REST, the app's own Google tools (adapters.google), is for accounts signed in before this and
for what no AI drives; agents may use it until the end of Jan 31, 2027 (Pacific), and only on
accounts signed in before Google's rules (`rest_for_agents`).
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from zoneinfo import ZoneInfo

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import Field

from ringkeeper.adapters.base import (
    JSON,
    Hold,
    Target,
    ToolError,
    ToolKind,
    always_held,
    read,
)
from ringkeeper.adapters.mail import bulk_reason

ROUTE_MCP, ROUTE_REST = "mcp", "rest"
PACIFIC = ZoneInfo("America/Los_Angeles")
# Agents on REST: until the end of Jan 31, 2027, Pacific time (Google's quota day).
REST_CUTOFF = datetime(2027, 2, 1, tzinfo=PACIFIC)

Product = Literal["gmail", "drive", "docs", "sheets", "slides", "calendar", "tasks"]
PRODUCTS: dict[str, str] = {
    "gmail": "Gmail", "drive": "Drive", "docs": "Docs", "sheets": "Sheets", "slides": "Slides",
    "calendar": "Calendar", "tasks": "Tasks",
}  # fmt: skip
# Google's remote MCP servers (developers.google.com/workspace/guides/configure-mcp-servers).
SERVERS = {p: f"https://{p}mcp.googleapis.com/mcp/v1" for p in PRODUCTS}
# Which accesses (services.google_oauth.ACCESS) reach each product: any one of them.
REACH: dict[str, tuple[str, ...]] = {
    "gmail": ("mail_read", "mail_send", "mail_drafts", "mail_trash"),
    "drive": ("drive_files", "drive_read_all"),
    "docs": ("docs_read", "docs_write"),
    "sheets": ("sheets_read", "sheets_write"),
    "slides": ("slides_read", "slides_write"),
    "calendar": ("calendar_read", "calendar_write"),
    "tasks": ("tasks_read", "tasks_write"),
}
# Google's tools that only read (developers.google.com/workspace/guides/mcp-server-tools).
READS: dict[str, frozenset[str]] = {
    "gmail": frozenset({"get_draft", "get_message", "get_thread", "list_drafts", "list_filters",
                        "list_labels", "search_threads"}),
    "drive": frozenset({"download_file_content", "get_file_metadata", "get_file_permissions",
                        "get_shared_drive_metadata", "list_file_revisions", "list_recent_files",
                        "list_shared_drives", "read_file_content", "search_files"}),
    "docs": frozenset({"read_doc"}),
    "sheets": frozenset({"get_spreadsheet", "get_values"}),
    "slides": frozenset({"read_presentation", "read_slide_page", "read_slide_page_thumbnail"}),
    "calendar": frozenset({"get_event", "list_calendars", "list_events", "search_events",
                           "suggest_time"}),
    "tasks": frozenset({"get_task", "get_task_list", "list_tasks", "list_task_lists"}),
}  # fmt: skip
DRAFTS = frozenset({("gmail", "create_draft"), ("gmail", "update_draft")})
SENDS = frozenset({("gmail", "send_message"), ("gmail", "reply"), ("gmail", "forward")})
# How many requests one call counts as toward Google's daily quota (quota-pricing).
WEIGHTS = {("gmail", "search_threads"): 10, ("gmail", "list_drafts"): 10}

ProductArg = Annotated[Product, Field(description="Which Google product: gmail, drive, docs, "
                                      "sheets, slides, calendar or tasks.")]  # fmt: skip
ToolArg = Annotated[str, Field(description="Google's name for the tool, as google_tools lists it.")]
Arguments = Annotated[dict[str, Any] | None, Field(
    description="The tool's arguments, as google_tools shows for that tool.")]  # fmt: skip


def route(config: Mapping[str, Any]) -> str:
    return str(config.get("route") or ROUTE_REST)


def weight(product: str, tool: str) -> int:
    return WEIGHTS.get((product, tool), 1)


def reads(product: str, tool: str) -> bool:
    return tool in READS.get(product, frozenset())


def rest_refusal(config: Mapping[str, Any], now: datetime | None = None) -> str | None:
    """Why an agent may not use the app's own (REST) Google tools on this account, or None."""
    if route(config) == ROUTE_MCP:
        return (
            "this Google account is on Google's own servers: use google_tools and call_google_tool"
        )
    moment = now or datetime.now(UTC)
    if config.get("rest_for_agents") is False or moment >= REST_CUTOFF:
        return (
            "Google's rules send AI agents to Google's own servers. The user can switch this "
            "account under Connections (Switch to Google's servers): it keeps its name and client"
        )
    return None


def _reaches(target: Target, product: str) -> None:
    if route(target.config) != ROUTE_MCP:
        raise ToolError(
            f"'{target.name}' isn't on Google's own servers yet. The user can switch it under "
            "Connections (Switch to Google's servers); until then use the other Google tools."
        )
    if product not in PRODUCTS:
        raise ToolError(f"'{product}' isn't one of: {', '.join(PRODUCTS)}")
    given = {str(a) for a in cast(list[Any], target.config.get("access") or [])}
    if not given & set(REACH[product]):
        raise ToolError(
            f"'{target.name}' wasn't given access to {PRODUCTS[product]}. The user can add it "
            "under Connections (Change access)."
        )


def access_token(target: Target) -> str:
    data = cast(dict[str, Any], json.loads(target.secret.reveal()))
    token = data.get("access_token")
    if not token:
        raise ToolError("this Google connection's secret isn't in the expected form")
    return str(token)


def _default_client(product: str, token: str) -> Client[Any]:
    transport = StreamableHttpTransport(
        SERVERS[product], headers={"Authorization": f"Bearer {token}"}
    )
    return Client(transport, timeout=120)


# Tests swap in a stand-in Google server.
client_for: Callable[[str, str], Client[Any]] = _default_client


def source(product: str) -> str:
    host = SERVERS[product].split("/")[2]
    return f"Google's {PRODUCTS[product]} MCP server ({host})"


async def google_tools(
    target: Target,
    product: ProductArg,
    name: Annotated[str | None, Field(description="One tool, by name: its arguments.")] = None,
) -> JSON:
    """List Google's own tools for a product on this account, as Google describes them
    (or one tool's arguments). Reading runs; a change waits for the user's approval."""
    _reaches(target, product)
    async with client_for(product, access_token(target)) as client:
        listed = await client.list_tools()
    if name is not None:
        found = next((t for t in listed if t.name == name), None)
        if found is None:
            raise ToolError(f"Google's {PRODUCTS[product]} server has no tool '{name}'")
        return {"from": source(product), "tool": found.name, "description": found.description,
                "arguments": found.input_schema}  # fmt: skip
    return {
        "from": source(product),
        "tools": [
            {"name": t.name, "description": (t.description or "").strip().split("\n")[0],
             "runs": "without asking" if reads(product, t.name) else "after the user approves"}
            for t in listed
        ],
    }  # fmt: skip


def _text(result: Any) -> str:
    blocks = cast(list[Any], result.content or [])
    return "\n".join(str(getattr(block, "text", "")) for block in blocks).strip()


def throttled(product: str, resets_at: datetime, says: str = "") -> JSON:
    """Google's daily quota for this product is used up: what the model gets instead."""
    return {
        "from": source(product), "throttled": True,
        "says": says or f"Today's Google {PRODUCTS[product]} quota for this Google app is used "
        "up. Nothing was sent.",
        "resets_at": resets_at.isoformat(),
    }  # fmt: skip


QUOTA_WORDS = ("quota", "rate limit", "ratelimit", "429", "resource_exhausted", "too many requests")


async def call_google_tool(
    target: Target, product: ProductArg, name: ToolArg, arguments: Arguments = None
) -> JSON:
    """Call one of Google's tools for a product on this account (see google_tools). The
    answer is Google's own, and says which of Google's servers gave it."""
    from ringkeeper.services import google_quota  # noqa: PLC0415 (it reaches the database)

    _reaches(target, product)
    app = str(target.config.get("app") or "")
    took = await google_quota.take(app, product, weight(product, name))
    if took.refused:
        return throttled(product, took.resets_at)
    try:
        async with client_for(product, access_token(target)) as client:
            result = await client.call_tool(name, arguments or {}, raise_on_error=False)
    except Exception as error:
        if any(w in str(error).lower() for w in QUOTA_WORDS):
            await google_quota.used_up(app, product)
            return throttled(product, took.resets_at, f"Google said: {error}")
        raise ToolError(f"Google's {PRODUCTS[product]} server didn't answer: {error}") from None
    text = _text(result)
    if result.is_error:
        if any(w in text.lower() for w in QUOTA_WORDS):
            await google_quota.used_up(app, product)
            return throttled(product, took.resets_at, f"Google said: {text[:500]}")
        raise ToolError(f"Google's {PRODUCTS[product]} server said: {text or 'it failed'}")
    answer: JSON = {"from": source(product), "tool": name, "text": text}
    if result.structured_content is not None:
        answer["structured"] = result.structured_content
    if took.note:
        answer["quota"] = took.note
    return answer


def _classify(target: Target, args: JSON) -> ToolKind:
    product, tool = str(args.get("product") or ""), str(args.get("name") or "")
    _reaches(target, product)
    return ToolKind.READ if reads(product, tool) else ToolKind.WRITE


def _holds(args: JSON) -> Hold:
    key = (str(args.get("product") or ""), str(args.get("name") or ""))
    return Hold.DRAFT if key in DRAFTS else Hold.ALWAYS


def _typed(args: JSON) -> str | None:
    key = (str(args.get("product") or ""), str(args.get("name") or ""))
    if key not in SENDS:
        return None
    return bulk_reason(cast(JSON, args.get("arguments") or {}))


TOOLS = (
    read(google_tools),
    replace(always_held(call_google_tool), classify=_classify, holds=_holds, typed=_typed),
)
