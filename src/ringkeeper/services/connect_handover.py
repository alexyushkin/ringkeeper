"""What Ringkeeper Connect sends with its Send to Ringkeeper button: its clients, each with its
connections and their keys, and its tools for every client.

The desktop app keeps a key pair for this. The private key is in the vault; the public one is
in the data folder (handover/ringkeeper.pub), where Connect looks for it. Connect locks what it
sends with that public key (X25519, HKDF-SHA256, AES-256-GCM) and leaves it in the same folder,
so the keys are never on disk in the clear and there's no file to pick or password to type.

Bringing it in makes each client (and a project for one that has none here), each connection
as an MCP connection of that client linked to its projects, and each tool for every client as
a shared tool for all projects. A client's connection starts as Production: its changes wait
for approval. What can't come over is listed with why: a sign-in made in Connect (sign in again
here), a server that needs a program this computer doesn't have.

Connect's own Email (IMAP) tool runs a program only Connect has, so it comes over as a Mailbox
connection instead, set to Drafts only: in Connect it can't send, and it shouldn't start to
here. A client Connect makes AI apps switch to first ("AI apps may use this client without
switching" off) is set the same way here (services.passes.for_call).
"""

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.orm import Session

from ringkeeper.adapters import mailbox
from ringkeeper.config import Settings
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Env, Instance, InstanceType, Project
from ringkeeper.schemas import BindingIn, InstanceIn, ProjectIn
from ringkeeper.services import (
    admin_audit,
    bindings,
    claude_desktop,
    clients,
    instances,
    never_list,
    projects,
    secrets_in,
)
from ringkeeper.vault import VaultError, get_vault

FOLDER = "handover"
PUBLIC = "ringkeeper.pub"
KEY_REF = "file://ringkeeper/connect-handover-key"
KIND = "ringkeeper-connect-handover"
PAYLOAD = "ringkeeper-connect-clients"
CONTEXT = b"ringkeeper-connect-handover 1"  # HKDF info and the cipher's associated data
SOURCE = "ringkeeper-connect"
MOST_BYTES = 20_000_000
JSON = dict[str, Any]
CONNECT_TOOLS = "ringkeeper-tools"  # Connect's own built-in tools, a program only it has
# Connect's own tools Ringkeeper has its own of: sign in to these here instead.
OWN_TILES = {
    "google": "a Google account (Connectors > Google account)",
    "microsoft": "a Microsoft account (Connectors > Microsoft 365)",
    "meta-ads": "Meta Ads (Connectors > Meta Ads)",
    "social": "Facebook, Instagram, Threads or Bluesky (Connectors > Social)",
}
# Connect's own apps, by its vendor name: where they go under Developer apps here.
APP_PROVIDERS = {"microsoft": "microsoft", "meta": "meta", "hubspot": "hubspot", "asana": "asana"}
OFF = {"off", "no", "false", "0"}


class HandoverError(Exception):
    """Said to the user as it is."""


def folder(data_dir: Path) -> Path:
    return data_dir / FOLDER


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _private(settings: Settings) -> X25519PrivateKey:
    """The private key, made the first time."""
    vault = get_vault(settings)
    try:
        return X25519PrivateKey.from_private_bytes(_unb64(vault.resolve(KEY_REF).reveal().strip()))
    except (VaultError, ValueError):
        key = X25519PrivateKey.generate()
        raw = key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        vault.store(KEY_REF, _b64(raw))
        return key


def publish(settings: Settings, data_dir: Path) -> Path:
    """Put the public key where Connect looks for it. Run when the desktop app starts."""
    raw = (
        _private(settings)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    path = folder(data_dir) / PUBLIC
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file() or path.read_text(encoding="utf-8").strip() != _b64(raw):
        path.write_text(_b64(raw) + "\n", encoding="utf-8")
    return path


def waiting(data_dir: Path) -> list[Path]:
    """What Connect has left here, oldest first."""
    found = folder(data_dir).glob("from-connect-*.json")
    return sorted((p for p in found if p.is_file()), key=lambda p: p.name)


def open_sent(settings: Settings, path: Path) -> JSON:
    """What one file holds, unlocked. Raises HandoverError when it can't be opened."""
    try:
        if path.stat().st_size > MOST_BYTES:
            raise HandoverError("It's too big to be what Ringkeeper Connect sends.")
        sealed: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HandoverError("It can't be read. Send it again from Ringkeeper Connect.") from None
    if not isinstance(sealed, dict):
        raise HandoverError("It isn't something Ringkeeper Connect sent. Send it again.")
    sealed = cast(JSON, sealed)
    if sealed.get("kind") != KIND or sealed.get("version") != 1:
        raise HandoverError("It isn't something Ringkeeper Connect sent. Send it again.")
    try:
        theirs = X25519PublicKey.from_public_bytes(_unb64(str(sealed["epk"])))
        shared = _private(settings).exchange(theirs)
        key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=_unb64(str(sealed["salt"])), info=CONTEXT
        ).derive(shared)
        data = _unb64(str(sealed["data"])) + _unb64(str(sealed["tag"]))
        plain = AESGCM(key).decrypt(_unb64(str(sealed["iv"])), data, CONTEXT)
        payload: Any = json.loads(plain.decode("utf-8"))
    except (KeyError, ValueError, InvalidTag):
        raise HandoverError(
            "It was locked for another Ringkeeper, or it changed on the way. Send it again "
            "from Ringkeeper Connect, with this Ringkeeper open."
        ) from None
    if not isinstance(payload, dict) or cast(JSON, payload).get("kind") != PAYLOAD:
        raise HandoverError("It isn't something Ringkeeper Connect sent. Send it again.")
    return cast(JSON, payload)


@dataclass
class Item:
    """One connection, as it'll come over (or why it can't)."""

    key: str  # <client>:<connection id>, or every:<connection id>
    name: str
    spec: JSON
    transport: str  # "command", "url", or "mailbox" (Connect's Email (IMAP))
    problem: str | None
    secrets: int = 0
    # The actions chosen in Connect: only these on each of its links here (allowed_tools).
    actions: list[str] = field(default_factory=list[str])
    # Connect's "Never run these": the connection's never list here (services.never_list).
    never: list[str] = field(default_factory=list[str])


@dataclass
class ClientPlan:
    name: str
    exists: bool
    projects: list[str]  # where its connections are linked: its own, or one made for it
    new_project: str | None
    items: list[Item] = field(default_factory=list[Item])
    # Connect's "AI apps may use this client without switching" was off for it.
    switch_first: bool = False
    # Connect's "What the AI may do" was "Look only" for it.
    look_only: bool = False
    pinned: bool = False  # pinned in Connect


def _values(fields: Any) -> tuple[dict[str, str], int]:
    """A connection's settings and keys by name (env for a command, headers for a URL), and how
    many were keys. A key that was never saved is left out."""
    values: dict[str, str] = {}
    secrets = 0
    for name, given in cast(JSON, fields or {}).items():
        if not isinstance(given, dict):
            continue
        entry = cast(JSON, given)
        if isinstance(entry.get("value"), str):
            values[str(name)] = str(entry["value"])
        elif isinstance(entry.get("secret"), str):
            values[str(name)] = str(entry["secret"])
            secrets += 1
    return values, secrets


def item(key: str, raw: Any) -> Item:
    connection = cast(JSON, raw) if isinstance(raw, dict) else {}
    found = _item(key, connection)
    chosen = connection.get("actions")
    if isinstance(chosen, list):
        found.actions = [str(a) for a in cast(list[Any], chosen) if isinstance(a, str)][:500]
    listed = connection.get("never")
    if isinstance(listed, list):
        found.never = never_list.lenient(cast(list[Any], listed), str(connection.get("id") or ""))
    return found


# Connect's connections to Google's own Workspace servers (gmailmcp.googleapis.com and so on):
# here they're one Google account on Google's servers, not separate web connections.
GOOGLES_OWN = (
    "Ringkeeper has its own: add the Google account (Connectors > Google account). It signs in "
    "through your Google app made for AI tools, which came over, onto Google's own servers"
)


def _googles_own(connection: JSON) -> bool:
    host = urlsplit(str(connection.get("url") or "")).hostname or ""
    return host.endswith("mcp.googleapis.com")


def _item(key: str, connection: JSON) -> Item:
    name = str(connection.get("name") or connection.get("id") or "tool")
    values, secrets = _values(connection.get("fields"))
    if connection.get("kind") == "remote" and _googles_own(connection):
        return Item(key, name, {}, "url", GOOGLES_OWN)
    if connection.get("kind") == "remote":
        spec: JSON = {"url": str(connection.get("url") or ""), "headers": values}
        if connection.get("transport") == "sse":  # an older server: SSE, not Streamable HTTP
            spec["transport"] = "sse"
        problem = (
            "its sign-in was made in Ringkeeper Connect: sign in to it again here, from "
            "Connectors > Browse connectors"
            if connection.get("auth") == "oauth"
            else None
        )
        return Item(key, name, spec, "url", problem, secrets)
    command = str(connection.get("command") or "")
    args = [str(a) for a in cast(list[Any], connection.get("args") or [])]
    if command == CONNECT_TOOLS and args == ["email-imap"]:
        return _mailbox(key, name, values, secrets)
    if command == CONNECT_TOOLS and args and args[0] in OWN_TILES:
        where = OWN_TILES[args[0]]
        return Item(key, name, {}, "command", f"Ringkeeper has its own: add {where} and sign in")
    spec = {"command": command, "args": args, "env": values}
    problem = claude_desktop.missing_command(command) if command else "has no command to start"
    return Item(key, name, spec, "command", problem, secrets)


def _mailbox(key: str, name: str, values: dict[str, str], secrets: int) -> Item:
    """Connect's Email (IMAP) as a Mailbox connection's secret: its server (SSL, or STARTTLS
    when Connect has SSL off), address, app password, sender's name and Drafts folder."""
    host = values.get("IMAP_HOST", "").strip()
    address = values.get("EMAIL_ADDRESS", "").strip()
    password = values.get("EMAIL_APP_PASSWORD", "")
    starttls = values.get("IMAP_SSL", "on").strip().lower() in OFF
    problem = (
        "its server, address or app password didn't come with it: add it here as a Mailbox"
        if not host or not address or not password
        else None
    )
    known = host.lower() == mailbox.PRESETS["privateemail"].imap and not starttls
    port = values.get("IMAP_PORT") or (mailbox.STARTTLS_PORT if starttls else mailbox.IMAP_PORT)
    spec: JSON = {
        "preset": "privateemail" if known else "custom", "address": address,
        "password": password, "test_address": "", "name": values.get("EMAIL_NAME", "").strip(),
        "drafts_folder": values.get("DRAFTS_FOLDER", "").strip(),
    }  # fmt: skip
    if not known:
        spec |= {
            "imap_host": host, "imap_port": int(port),
            "imap_security": "starttls" if starttls else "ssl",
        }  # fmt: skip
    return Item(key, name, spec, "mailbox", problem, secrets)


def done(session: Session) -> dict[str, str]:
    """What's been brought in already: its key -> the connection."""
    kinds = (InstanceType.MCP, InstanceType.MAILBOX)
    rows = session.scalars(select(Instance).where(Instance.type.in_(kinds))).all()
    return {str(i.config.get("server")): i.name for i in rows if i.config.get("source") == SOURCE}


def _slug(text: str) -> str:
    slug = re.sub("-+", "-", "".join(c if c.isalnum() else "-" for c in text.lower())).strip("-")
    return (slug or "client")[:50]


def plan(session: Session, payload: JSON) -> tuple[list[ClientPlan], list[Item]]:
    """What bringing it in would do: per client, and the tools for every client."""
    planned: list[ClientPlan] = []
    for raw in cast(list[Any], payload.get("clients") or []):
        sent = cast(JSON, raw) if isinstance(raw, dict) else {}
        name = " ".join(str(sent.get("name") or "").split())
        if not name or sent.get("archived"):
            continue
        found = clients.find(session, name)
        slug = found.slug if found is not None else None
        owned = (
            sorted(session.scalars(select(Project.name).where(Project.owner == slug)))
            if slug
            else []
        )
        new_project = None if owned else _free_project(session, name)
        entry = ClientPlan(
            name, found is not None, owned or [new_project or ""], new_project,
            switch_first=sent.get("switchFirst") is True,
            look_only=sent.get("guard") == "look_only",
            pinned=sent.get("pinned") is True,
        )  # fmt: skip
        for c in cast(list[Any], sent.get("connections") or []):
            conn = cast(JSON, c) if isinstance(c, dict) else {}
            if conn.get("off"):
                continue
            entry.items.append(item(f"{_slug(name)}:{conn.get('id')}", conn))
        planned.append(entry)
    every = [
        item(f"every:{cast(JSON, c).get('id')}", c)
        for c in cast(list[Any], payload.get("everyClient") or [])
        if isinstance(c, dict) and not cast(JSON, c).get("off")
    ]
    return planned, every


def _free_project(session: Session, name: str) -> str:
    base, n = _slug(name), 2
    slug = base
    while projects.find_project(session, slug) is not None:
        slug, n = f"{base}-{n}", n + 1
    return slug


def summary(session: Session, payload: JSON) -> JSON:
    """What the page shows before the click: no keys."""
    planned, every = plan(session, payload)
    brought = done(session)

    def shown(it: Item) -> JSON:
        return {
            "name": it.name,
            "transport": it.transport,
            "secrets": it.secrets,
            "problem": it.problem,
            "brought_in_as": brought.get(it.key),
            "never": it.never,
        }

    return {
        "sent_at": payload.get("createdAt"),
        "clients": [
            {
                "name": c.name,
                "exists": c.exists,
                "projects": c.projects,
                "new_project": c.new_project,
                "switch_first": c.switch_first,
                "look_only": c.look_only,
                "connections": [shown(i) for i in c.items],
            }
            for c in planned
        ],
        "every_client": [shown(i) for i in every],
        "own_apps": [
            {"name": str(cast(JSON, a).get("name") or ""), "vendor": cast(JSON, a).get("vendor")}
            for a in cast(list[Any], payload.get("ownApps") or [])
            if isinstance(a, dict)
        ],
    }


def _make(
    session: Session,
    settings: Settings,
    it: Item,
    *,
    owner: str,
    linked: list[str],
    shared: bool,
) -> str:
    name = claude_desktop.free_name(session, it.name)
    kind = InstanceType.MAILBOX if it.transport == "mailbox" else InstanceType.MCP
    ref = secrets_in.store_connection(session, settings, name, kind, json.dumps(it.spec))
    config: JSON = {"source": SOURCE, "server": it.key, "transport": it.transport}
    if kind is InstanceType.MAILBOX:
        config[mailbox.DRAFTS_ONLY] = True  # it can't send in Connect: nor here, until you say
    else:
        config["preview"] = claude_desktop.mcp.preview(it.spec)
    made = instances.create_instance(
        session,
        InstanceIn(
            name=name, title=it.name, type=kind,
            env=Env.DEV if shared else Env.PROD, secret_ref=ref, owner=owner, config=config,
            shared=shared, all_projects=shared,
        ),
    )  # fmt: skip
    made.never = list(it.never)  # as in Connect: these never run, whatever is approved
    for project in linked:
        bindings.set_binding(
            session, BindingIn(project=project, instance=name, allowed_tools=it.actions)
        )
    return name


def _own_apps(settings: Settings, payload: JSON) -> tuple[list[str], list[str]]:
    """Connect's own apps (Google, Microsoft, Meta, HubSpot, Asana) as Developer apps here. One
    that's here already is left as it is. Returns what came, and what to do before signing in."""
    from ringkeeper.services import developer_apps, google_oauth  # noqa: PLC0415

    came: list[str] = []
    notes: list[str] = []
    for raw in cast(list[Any], payload.get("ownApps") or []):
        app = cast(JSON, raw) if isinstance(raw, dict) else {}
        vendor, name = str(app.get("vendor") or ""), str(app.get("name") or "").strip()
        client_id, secret = str(app.get("clientId") or ""), str(app.get("secret") or "")
        if not client_id or not secret or not name:
            continue
        try:
            if vendor == "google":
                # Connect marks an app made for AI tools ("agent"): Google's own servers.
                google_oauth.add_app(settings, name, client_id, secret, app.get("agent") is True)
            elif vendor in APP_PROVIDERS:
                tenant = {"tenant": str(app["tenant"])} if app.get("tenant") else {}
                developer_apps.save_app(settings, APP_PROVIDERS[vendor], name, client_id, secret,
                                        tenant if vendor == "microsoft" else None)  # fmt: skip
                threads_id, threads_secret = app.get("threadsAppId"), app.get("threadsSecret")
                if vendor == "meta" and threads_id and threads_secret:
                    developer_apps.save_app(
                        settings, "threads", f"{name} (Threads)", str(threads_id),
                        str(threads_secret),
                    )  # fmt: skip
            else:
                continue
        except RuleViolationError:  # here already, or not usable here
            continue
        came.append(f"{name} ({vendor})")
        if vendor != "google":  # a Desktop app's loopback return works for Ringkeeper too
            notes.append(
                f"your own app {name}: add Ringkeeper's return address to it before signing in "
                "(Settings > Developer apps shows it)"
            )
    return came, notes


def _never_left(it: Item) -> str:
    """A connection that didn't come over had a never list: it has to be set again here."""
    if not it.never:
        return ""
    return (
        f". Its never list didn't come with it: once it's added here, put "
        f"{', '.join(it.never)} under its Details > Never run these"
    )


def bring_in(session: Session, settings: Settings, payload: JSON) -> JSON:
    """Make what the plan says. Returns what was made and what was left, with why."""
    planned, every = plan(session, payload)
    brought = done(session)
    made: list[str] = []
    left: list[str] = []
    new_clients: list[str] = []
    new_projects: list[str] = []
    for c in planned:
        usable = [i for i in c.items if i.problem is None and i.key not in brought]
        left += [f"{c.name}: {i.name} ({i.problem}){_never_left(i)}" for i in c.items if i.problem]
        if not usable and c.exists:
            continue
        slug = clients.ensure(session, c.name)
        if not c.exists:
            new_clients.append(c.name)
        if c.switch_first:  # as in Connect: AI apps switch to it before using it
            clients.set_use_without_switching(session, slug, False)
        if c.look_only:  # as in Connect: nothing is changed for it
            clients.set_look_only(session, slug, True)
        if c.pinned:
            clients.set_pinned(session, slug, True)
        linked = c.projects
        if c.new_project:
            projects.create_project(
                session, ProjectIn.model_validate({"name": c.new_project, "owner": slug,
                                                   "title": c.name})
            )  # fmt: skip
            new_projects.append(c.new_project)
            linked = [c.new_project]
        for it in usable:
            made.append(_make(session, settings, it, owner=slug, linked=linked, shared=False))
    for it in every:
        if it.problem:
            left.append(f"for every client: {it.name} ({it.problem}){_never_left(it)}")
        elif it.key not in brought:
            made.append(
                _make(session, settings, it, owner=instances.SHARED_OWNER, linked=[], shared=True)
            )
    apps, app_notes = _own_apps(settings, payload)
    left += app_notes
    if not made and not new_clients and not apps:
        raise RuleViolationError("There's nothing new to bring in: it's all here already.")
    admin_audit.record(
        session, "connect.brought_in",
        f"brought in from Ringkeeper Connect: {len(new_clients)} new clients, "
        f"{len(made)} connections, {len(apps)} of your own apps",
        by="owner", details={"connections": made, "clients": new_clients, "apps": apps},
    )  # fmt: skip
    return {
        "connections": made, "clients": new_clients, "projects": new_projects, "left": left,
        "apps": apps,
    }  # fmt: skip
