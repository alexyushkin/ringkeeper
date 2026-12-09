"""New client like this: a client started with the same tools as another.

Every connection holds its own client's key or sign-in, so none is copied. The new client gets
the other's switches (Look only, use without switching), a list of the tools to add, each opening
its own form, and, as each is added with the new client's own key, that tool's settings: which
of its actions wait for approval, which are off, whether a mailbox only drafts. Nothing a copied
setting could hold is a client's data or a secret: only rules keyed by tool or action names.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ringkeeper.adapters.base import HOLD_DRAFTS
from ringkeeper.adapters.mailbox import DRAFTS_ONLY
from ringkeeper.errors import AlreadyExistsError, RuleViolationError
from ringkeeper.models import Client, Instance, InstanceType
from ringkeeper.services import clients

# A connection's settings that are rules, not data: what waits, what's off, what only drafts.
SETTINGS = ("tool_rules", "write_rules", "read_only_tools", DRAFTS_ONLY, HOLD_DRAFTS)


def start_key(instance: Instance) -> str:
    """The catalog entry that adds a connection like this one (Browse connectors' ?service=):
    a service's own server, a business system, or a built-in kind."""
    config = instance.config or {}
    if remote := config.get("remote"):
        return str(remote)
    if instance.type is InstanceType.VENDOR and (vendor := config.get("vendor")):
        return str(vendor)
    return instance.type.value


def _own(session: Session, owner: str) -> list[Instance]:
    """A client's own connections, not the tools shared with every client."""
    return list(
        session.scalars(
            select(Instance).where(Instance.owner == owner, Instance.shared.is_(False))
            .order_by(Instance.name)
        )
    )  # fmt: skip


def create(session: Session, like: str, name: str) -> Client:
    """A new client with the other's switches, and its tools listed to add."""
    source = clients.get(session, like)
    if clients.find(session, name) is not None:
        raise AlreadyExistsError(f"There's already a client named {name}. Pick another name.")
    slug = clients.ensure(session, name)
    if slug == clients.SHARED_OWNER:
        raise RuleViolationError("That name is kept for your own tools. Pick another name.")
    new = clients.get(session, slug)
    new.look_only = source.look_only
    new.use_without_switching = source.use_without_switching
    new.like_client = source.slug
    session.flush()
    return new


@dataclass(frozen=True)
class ToAdd:
    start: str  # what Browse connectors opens (?service=)
    title: str  # the other client's connection, as it's shown
    kind: str
    added: bool  # the new client has one like it now


def to_add(session: Session, slug: str) -> tuple[str, list[ToAdd]] | None:
    """The client it was made like, and each of that client's tools: whether it's added yet."""
    client = clients.get(session, slug)
    source = session.get(Client, client.like_client) if client.like_client else None
    if source is None:
        return None
    have = {start_key(i) for i in _own(session, client.slug)}
    seen: set[str] = set()
    found: list[ToAdd] = []
    for instance in _own(session, source.slug):
        start = start_key(instance)
        if start in seen:
            continue
        seen.add(start)
        title = instance.title or instance.name
        found.append(ToAdd(start, title, instance.type.value, start in have))
    return source.name, found


def done(session: Session, slug: str) -> None:
    """The list of tools to add is put away; tools added later get no settings copied."""
    clients.get(session, slug).like_client = None
    session.flush()


def copy_settings(session: Session, instance: Instance) -> list[str]:
    """A just-added connection for a client made like another: that client's settings for the
    same tool, where it has one. Its own settings, already chosen, are kept."""
    if instance.shared:
        return []
    client = session.get(Client, clients.key(instance.owner))
    if client is None or not client.like_client:
        return []
    start = start_key(instance)
    model = next((i for i in _own(session, client.like_client) if start_key(i) == start), None)
    if model is None:
        return []
    config = dict(instance.config or {})
    copied = [k for k in SETTINGS if k in model.config and k not in config]
    if not copied:
        return []
    instance.config = {**config, **{k: model.config[k] for k in copied}}
    session.flush()
    return copied
