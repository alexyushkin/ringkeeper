"""Connections to remote MCP servers: signed in, or with a pasted token or header.

A server is one of three things:

- a service with built-in rules (ringkeeper.remote: Neon, Supabase, ...),
  named by its key; its link to a project can be narrowed, and its SQL tools
  are checked like a database's;
- a server from the catalog (services.catalog), named by its registry name;
- any server added by its address.

A catalog server or an address that is one of the services with built-in
rules connects as that service. Everything else gets the generic rules: the
server's own tool annotations decide what runs without asking, and a tool
without them waits for approval (adapters.mcp).

Either way the result is an `mcp` connection: its secret (in the vault) names
the server's URL with the OAuth tokens or the headers, and its config says
which server it is. A connection belongs to one client, or (a shared tool: a
server that holds no client's data) to you, for any client's projects; with
`project`, it's linked to that project too.
"""

import base64
import json
import re
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from ringkeeper import remote
from ringkeeper.config import Settings
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Env, Instance, InstanceType
from ringkeeper.schemas import BindingIn, InstanceIn
from ringkeeper.services import (
    admin_audit,
    bindings,
    catalog,
    clients,
    instances,
    projects,
    secrets_in,
)

HEADER_NAME_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


@dataclass(frozen=True)
class NewConnection:
    name: str
    owner: str
    env: Env
    remote: str | None = None  # a service with built-in rules
    url: str | None = None  # any other server's address
    server: str | None = None  # its name in the MCP Registry, if it came from there
    project: str | None = None
    scope: dict[str, str] | None = None
    shared: bool = False  # a shared tool (an MCP server with no client's data)
    all_projects: bool = False
    title: str | None = None  # as shown ("Notion · General Informatics LLC")

    def as_dict(self) -> dict[str, Any]:
        return {
            "remote": self.remote, "url": self.url, "server": self.server, "name": self.name,
            "owner": self.owner, "env": self.env.value, "project": self.project,
            "scope": self.scope or {}, "shared": self.shared, "all_projects": self.all_projects,
            "title": self.title,
        }  # fmt: skip

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NewConnection":
        return cls(
            remote=data.get("remote"), url=data.get("url"), server=data.get("server"),
            name=str(data["name"]), owner=str(data["owner"]), env=Env(data["env"]),
            project=data.get("project"), scope=data.get("scope") or None,
            shared=bool(data.get("shared")), all_projects=bool(data.get("all_projects")),
            title=data.get("title"),
        )  # fmt: skip


def service(key: str) -> remote.Remote:
    found = remote.BY_KEY.get(key)
    if found is None:
        raise RuleViolationError(f"'{key}' isn't a service Ringkeeper connects to.")
    return found


def resolve(new: NewConnection) -> NewConnection:
    """The connection with its address checked, and a known service recognized by it."""
    if new.remote:
        known = service(new.remote)
        if known.local and known.local_fields:  # a program here, with the keys from the form
            return replace(new, url=None)
        if known.local:
            raise RuleViolationError(f"{known.name} connects from your login on this computer.")
        if not known.url_label:
            return replace(new, url=known.url)
        if not new.url:
            raise RuleViolationError(f"Give {known.url_label.lower()}.")
        return replace(new, url=catalog.check_remote_url(new.url))
    if not new.url:
        raise RuleViolationError("Give the MCP server's address (https://...).")
    url = catalog.check_remote_url(new.url)
    known = next((r for r in remote.CATALOG if r.url and catalog.same_url(url, r.url)), None)
    if known is not None:
        return replace(new, remote=known.key, url=known.url)
    if new.scope:
        raise RuleViolationError("Only services with built-in rules can be narrowed.")
    return replace(new, url=url)


def url_of(new: NewConnection) -> str:
    return resolve(new).url or ""


def check(session: Session, new: NewConnection) -> NewConnection:
    """Before anything is stored or anyone is sent to sign in."""
    new = resolve(new)
    check_new(session, new)
    return new


def check_new(session: Session, new: NewConnection) -> None:
    """The name is free, and the project (if any) is the same client's."""
    if instances.find_instance(session, new.name) is not None:
        raise RuleViolationError(f"A connection named '{new.name}' already exists.")
    if new.project is not None:
        found = projects.get_project(session, new.project)
        owner = found.owner
        if not new.shared and not bindings.same_client(owner, new.owner):
            raise RuleViolationError(
                f"'{found.title}' is {clients.display(session, owner)}'s project; this "
                f"connection is for {clients.display(session, new.owner)}."
            )


def can_sign_in(new: NewConnection) -> None:
    """Services known not to let apps register themselves say so before trying."""
    if new.remote and not service(new.remote).signin:
        raise RuleViolationError(
            f"{service(new.remote).name} doesn't offer sign-in. Paste a token instead."
        )


def token_secret(new: NewConnection, token: str) -> str:
    """A pasted token, sent the way the service expects (Authorization: Bearer ...)."""
    new = resolve(new)
    scheme = "Bearer"
    token = "".join(token.split())
    if not token:
        raise RuleViolationError("The token is empty.")
    if new.remote:
        found = service(new.remote)
        if found.paste is None:
            raise RuleViolationError(f"{found.name} connects by signing in only.")
        if found.auth_header:  # its own header, the key as it is
            return json.dumps({"url": new.url, "headers": {found.auth_header: token}})
        scheme = found.auth_scheme
        if found.basic:
            if ":" not in token:
                raise RuleViolationError("Give it as user:password.")
            scheme, token = "Basic", base64.b64encode(token.encode()).decode()
    return json.dumps({"url": new.url, "headers": {"Authorization": f"{scheme} {token}"}})


def headers_secret(new: NewConnection, headers: dict[str, str]) -> str:
    """Headers the server needs (an API key header, say), as the catalog or the user names them."""
    new = resolve(new)
    cleaned = {k.strip(): v.strip() for k, v in headers.items() if k.strip() and v.strip()}
    if not cleaned:
        raise RuleViolationError("Fill in the header the server needs.")
    if bad := sorted(k for k in cleaned if not set(k) <= HEADER_NAME_CHARS):
        raise RuleViolationError(f"'{bad[0]}' isn't a header name.")
    return json.dumps({"url": new.url, "headers": cleaned})


def local_secret(key: str, env: dict[str, str]) -> str:
    """How to start a cloud's own server on this computer, with this login."""
    found = service(key)
    command, *args = found.local
    return json.dumps({"command": command, "args": args, "env": {**found.local_env, **env}})


def fields_secret(new: NewConnection, values: dict[str, str]) -> str:
    """A program on this computer that takes its keys from a form (Namecheap): each one checked."""
    found = service(str(new.remote or ""))
    if not found.local_fields:
        raise RuleViolationError(f"{found.name} doesn't take settings this way.")
    env: dict[str, str] = {}
    for f in found.local_fields:
        value = (values.get(f.env) or "").strip()
        if not value:
            raise RuleViolationError(f"Fill in {f.label.lower()}.")
        if f.pattern and not re.fullmatch(f.pattern, value):
            raise RuleViolationError(f.pattern_hint or f"{f.label} doesn't look right.")
        env[f.env] = value
    from ringkeeper.services.claude_desktop import missing_command  # noqa: PLC0415 (it reaches us)

    if missing := missing_command(found.local[0]):
        raise RuleViolationError(f"{found.name} {missing}.")
    return local_secret(found.key, env)


def open_secret(new: NewConnection) -> str:
    """A server that needs nothing: only its address."""
    return json.dumps({"url": resolve(new).url, "headers": {}})


def _shown(new: NewConnection) -> str | None:
    """The address as it's shown: a customer's own one may hold a key, so only its host."""
    if new.remote and service(new.remote).url_label:
        return urlsplit(new.url or "").hostname
    return new.url


def create(
    session: Session,
    settings: Settings,
    new: NewConnection,
    secret: str,
    *,
    how: str,
    extra: dict[str, Any] | None = None,
) -> Instance:
    """Store the secret, add the connection (and its link). `how`: signin, token, headers or
    open (nothing needed). `extra`: more for its config (who signed in, when it ends)."""
    new = check(session, new)
    ref = secrets_in.store_connection(session, settings, new.name, InstanceType.MCP, secret)
    config: dict[str, Any] = {**(extra or {}), "source": how, "preview": _shown(new)}
    if new.remote:
        config["remote"] = new.remote
        label = service(new.remote).name
    else:
        label = new.server or new.url or "MCP server"
    if new.server:
        config["registry"] = new.server
    instance = instances.create_instance(
        session,
        InstanceIn(
            name=new.name, title=new.title, type=InstanceType.MCP, env=new.env, secret_ref=ref,
            owner=new.owner, config=config, shared=new.shared, all_projects=new.all_projects,
        ),
    )  # fmt: skip
    via = {"signin": "signed in", "token": "token", "headers": "headers", "open": "no key"}.get(
        how, how
    )
    if new.shared:
        via += ", shared tool"
    admin_audit.record(
        session, "connection.create",
        f"added {label} connection {new.name} ({new.env}, {via})",
        by="owner", instance=new.name,
    )  # fmt: skip
    link(session, new)
    return instances.get_instance(session, instance.name)


def link(session: Session, new: NewConnection) -> None:
    if new.project is None:
        return
    bindings.check_same_client(session, new.project, new.name)
    bindings.set_binding(
        session, BindingIn(project=new.project, instance=new.name, scope=new.scope or {})
    )
    admin_audit.record(
        session, "binding.set", f"connected {new.name}", by="owner", project=new.project,
        instance=new.name,
    )  # fmt: skip


def catalog_shelf() -> list[dict[str, Any]]:
    """The Recommended shelf: services with built-in rules, how they sign in and narrow."""
    return [
        {
            "key": r.key, "name": r.name, "url": r.url, "signin": r.signin, "paste": r.paste,
            "paste_url": r.paste_url, "paste_steps": r.paste_steps,
            "paste_warning": r.paste_warning, "note": r.note,
            "scope": [{"key": f.key, "label": f.label, "hint": f.hint} for f in r.scope],
            "sql": bool(r.sql_tools), "category": r.category, "url_label": r.url_label,
            "url_hint": r.url_hint, "local": bool(r.local), "needs": r.needs,
            "provider": r.provider, "provider_steps": r.provider_steps,
            "provider_scopes": list(r.provider_scopes), "beta": r.beta,
            "local_fields": [
                {"env": f.env, "label": f.label, "secret": f.secret, "hint": f.hint, "url": f.url,
                 "pattern": f.pattern, "pattern_hint": f.pattern_hint,
                 "placeholder": f.placeholder}
                for f in r.local_fields
            ],
        }
        for r in remote.CATALOG
        if r.shelf
    ]  # fmt: skip
