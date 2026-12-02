"""Airtable: a new record in one table (record.created). Each look asks for records created
since the last one (with a little overlap, since Airtable's clock and ours differ), and keeps
the ids it saw so the overlap doesn't count twice."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from ringkeeper.adapters.base import JSON
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import SEEN_KEPT, Event, Polled, Read

NAME = "airtable"
KIND: InstanceType | None = InstanceType.AIRTABLE
WORDS = "an Airtable"
OVERLAP = timedelta(minutes=10)


def scope(config: Mapping[str, Any]) -> str:
    return f"{config.get('base')}/{config.get('table')}"


def check(project: Project, config: Mapping[str, Any]) -> None:
    if not (config.get("base") and config.get("table")):
        raise RuleViolationError("Say which Airtable base and table to watch.")


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    now = datetime.now(UTC)
    if "since" not in cursor:  # the first look: from here on
        return Polled([], {"since": now.isoformat(), "seen": list(cursor.get("seen") or [])})
    since = datetime.fromisoformat(str(cursor["since"])) - OVERLAP
    formula = f"IS_AFTER(CREATED_TIME(), DATETIME_PARSE('{since.isoformat()}'))"
    page = await read(
        "list_records", base_id=config["base"], table=config["table"], filter_formula=formula,
        page_size=50,
    )  # fmt: skip
    seen = list(cursor.get("seen") or [])
    new = [
        {**r, "_table": config["table"]}
        for r in cast(list[JSON], page.get("records") or [])
        if str(r.get("id")) not in seen
    ]
    seen += [str(r["id"]) for r in new]
    return Polled(new, {"since": now.isoformat(), "seen": seen[-SEEN_KEPT:]})


def normalize(raw: JSON) -> Event:
    fields = dict(cast(dict[str, Any], raw.get("fields") or {}))
    created = str(raw.get("createdTime") or "")
    try:
        when = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        when = datetime.now(UTC)
    text = " ".join(str(v) for v in fields.values() if isinstance(v, str | int | float))
    fields.setdefault("what", f"A new record in {raw.get('_table')}.")
    fields.setdefault("text", text[:2000])
    return Event("record.created", str(raw.get("id")), when, fields)
