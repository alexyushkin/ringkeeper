"""What every event source is: one file in services/triggers/sources implementing this.

A source watches one thing in a client's connected account (a Gmail mailbox, an Airtable
table) and says what's new there since its cursor:

- `poll(read, config, cursor)`: one look, through the gateway (`read` runs one READ tool on
  the routine's connection, as its project). An empty cursor is the first look: it returns
  no events, only a cursor at "now" (what's there already isn't an event).
- `normalize(raw)`: one raw item as an Event: its type, the source's own id, when it
  happened, its fields (for the routine's prompt and its filters), and whether the
  connected account did it itself.
- `verify_webhook(headers, body, secret)`, if the source can also push events.

`KIND` is the connection type it reads (None: none, like a website), `WORDS` how the app
names that connection, and `scope(config)` what identifies the thing watched: routines
watching the same thing on the same connection share one cursor and one look.
"""

from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ringkeeper.adapters.base import JSON
from ringkeeper.models import InstanceType, Project

SEEN_KEPT = 500  # ids kept for sources that list what's there rather than what's new


class Read(Protocol):
    """One read tool on the watched connection, through the gateway."""

    def __call__(self, tool: str, **args: Any) -> Awaitable[JSON]: ...


@dataclass(frozen=True)
class Event:
    """One thing that happened, the same shape whatever its source."""

    type: str  # email.received, invoice.paid, record.created, ...
    external_id: str  # the source's own id: the run's event key is "<source>:<id>"
    occurred_at: datetime
    # For the prompt ({{event.<name>}}) and the filters: `what` says it in a sentence, `link`
    # points at it; `sender`, `subject`, `text`, `amount` and `channel` are what filters read.
    fields: dict[str, Any] = field(default_factory=dict[str, Any])
    from_self: bool = False  # the connected account did it (loop protection)


@dataclass
class Polled:
    raws: list[JSON]  # new since the cursor, oldest first
    cursor: dict[str, Any]  # where the next look starts


class Source(Protocol):
    """A module in services/triggers/sources."""

    NAME: str
    KIND: InstanceType | None
    WORDS: str  # "a Google account": the connection the app asks for

    def scope(self, config: Mapping[str, Any]) -> str: ...

    def check(self, project: Project, config: Mapping[str, Any]) -> None: ...

    async def poll(
        self, read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]
    ) -> Polled: ...

    def normalize(self, raw: JSON) -> Event: ...


def only_new(items: list[JSON], cursor: Mapping[str, Any], key: str = "id") -> Polled:
    """For a source that lists what's there (failed runs, open issues): what wasn't there at
    the last look. The first look only notes what's there."""
    ids = [str(item[key]) for item in items]
    if "seen" not in cursor:
        return Polled([], {**cursor, "seen": ids[-SEEN_KEPT:]})
    seen = list(cursor["seen"])
    new = [item for item in items if str(item[key]) not in seen]
    seen += [str(item[key]) for item in new]
    return Polled(new, {**cursor, "seen": seen[-SEEN_KEPT:]})
