"""Slack: a new message in one channel of a client's workspace (message.posted), read through
the client's own Slack app (adapters.vendors.messaging), which must be invited to the channel.

Each look asks for the channel's messages since the newest one seen (Slack's `oldest`, which
leaves that one out), a page at a time. The first look finds the channel, the app's own
member ID and the workspace's address, and only notes the time. Joins, leaves, edits and
deletions aren't new messages. A message the app itself posted is its own (it can't post, so
this only matters if it ever could). Names and emails are looked up once and kept.
"""

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON, ToolError
from ringkeeper.adapters.vendors.messaging import SAID, channel_of
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Instance, InstanceType, Project
from ringkeeper.services.triggers.base import Event, Polled, Read

NAME = "slack"
KIND: InstanceType | None = InstanceType.VENDOR
WORDS = "a Slack"
VENDOR = "slack"
PAGE = 100
PAGES = 5
NAMES_KEPT = 200
# What counts as someone posting: a plain message, a bot's, a file with text, a reply sent to
# the channel too. Not joins, leaves, topic changes, edits or deletions.
POSTED = {None, "bot_message", "file_share", "thread_broadcast", "me_message"}


def scope(config: Mapping[str, Any]) -> str:
    return str(config.get("channel") or "").lstrip("#").strip().lower()


def owns(instance: Instance) -> bool:
    return instance.type is InstanceType.VENDOR and instance.config.get("vendor") == VENDOR


def check(project: Project, config: Mapping[str, Any]) -> None:
    name = str(config.get("connection") or "")
    found = next((b.instance for b in project.bindings if b.instance.name == name), None)
    if found is None or not owns(found):
        raise RuleViolationError(f"Choose a Slack connection linked to {project.name}.")
    if not scope(config):
        raise RuleViolationError("Say which Slack channel to watch, like #sales.")


def _call(operation: str) -> str:
    return f"{VENDOR}.{operation}"


async def _first_look(read: Read, config: Mapping[str, Any]) -> Polled:
    me = await read("call_operation", operation=_call("auth_test"))
    found: JSON | None = None
    query: dict[str, Any] = {"types": "public_channel,private_channel", "exclude_archived": True,
                             "limit": 200}  # fmt: skip
    for _ in range(PAGES):
        page = await read("call_operation", operation=_call("list_channels"), query=query)
        found = channel_of(page, scope(config))
        following = str(cast(JSON, page.get("response_metadata") or {}).get("next_cursor") or "")
        if found is not None or not following:
            break
        query = {**query, "cursor": following}
    if found is None or not found.get("is_member"):
        raise ToolError(SAID["not_in_channel"].replace("that channel", f"#{scope(config)}"))
    cursor: dict[str, Any] = {
        "channel_id": found["id"], "oldest": f"{time.time():.6f}", "me": me.get("user_id"),
        "bot": me.get("bot_id"), "team_url": me.get("url"), "names": {},
    }  # fmt: skip
    return Polled([], cursor)


async def _names(read: Read, users: set[str], known: dict[str, Any]) -> dict[str, Any]:
    names = dict(known)
    for user in sorted(users - set(names)):
        try:
            found = await read("call_operation", operation=_call("user_info"), query={"user": user})
        except ToolError:
            names[user] = {"name": user}
            continue
        member = cast(JSON, found.get("user") or {})
        profile = cast(JSON, member.get("profile") or {})
        names[user] = {
            "name": profile.get("real_name") or member.get("real_name") or member.get("name")
            or user,
            "email": profile.get("email"),
        }  # fmt: skip
    return dict(list(names.items())[-NAMES_KEPT:])


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    if "channel_id" not in cursor:
        return await _first_look(read, config)
    channel = str(cursor["channel_id"])
    query: dict[str, Any] = {"channel": channel, "oldest": cursor["oldest"], "limit": PAGE}
    messages: list[JSON] = []
    for _ in range(PAGES):
        page = await read("call_operation", operation=_call("channel_history"), query=query)
        messages += cast(list[JSON], page.get("messages") or [])
        following = str(cast(JSON, page.get("response_metadata") or {}).get("next_cursor") or "")
        if not page.get("has_more") or not following:
            break
        query = {**query, "cursor": following}
    posted = [m for m in messages if m.get("subtype") in POSTED and m.get("ts")]
    newest = max((str(m["ts"]) for m in messages if m.get("ts")), key=float, default=None)
    users = {str(m["user"]) for m in posted if m.get("user") and not _own(m, cursor)}
    names = await _names(read, users, cast(dict[str, Any], cursor.get("names") or {}))
    place = {"_channel": scope(config), "_channel_id": channel, "_team_url": cursor.get("team_url")}
    raws = [
        {**m, **place, "_self": _own(m, cursor), "_who": names.get(str(m.get("user") or ""), {})}
        for m in sorted(posted, key=lambda m: float(m["ts"]))
    ]
    return Polled(raws, {**cursor, "oldest": newest or cursor["oldest"], "names": names})


def _own(message: JSON, cursor: Mapping[str, Any]) -> bool:
    """Posted by the app itself (as its member, or as its bot)."""
    user, bot = message.get("user"), message.get("bot_id")
    return bool(user and user == cursor.get("me")) or bool(bot and bot == cursor.get("bot"))


def normalize(raw: JSON) -> Event:
    who = cast(JSON, raw.get("_who") or {})
    name = str(who.get("name") or raw.get("username") or raw.get("user") or "Someone")
    channel = str(raw.get("_channel") or "")
    text = str(raw.get("text") or "")
    ts = str(raw.get("ts"))
    shown = text if len(text) <= 160 else text[:157] + "…"
    team = str(raw.get("_team_url") or "https://slack.com/")
    fields: JSON = {
        "what": f"{name} in #{channel}: {shown}" if shown else f"{name} posted in #{channel}.",
        "channel": channel, "from": name, "sender": who.get("email") or None, "text": text,
        "thread": raw.get("thread_ts"), "message_ts": ts,
        "link": f"{team.rstrip('/')}/archives/{raw.get('_channel_id')}/p{ts.replace('.', '')}",
    }  # fmt: skip
    when = datetime.fromtimestamp(float(ts), UTC)
    return Event("message.posted", f"{raw.get('_channel_id')}:{ts}", when, fields,
                 bool(raw.get("_self")))  # fmt: skip


async def latest(read: Read, config: Mapping[str, Any]) -> list[JSON]:
    """The newest few messages in the channel, for Check match. Newest first."""
    first = await _first_look(read, config)
    polled = await poll(read, config, {**first.cursor, "oldest": "0"})
    return list(reversed(polled.raws[-20:]))
