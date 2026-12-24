"""Event triggers: a routine started by something that happened in a client's own connected
account (a new email, a failed deploy), not only on a schedule.

Each source is one file in `sources/` (see base.Source); `pipeline` takes what they find
to the routines that may run on it; `filters` are the plain conditions a routine adds.
Adding a source is adding a file here and listing it below.
"""

from typing import cast

from ringkeeper.models import InstanceType
from ringkeeper.services.triggers.base import Source
from ringkeeper.services.triggers.sources import (
    airtable,
    calendar,
    github,
    gmail,
    n8n,
    slack,
    stripe,
    vercel,
    website,
)

ALL = (gmail, calendar, stripe, slack, airtable, n8n, vercel, github, website)
SOURCES: dict[str, Source] = {module.NAME: cast(Source, module) for module in ALL}


def kind(source: str) -> InstanceType | None:
    """The connection type a source reads (None: none, or not a watched source)."""
    found = SOURCES.get(source)
    return found.KIND if found is not None else None
