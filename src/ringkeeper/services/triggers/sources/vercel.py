"""Vercel: a deploy of one project that failed (deploy.failed)."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import Event, Polled, Read, only_new

NAME = "vercel"
KIND: InstanceType | None = InstanceType.VERCEL
WORDS = "a Vercel"


def scope(config: Mapping[str, Any]) -> str:
    return str(config.get("project") or "")


def check(project: Project, config: Mapping[str, Any]) -> None:
    if not config.get("project"):
        raise RuleViolationError("Say which Vercel project to watch.")


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    page = await read("list_deployments", project=config["project"], limit=10)
    failed = [
        {**d, "_project": config["project"]}
        for d in cast(list[JSON], page.get("deployments") or [])
        if str(d.get("state") or "").upper() == "ERROR"
    ]
    return only_new(list(reversed(failed)), cursor)


def normalize(raw: JSON) -> Event:
    created = raw.get("created")
    when = (
        datetime.fromtimestamp(created / 1000, UTC)
        if isinstance(created, int | float)
        else datetime.now(UTC)
    )
    fields = {
        "what": f"A {raw.get('environment') or 'preview'} deploy of {raw.get('_project')} "
        "on Vercel failed.",
        "link": f"https://{raw['url']}" if raw.get("url") else "",
        "deployment_id": raw.get("id"), "environment": raw.get("environment"),
        "commit": raw.get("commit"), "created": raw.get("created"),
    }  # fmt: skip
    return Event("deploy.failed", str(raw.get("id")), when, fields)
