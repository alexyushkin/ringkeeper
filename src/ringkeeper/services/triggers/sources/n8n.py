"""n8n: a workflow run that failed (run.failed): one workflow, or any."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import Event, Polled, Read, only_new

NAME = "n8n"
KIND: InstanceType | None = InstanceType.N8N
WORDS = "an n8n"


def scope(config: Mapping[str, Any]) -> str:
    return str(config.get("workflow") or "")


def check(project: Project, config: Mapping[str, Any]) -> None:
    return None


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    args: dict[str, Any] = {"status": "error", "limit": 20}
    if config.get("workflow"):
        args["workflow_id"] = str(config["workflow"])
    page = await read("list_executions", **args)
    runs = [  # the filter is the server's; a run that says otherwise isn't a failure
        r for r in cast(list[JSON], page.get("executions") or [])
        if r.get("status") in (None, "error", "crashed")
    ]  # fmt: skip
    polled = only_new(list(reversed(runs)), cursor)
    if polled.raws:
        listed = await read("list_workflows", limit=100)
        names = {
            str(w.get("id")): str(w.get("name"))
            for w in cast(list[JSON], listed.get("workflows") or [])
        }
        polled.raws = [
            {**r, "_name": names.get(str(r.get("workflowId") or ""))} for r in polled.raws
        ]
    return polled


async def latest(read: Read, config: Mapping[str, Any]) -> list[JSON]:
    """The newest few failed runs, for Check match. Newest first."""
    polled = await poll(read, config, {"seen": []})
    return list(reversed(polled.raws))


def normalize(raw: JSON) -> Event:
    workflow = str(raw.get("workflowId") or "")
    name = str(raw.get("_name") or workflow)
    started = str(raw.get("startedAt") or "")
    try:
        when = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError:
        when = datetime.now(UTC)
    fields = {
        "what": f"The n8n workflow \"{name}\" failed.",
        "workflow": name, "workflow_id": workflow, "execution_id": raw.get("id"),
        "started": raw.get("startedAt"), "stopped": raw.get("stoppedAt"), "text": name,
    }  # fmt: skip
    return Event("run.failed", str(raw.get("id")), when, fields)
