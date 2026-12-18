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
change. Google's own approval forms (before it sends, shares or deletes) are put to the owner
too. Each call is counted per Google app (services.google_quota) and never stopped there: the
app may be on Google's paid tier. When Google refuses a call for its limits, the agent gets
plain data saying which limit and when it resets, not an error.

REST, the app's own Google tools (adapters.google), is for what no AI drives; agents may use
it until the end of Jan 31, 2027 (Pacific), and only on a computer set up before this version
(`rest_on_this_computer`, decided once by migration 0049), as in Ringkeeper Connect.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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

Product = Literal["gmail", "drive", "docs", "sheets", "slides", "calendar", "chat", "tasks"]
PRODUCTS: dict[str, str] = {
    "gmail": "Gmail", "drive": "Drive", "docs": "Docs", "sheets": "Sheets", "slides": "Slides",
    "calendar": "Calendar", "chat": "Chat", "tasks": "Tasks",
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
    "chat": ("chat_read", "chat_write"),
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
# A tool not listed above reads only if its name says so (Chat's and Tasks' lists change).
READ_PREFIXES = ("get_", "list_", "search_", "read_")
# The products whose listed reads are all there is: anything else there is a change.
LISTED = frozenset({"gmail", "drive", "docs", "sheets", "slides", "calendar"})
DRAFTS = frozenset({("gmail", "create_draft"), ("gmail", "update_draft")})
SENDS = frozenset({("gmail", "send_message"), ("gmail", "reply"), ("gmail", "forward")})
# How many requests one call counts as toward Google's daily quota (quota-pricing).
WEIGHTS = {("gmail", "search_threads"): 10, ("gmail", "list_drafts"): 10}

ProductArg = Annotated[Product, Field(description="Which Google product: gmail, drive, docs, "
                                      "sheets, slides, calendar, chat or tasks.")]  # fmt: skip
ToolArg = Annotated[str, Field(description="Google's name for the tool, as google_tools lists it.")]
Arguments = Annotated[dict[str, Any] | None, Field(
    description="The tool's arguments, as google_tools shows for that tool.")]  # fmt: skip


def route(config: Mapping[str, Any]) -> str:
    return str(config.get("route") or ROUTE_REST)


def weight(product: str, tool: str) -> int:
    return WEIGHTS.get((product, tool), 1)


def reads(product: str, tool: str) -> bool:
    if tool in READS.get(product, frozenset()):
        return True
    return product not in LISTED and tool.startswith(READ_PREFIXES)


REST_SETTING = "google_workspace_rest"  # set once by migration 0049: was this install set up before
_rest_here: bool | None = None


def rest_on_this_computer() -> bool:
    """Whether this install was set up before Google's own servers came here: only then may
    agents use the app's own Workspace tools, until the end of Jan 31, 2027. A new install
    starts on Google's servers. (Not written down, as after a test's reset: set up before.)"""
    global _rest_here  # noqa: PLW0603 (read once: it's set once, when the app first updates)
    if _rest_here is None:
        from ringkeeper.db import session_scope  # noqa: PLC0415 (no database at import)
        from ringkeeper.models import Setting  # noqa: PLC0415

        with session_scope(commit=False) as session:
            found = session.get(Setting, REST_SETTING)
            _rest_here = found is None or bool((found.value or {}).get("on"))
    return _rest_here


def forget_rest_setting() -> None:
    """Read it again next time (tests, and a restored backup)."""
    global _rest_here  # noqa: PLW0603
    _rest_here = None


def rest_refusal(config: Mapping[str, Any], now: datetime | None = None) -> str | None:
    """Why an agent may not use the app's own (REST) Google tools on this account, or None."""
    if route(config) == ROUTE_MCP:
        return (
            "this Google account is on Google's own servers: use google_tools and call_google_tool"
        )
    moment = now or datetime.now(UTC)
    if moment >= REST_CUTOFF or not rest_on_this_computer():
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


def _default_client(product: str, token: str, target: Target | None = None) -> Client[Any]:
    transport = StreamableHttpTransport(
        SERVERS[product], headers={"Authorization": f"Bearer {token}"}
    )
    # Google's own approval forms (before it sends, replies, forwards, shares or deletes) are
    # put to the owner like any server's question (services.tool_questions).
    asker = _asker(target) if target is not None else None
    return Client(transport, timeout=120, elicitation_handler=asker)


def _asker(target: Target) -> Any:
    from ringkeeper.adapters.mcp import asker  # noqa: PLC0415 (it imports much of the app)

    return asker(target)


# Tests swap in a stand-in Google server: (product, token, target) -> a client.
client_for: Callable[..., Client[Any]] = _default_client


def whose(target: Target) -> str:
    """The account as people read it ("Acme's Google (info@acme.example)")."""
    return str(target.config.get("title") or target.config.get("email") or target.name)


def source(product: str, target: Target | None = None) -> str:
    """What each of Google's tools and answers is labelled with: Google's own, unchanged."""
    host = SERVERS[product].split("/")[2]
    own = f"Google's own tool ({host}), passed through unchanged by Ringkeeper"
    return f"{whose(target)}'s {PRODUCTS[product]}: {own}" if target else own


async def google_tools(
    target: Target,
    product: ProductArg,
    name: Annotated[str | None, Field(description="One tool, by name: its arguments.")] = None,
) -> JSON:
    """List Google's own tools for a product on this account, as Google describes them
    (or one tool's arguments). Reading runs; a change waits for the user's approval."""
    _reaches(target, product)
    async with client_for(product, access_token(target), target) as client:
        listed = await client.list_tools()
    if name is not None:
        found = next((t for t in listed if t.name == name), None)
        if found is None:
            raise ToolError(f"Google's {PRODUCTS[product]} server has no tool '{name}'")
        return {"from": source(product, target), "tool": found.name,
                "description": found.description, "arguments": found.input_schema}  # fmt: skip
    return {
        "from": source(product, target),
        "tools": [
            {"name": t.name, "description": (t.description or "").strip().split("\n")[0],
             "runs": "without asking" if reads(product, t.name) else "after the user approves"}
            for t in listed
        ],
    }  # fmt: skip


def _text(result: Any) -> str:
    blocks = cast(list[Any], result.content or [])
    return "\n".join(str(getattr(block, "text", "")) for block in blocks).strip()


def throttled(product: str, resets_at: datetime, says: str, target: Target | None = None) -> JSON:
    """Google refused the call for its limits: what the model gets instead of an error, so it
    waits rather than retries. Which limit, and when it resets."""
    per_minute = "minute" in says.lower() or "rate limit" in says.lower()
    limit = (
        f"Google's per-minute limit for {PRODUCTS[product]}"
        if per_minute
        else f"Google's daily limit for {PRODUCTS[product]} on this Google app"
    )
    resets = datetime.now(UTC) + timedelta(minutes=1) if per_minute else resets_at
    return {
        "from": source(product, target), "throttled": True, "limit": limit,
        "says": f"{limit} was reached, so Google didn't do this. {says}".strip(),
        "resets_at": resets.isoformat(),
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
    # Counted, never stopped here: the Google app may be on Google's paid tier, where 5,000
    # isn't the limit. Google says when one is reached (below).
    took = await google_quota.take(app, product, weight(product, name))
    try:
        async with client_for(product, access_token(target), target) as client:
            result = await client.call_tool(name, arguments or {}, raise_on_error=False)
    except Exception as error:
        if any(w in str(error).lower() for w in QUOTA_WORDS):
            return throttled(product, took.resets_at, f"Google said: {error}", target)
        raise ToolError(f"Google's {PRODUCTS[product]} server didn't answer: {error}") from None
    text = _text(result)
    if result.is_error:
        if any(w in text.lower() for w in QUOTA_WORDS):
            return throttled(product, took.resets_at, f"Google said: {text[:500]}", target)
        raise ToolError(f"Google's {PRODUCTS[product]} server said: {text or 'it failed'}")
    answer: JSON = {"from": source(product, target), "tool": name, "text": text}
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
