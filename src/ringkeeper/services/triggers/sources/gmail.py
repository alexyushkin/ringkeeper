"""Gmail: a new message in a client's Google account (email.received).

Each look asks Gmail what was added since the last one (its history id), so nothing is
missed between looks and nothing is read twice. Gmail keeps about a week of history: after
a longer gap (the desktop app was off) it says the point expired, and the look searches the
last two days once instead (the event log drops what was already seen), then starts again
from where the mailbox is now.

A routine's own Gmail search (`query`, from before the filters) still narrows what it runs
on: `narrow` runs it once a look, only when something new arrived.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON, ToolError
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import SEEN_KEPT, Event, Polled, Read

NAME = "gmail"
KIND: InstanceType | None = InstanceType.GOOGLE
WORDS = "a Google account"
RESYNC = "newer_than:2d"  # after the history expired: the last two days, once
SKIPPED_LABELS = {"DRAFT", "SPAM", "TRASH"}
LIMIT = 50
LATEST = 10


def scope(config: Mapping[str, Any]) -> str:
    return ""  # the whole mailbox: filters (and an old search) narrow it per routine


def check(project: Project, config: Mapping[str, Any]) -> None:
    return None


def _messages(found: JSON) -> list[JSON]:
    account = found.get("account")
    return [
        {**m, "account": account}
        for m in cast(list[JSON], found.get("messages") or [])
        if not SKIPPED_LABELS & set(cast(list[str], m.get("labels") or []))
    ]


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    if config.get("_route") == "mcp":
        return await _mcp_poll(read, config, cursor)
    since = str(cursor.get("history_id") or "")
    if not since:  # the first look: from here on
        now = await read("mail_changes")
        return Polled([], {"history_id": str(now.get("history_id") or "")})
    found = await read("mail_changes", since=since, limit=LIMIT)
    if not found.get("expired"):
        return Polled(_messages(found), {"history_id": str(found.get("history_id") or since)})
    searched = await read("search_mail", query=RESYNC, limit=LIMIT)
    fresh = await read("mail_changes")
    raws = list(reversed(_messages(searched)))  # search lists newest first
    stamp = datetime.now(UTC).isoformat()
    return Polled(raws, {"history_id": str(fresh.get("history_id") or ""), "resynced_at": stamp})


async def narrow(read: Read, config: Mapping[str, Any], events: list[Event]) -> set[str]:
    """Which of these new messages a routine's own Gmail search finds."""
    query = " ".join(filter(None, [str(config.get("query") or ""), RESYNC]))
    wanted = {event.external_id for event in events}
    if config.get("_route") == "mcp":
        found = await _search(read, query, LIMIT)
        return {str(m.get("id")) for m in found} & wanted
    found = await read("search_mail", query=query, limit=LIMIT)
    return {str(m.get("id")) for m in cast(list[JSON], found.get("messages") or [])} & wanted


async def latest(read: Read, config: Mapping[str, Any]) -> list[JSON]:
    """The newest few messages a routine could run on (its own search, if it has one), for
    Check match. Newest first."""
    query = str(config.get("query") or "").strip() or "in:inbox"
    if config.get("_route") == "mcp":
        return await _search(read, query, LATEST)
    return _messages(await read("search_mail", query=query, limit=LATEST))


# --- On Google's own servers (adapters.google_mcp) ---
# Google's Gmail server has no "what's new since" (history): a look searches what came in
# lately and keeps the messages it has seen, as for a list (base.only_new). Each search
# counts as 10 of Google's daily requests, so the look runs every 10 minutes unless the
# routine says otherwise (pipeline.every). Google's answer is read as it comes: its names
# for things (threads, messages, headers) are looked for, not assumed.

MCP_LOOKBACK = "newer_than:1d"
QUERY_NAMES = ("query", "q")
LIMIT_NAMES = ("max_results", "maxResults", "page_size", "pageSize", "limit")


async def _arguments(read: Read) -> tuple[str, str | None]:
    """What Google's search_threads calls its search and its limit, from its own schema."""
    found = await read("google_tools", product="gmail", name="search_threads")
    schema = cast(JSON, found.get("arguments") or {})
    names = set(cast(JSON, schema.get("properties") or {}))
    query = next((n for n in QUERY_NAMES if n in names), QUERY_NAMES[0])
    limit = next((n for n in LIMIT_NAMES if n in names), None)
    return query, limit


async def _search(read: Read, query: str, limit: int) -> list[JSON]:
    """Messages Google's search finds, newest first, one per thread's latest message."""
    names = await _arguments(read)
    arguments: JSON = {names[0]: query, **({names[1]: limit} if names[1] else {})}
    found = await read("call_google_tool", product="gmail", name="search_threads",
                       arguments=arguments)  # fmt: skip
    if found.get("throttled"):
        raise ToolError(str(found.get("says") or "Google's Gmail quota is used up for today."))
    return [m for m in _mcp_messages(found) if not SKIPPED_LABELS & set(m.get("labels") or [])]


def _answer(found: JSON) -> Any:
    if found.get("structured") is not None:
        return found["structured"]
    try:
        return json.loads(str(found.get("text") or ""))
    except ValueError:
        return {}


def _header(message: JSON, name: str) -> str:
    for header in cast(list[JSON], cast(JSON, message.get("payload") or {}).get("headers")
                       or message.get("headers") or []):  # fmt: skip
        if str(header.get("name") or "").lower() == name:
            return str(header.get("value") or "")
    return str(message.get(name) or "")


def _mcp_messages(found: JSON) -> list[JSON]:
    """Google's search answer as this source's messages (the fields `normalize` reads)."""
    answer: Any = _answer(found)
    if isinstance(answer, dict):
        answer = cast(JSON, answer).get("threads")
    threads = cast(list[JSON], answer) if isinstance(answer, list) else []
    messages: list[JSON] = []
    for thread in threads:
        inner = cast(list[JSON], thread.get("messages") or [])
        last = inner[-1] if inner else thread
        ident = str(last.get("id") or last.get("messageId") or thread.get("id") or "")
        if not ident:
            continue
        messages.append({
            "id": ident, "thread_id": str(thread.get("id") or thread.get("threadId") or ""),
            "from": _header(last, "from"), "to": _header(last, "to"),
            "subject": _header(last, "subject") or str(thread.get("subject") or ""),
            "date": _header(last, "date"),
            "preview": str(last.get("snippet") or thread.get("snippet") or ""),
            "labels": list(cast(list[str], last.get("labelIds") or last.get("labels") or [])),
            "received_ms": int(last.get("internalDate") or 0),
        })  # fmt: skip
    return messages


async def _mcp_poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    found = await _search(read, MCP_LOOKBACK, LIMIT)
    me = str(config.get("_email") or "")  # the account's own: its own mail isn't news
    raws = [{**m, "account": me} for m in reversed(found)]  # oldest first
    if "mcp_seen" not in cursor:  # the first look on Google's servers: from here on
        return Polled([], {"mcp_seen": [str(m["id"]) for m in raws][-SEEN_KEPT:]})
    seen = [str(s) for s in cast(list[Any], cursor.get("mcp_seen") or [])]
    new = [m for m in raws if str(m["id"]) not in seen]
    seen = (seen + [str(m["id"]) for m in new])[-SEEN_KEPT:]
    return Polled(new, {"mcp_seen": seen})


def narrows(config: Mapping[str, Any]) -> bool:
    return bool(str(config.get("query") or "").strip())


def _when(raw: JSON) -> datetime:
    received = int(raw.get("received_ms") or 0)
    if received:
        return datetime.fromtimestamp(received / 1000, UTC)
    try:
        return parsedate_to_datetime(str(raw.get("date") or "")).astimezone(UTC)
    except (TypeError, ValueError):
        return datetime.now(UTC)


def normalize(raw: JSON) -> Event:
    sender = str(raw.get("from") or "")
    address = parseaddr(sender)[1].lower()
    account = str(raw.get("account") or "").lower()
    subject = str(raw.get("subject") or "")
    preview = str(raw.get("preview") or "")
    ident = str(raw.get("id"))
    fields: dict[str, Any] = {
        "what": f"An email from {sender or 'someone'}: {subject or '(no subject)'}",
        "link": f"https://mail.google.com/mail/u/0/#all/{ident}",
        "from": sender, "to": raw.get("to", ""), "subject": subject, "date": raw.get("date", ""),
        "preview": preview, "snippet": preview,  # `snippet`: what older prompts used
        "sender": address, "text": preview, "message_id": ident,
        "thread_id": raw.get("thread_id", ""),
    }  # fmt: skip
    return Event("email.received", ident, _when(raw), fields, bool(account) and address == account)
