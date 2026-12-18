"""Where a gateway tool result came from: every result carries it in its MCP `_meta`, as
`"ringkeeper/source": {"client", "connection", "product", "workspace"}`, errors, refusals and
Google's throttling included. `workspace` is true for Google Workspace data (Gmail, Drive,
Calendar, Docs, Sheets, Slides, Chat, Tasks, on Google's servers or Ringkeeper's own Google
tools, and Gmail over IMAP): the Board keeps such a result 30 days at most (Google's rules for
AI tools, docs/google.md).

One `Source` per tool call, filled in as the call goes (gateway.app starts it, services.calls
names the connection and project). A long result read on with read_more says where the first
part came from (services.continuations keeps it).
"""

import json
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any

from ringkeeper.models import InstanceType

KEY = "ringkeeper/source"

GOOGLES_OWN_TOOLS = ("google_tools", "call_google_tool")
# Ringkeeper's own Google tools' access keys, by the Workspace product they reach.
_BY_ACCESS = {
    "mail_": "gmail", "drive_": "drive", "calendar_": "calendar", "sheets_": "sheets",
    "docs_": "docs", "slides_": "slides", "chat_": "chat", "tasks_": "tasks",
}  # fmt: skip
GMAIL_HOSTS = ("imap.gmail.com", "imap.googlemail.com")


@dataclass
class Source:
    client: str | None = None
    connection: str | None = None
    product: str | None = None
    workspace: bool = False
    project: str | None = field(default=None, repr=False)  # whose client: looked up at the end

    def shown(self) -> dict[str, Any]:
        said = asdict(self)
        del said["project"]
        return said

    def meta(self) -> dict[str, Any]:
        return {KEY: self.shown()}


_current: ContextVar[Source | None] = ContextVar("ringkeeper_source", default=None)


def _google(tool: str, args: dict[str, Any]) -> tuple[str, bool]:
    if tool in GOOGLES_OWN_TOOLS:
        return str(args.get("product") or "google"), True
    from ringkeeper.adapters import google  # noqa: PLC0415 (no cycle at import)

    for key in google.NEEDS.get(tool, ()):
        for prefix, product in _BY_ACCESS.items():
            if key.startswith(prefix):
                return product, True
    keys = google.NEEDS.get(tool, ())
    return (keys[0].split("_", 1)[0] if keys else "google"), False


def product_of(service: InstanceType | None, tool: str, args: dict[str, Any]) -> tuple[str, bool]:
    """The product a call reaches, and whether that's Google Workspace data."""
    if service is None:
        return "ringkeeper", False
    if service is InstanceType.GOOGLE:
        return _google(tool, args)
    if service is InstanceType.GMAIL:
        return "gmail", True
    return service.value, False


def start(service: InstanceType | None, tool: str, args: dict[str, Any]) -> Source:
    product, workspace = product_of(service, tool, args)
    source = Source(product=product, workspace=workspace)
    _current.set(source)
    return source


def current() -> Source | None:
    return _current.get()


def note_project(project: str | None) -> None:
    if (source := _current.get()) is not None and project:
        source.project = project


def note_connection(
    name: str | None, service: InstanceType | None = None, secret: str = ""
) -> None:
    """The connection the call runs on (and, for a mailbox, whether it's Gmail)."""
    source = _current.get()
    if source is None or not name:
        return
    source.connection = name
    if service is InstanceType.MAILBOX and _is_gmail(secret):
        source.product, source.workspace = "gmail", True


def _is_gmail(secret: str) -> bool:
    try:
        fields = json.loads(secret)
    except ValueError:
        return False
    if not isinstance(fields, dict):
        return False
    said: dict[str, Any] = fields  # pyright: ignore[reportUnknownVariableType]
    host = str(said.get("imap_host") or "").strip().lower()
    return str(said.get("preset") or "") == "gmail" or host in GMAIL_HOSTS


def kept() -> dict[str, Any] | None:
    """The current call's source, to keep with a long result (services.continuations)."""
    source = _current.get()
    return None if source is None else asdict(source)


def take(saved: dict[str, Any] | None) -> None:
    """read_more: the part read on comes from where the first part did."""
    source = _current.get()
    if source is None or not saved:
        return
    for name, value in saved.items():
        if hasattr(source, name):
            setattr(source, name, value)


def finish(source: Source) -> Source:
    """Names the client, from the project the call ran for. Runs in a worker thread."""
    if source.client or not source.project:
        return source
    from ringkeeper.db import session_scope  # noqa: PLC0415 (no cycle at import)
    from ringkeeper.services import clients, projects  # noqa: PLC0415

    with session_scope(commit=False) as session:
        owner = projects.owners(session).get(source.project)
        source.client = clients.display(session, owner) if owner else None
    return source
