"""Gmail: a new message in a client's Google account (email.received).

Each look asks Gmail what was added since the last one (its history id), so nothing is
missed between looks and nothing is read twice. Gmail keeps about a week of history: after
a longer gap (the desktop app was off) it says the point expired, and the look searches the
last two days once instead (the event log drops what was already seen), then starts again
from where the mailbox is now.

A routine's own Gmail search (`query`, from before the filters) still narrows what it runs
on: `narrow` runs it once a look, only when something new arrived.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import Event, Polled, Read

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
    found = await read("search_mail", query=query, limit=LIMIT)
    wanted = {event.external_id for event in events}
    return {str(m.get("id")) for m in cast(list[JSON], found.get("messages") or [])} & wanted


async def latest(read: Read, config: Mapping[str, Any]) -> list[JSON]:
    """The newest few messages a routine could run on (its own search, if it has one), for
    Check match. Newest first."""
    query = str(config.get("query") or "").strip() or "in:inbox"
    return _messages(await read("search_mail", query=query, limit=LATEST))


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
