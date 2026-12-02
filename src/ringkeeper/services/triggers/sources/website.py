"""A website that stops answering (site.down): no connection, no key; fetched directly, and
all that's kept is whether it answered. Down is one event however long it lasts: its id is
when it went down."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx2 as httpx

from ringkeeper.adapters.base import JSON
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import Event, Polled, Read

NAME = "website"
KIND: InstanceType | None = None
WORDS = "a website"
SECONDS = 15.0
TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests answer for the website


def scope(config: Mapping[str, Any]) -> str:
    return str(config.get("url") or "")


def check(project: Project, config: Mapping[str, Any]) -> None:
    url = urlsplit(str(config.get("url") or ""))
    if url.scheme not in ("http", "https") or not url.hostname:
        raise RuleViolationError("Give the website's address, starting with https://.")


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    url = str(config["url"])
    problem: str | None = None
    try:
        async with httpx.AsyncClient(
            timeout=SECONDS, follow_redirects=True, max_redirects=5, transport=TRANSPORT
        ) as client:
            response = await client.get(url, headers={"User-Agent": "Ringkeeper website check"})
        if response.status_code >= 400:
            problem = f"it answered {response.status_code}"
    except httpx.TimeoutException:
        problem = f"no answer in {SECONDS:.0f} seconds"
    except httpx.HTTPError:
        problem = "it couldn't be reached"
    if problem is None:
        return Polled([], {"down_since": None})
    since = str(cursor.get("down_since") or datetime.now(UTC).isoformat())
    if "down_since" not in cursor:  # the first look: already down isn't an event
        return Polled([], {"down_since": since})
    down: JSON = {"id": f"down:{since}", "url": url, "problem": problem, "since": since}
    return Polled([down], {"down_since": since})


def normalize(raw: JSON) -> Event:
    url, since = str(raw["url"]), str(raw["since"])
    fields = {"what": f"{url} is down: {raw['problem']}.", "link": url, "since": since}
    return Event("site.down", str(raw["id"]), datetime.fromisoformat(since), fields)
