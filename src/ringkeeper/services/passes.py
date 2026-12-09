"""Passes: an AI app on this computer (Claude Desktop, Claude Code, Cursor) using one project.

A pass reaches the gateway the way a task does, and every call goes through the same checks:
the project's own links, the same-client rule (checked again on each call), scope, holds,
audit, scrubbing, plan limits and undo. It reaches nothing else: not the model, not the
architect, not another project.

Its token lives in the vault; the database keeps only its hash, so a copied database can't be
used to call anything. Revoking a pass stops it on its next call.

A pass for every client has no project of its own. The AI app chooses one project at a time
(the bridge's ringkeeper_use_client), and each call names it in a header: the call is then
checked exactly as that project's pass's would be. With none named, it reaches nothing but the
list of projects to choose from.

The choice is the app's, so it's the same in every chat of that app. A call can also name its
own client or project (its `client` argument, for_call): it then runs for that project, with that
project's links and holds, and the app's choice stays as it was. So a scheduled task can work on
one client while a chat works on another. A client can ask to be switched to first instead
(Client.use_without_switching).
"""

import hashlib
import io
import json
import os
import re
import secrets
import sys
import zipfile
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ringkeeper import __version__
from ringkeeper.calls import Caller
from ringkeeper.config import Settings
from ringkeeper.errors import AlreadyExistsError, NotFoundError, RuleViolationError
from ringkeeper.models import Client, Pass, Project
from ringkeeper.services import clients as client_names
from ringkeeper.services.projects import find_project, get_project
from ringkeeper.vault import Vault

PREFIX = "rkp_"  # tells a pass from a worker token at a glance
SESSION = "pass:"  # its calls' session id, in the audit log and on approvals
REF = "file://ringkeeper/passes/{name}"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PROJECT_HEADER = "x-ringkeeper-project"  # the project a call from a pass for every client is for
CHOOSE_FIRST = (
    "This connection is for every client: say which one this call is for with client=... "
    "(its name, or a project's name), or choose one for every call with ringkeeper_use_client "
    "(ringkeeper_list_clients lists them)."
)


def is_pass_token(token: str) -> bool:
    return token.startswith(PREFIX)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def ref(name: str) -> str:
    return REF.format(name=name)


def session_id(row: Pass) -> str:
    return f"{SESSION}{row.name}"


def is_pass_session(value: str | None) -> bool:
    return bool(value) and str(value).startswith(SESSION)


def find(session: Session, name: str) -> Pass | None:
    return session.scalars(
        select(Pass).where(Pass.name == name).options(selectinload(Pass.project))
    ).one_or_none()


def get(session: Session, name: str) -> Pass:
    found = find(session, name)
    if found is None:
        raise NotFoundError(f"There's no pass named {name}. It may have been removed.")
    return found


def list_passes(session: Session) -> list[Pass]:
    query = select(Pass).options(selectinload(Pass.project)).order_by(Pass.name)
    return list(session.scalars(query))


def create(session: Session, vault: Vault, name: str, project: str | None) -> Pass:
    """A new pass for one project, or (None) for every client. Its token goes to the vault,
    never back to the caller."""
    if not NAME.match(name):
        raise RuleViolationError(
            "A pass's name uses lowercase letters, digits and dashes, like acme-claude-desktop."
        )
    if find(session, name) is not None:
        raise AlreadyExistsError(f"There's already a pass named {name}. Pick another name.")
    owner = get_project(session, project) if project is not None else None
    token = PREFIX + secrets.token_urlsafe(32)
    row = Pass(name=name, project=owner, token_hash=_hash(token))
    session.add(row)
    session.flush()
    vault.store(ref(name), token)
    return row


def revoke(session: Session, name: str, *, by: str) -> Pass:
    row = get(session, name)
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        row.revoked_by = by
        session.flush()
    return row


def remove(session: Session, vault: Vault, name: str) -> None:
    """Gone: revoked first if it wasn't, and its token taken out of the vault."""
    row = get(session, name)
    session.delete(row)
    session.flush()
    vault.delete(ref(name))


APPROVE_HOW = (
    "To decide, the user opens this link to Ringkeeper's Approvals and clicks Approve or Deny "
    "on the change. Give them the link."
)


def approval_link(session: Session, settings: Settings) -> dict[str, str]:
    """Where the user decides on a pass's held call: the signed Open link (as in Slack and
    Telegram) and what to click there. Empty when there's no address to give."""
    from ringkeeper.channels import links  # noqa: PLC0415 (links reaches the inbox)

    url = links.open_url(session, settings, "/approvals")
    return {"open": url, "how": APPROVE_HOW} if url else {}


def server_name(name: str) -> str:
    """What the AI app lists it as: ringkeeper-acme-claude-desktop."""
    return f"ringkeeper-{name}"


def python() -> str:
    """The Python that runs Ringkeeper. The installed app's is in its install folder, the one
    the app starts its backend with (shell/src/backend.rs): python\\python.exe on Windows,
    python/bin/python3 on a Mac. An update puts the new version at that same path. A
    developer's copy, run from its own virtual environment, gives that environment's."""
    bundled = Path(sys.prefix) / ("python.exe" if sys.platform == "win32" else "bin/python3")
    return str(bundled) if bundled.is_file() else sys.executable


def launch(settings: Settings, name: str) -> dict[str, Any]:
    """How an AI app on this computer starts the pass: Ringkeeper's Python, its bridge, and
    this install's data folder (and keychain name, when it isn't the usual one). No token:
    the bridge reads it from the vault."""
    env: dict[str, str] = {}
    if settings.keychain_service != Settings.model_fields["keychain_service"].default:
        env["RINGKEEPER_KEYCHAIN_SERVICE"] = settings.keychain_service
    if os.environ.get("RINGKEEPER_ENV_FILE") == "":  # as the app runs it: no .env from the app
        env["RINGKEEPER_ENV_FILE"] = ""
    args = ["-m", "ringkeeper", "mcp", "--pass", name, "--data-dir", str(settings.data_dir)]
    return {"command": python(), "args": args, "env": env}


RELAY = "server/relay.js"


def extension(settings: Settings, name: str, project_title: str) -> bytes:
    """The pass as a Claude Desktop extension (.mcpb): opening it installs it. Claude runs its
    relay on its own Node, and the relay starts the same bridge as the other apps from
    Ringkeeper's install folder, again after an update. There's no key in it."""
    started = launch(settings, name)
    manifest = {
        "manifest_version": "0.3",
        "name": server_name(name),
        "display_name": f"Ringkeeper: {project_title}",
        "version": __version__,
        "description": (
            f"{project_title}'s connections through Ringkeeper. Every call is checked by "
            "Ringkeeper, and changes to production wait for your approval there."
        ),
        "author": {"name": "Ringkeeper"},
        "server": {
            "type": "node",
            "entry_point": RELAY,
            "mcp_config": {
                "command": "node",
                "args": [f"${{__dirname}}/{RELAY}", started["command"], *started["args"]],
                "env": started["env"],
            },
        },
        "compatibility": {"platforms": ["win32", "darwin"]},
    }
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
        relay = resources.files("ringkeeper.desktop").joinpath("relay.js").read_text("utf-8")
        bundle.writestr(RELAY, relay)
    return blob.getvalue()


class PassError(Exception):
    """Why a pass token was refused, for the 401."""


def verify(session: Session, token: str, chosen: str | None = None) -> Caller:
    """The caller a pass token stands for. `chosen`: the project a pass for every client is
    using (its call's header); a one-project pass may only name its own. A pass for every
    client with none chosen is a caller with no project, which reaches no connection. Raises
    PassError if it can't be used."""
    row = session.scalars(
        select(Pass).where(Pass.token_hash == _hash(token)).options(selectinload(Pass.project))
    ).one_or_none()
    if row is None:
        raise PassError("that pass doesn't exist (it may have been removed)")
    if row.revoked_at is not None:
        raise PassError(f"the pass {row.name} has been revoked")
    if row.project is not None:
        if chosen and chosen != row.project.name:
            raise PassError(f"the pass {row.name} is for {row.project.name} only")
        project: str | None = row.project.name
    elif chosen:
        if find_project(session, chosen) is None:
            raise PassError(f"there's no project {chosen} (it may have been removed)")
        project = chosen
    else:
        project = None
    row.last_used_at = datetime.now(UTC)
    return Caller(project, session_id(row), session_id(row), every_client=row.project is None)


def for_every_client(row: Pass) -> bool:
    return row.project_id is None


def named_project(session: Session, wanted: str) -> str:
    """The project a call's `client` names: a project's name or title, or a client's name (or
    id) with one project or a default project. Raises RingkeeperError saying what to use."""
    from ringkeeper.services.calls import RefusalError  # noqa: PLC0415 (calls reaches passes)

    said = " ".join(wanted.split()).casefold()
    rows = [tuple(r) for r in session.execute(select(Project.name, Project.title, Project.owner))]
    for name, title, _owner in rows:
        if said in {name.casefold(), (title or "").casefold()}:
            return name
    client = client_names.find(session, wanted)
    if client is not None:
        theirs = sorted(name for name, _t, owner in rows if client_names.key(owner) == client.slug)
        chosen = client_names.default_project(session, client.slug)
        if chosen:
            return chosen
        if theirs:
            listed = ", ".join(theirs)
            raise RefusalError(
                f"{client.name} has several projects ({listed}) and no default project. Name "
                "the project in client=..., so nothing was run.",
                f"call named client {client.slug}, which has several projects",
            )
        raise RefusalError(
            f"{client.name} has no project yet, so nothing was run.",
            f"call named client {client.slug}, which has no project",
        )
    raise RefusalError(
        f"There's no client or project called {wanted!r} in Ringkeeper, so nothing was run. "
        "ringkeeper_list_clients lists them.",
        f"call named an unknown client or project {wanted!r}",
    )


def for_call(session: Session, caller: Caller, wanted: str) -> Caller:
    """The caller for one call that names its client or project. A pass for every client runs
    it for that project, leaving the app's choice as it is, unless the client asks to be
    switched to first. Anything else may only name its own project. Raises RefusalError."""
    from ringkeeper.services.calls import RefusalError  # noqa: PLC0415 (calls reaches passes)

    project = named_project(session, wanted)
    if project == caller.project:
        return caller
    owner = session.scalar(select(Project.owner).where(Project.name == project)) or ""
    client = session.get(Client, client_names.key(owner))
    whose = client.name if client is not None else owner
    if client is not None and client.archived_at is not None:
        raise RefusalError(
            f"{whose} is archived in Ringkeeper, so nothing was run. The user can bring it back "
            "on the client's Settings tab.",
            f"call named archived client {client.slug}",
        )
    if not caller.every_client:
        mine = caller.project or "none"
        raise RefusalError(
            f"This connection is only for the project {mine}, so it can't run for {whose} "
            f"({project}). Nothing was run.",
            f"call named project {project}; this caller is for {mine} only",
        )
    chosen_owner = (
        session.scalar(select(Project.owner).where(Project.name == caller.project))
        if caller.project
        else None
    )
    same_client = chosen_owner is not None and client_names.key(chosen_owner) == client_names.key(
        owner
    )
    if client is not None and not client.use_without_switching and not same_client:
        now = (
            f"the chosen client is {client_names.display(session, chosen_owner)}"
            if chosen_owner
            else "no client is chosen"
        )
        raise RefusalError(
            f"{whose} is set so AI apps must switch to it before using it, and {now}. Nothing "
            f"was run. Ask the user before calling ringkeeper_use_client with {whose}: that "
            "switches every chat in this app.",
            f"call named {project}; {client.slug} must be switched to first",
        )
    return Caller(
        project, caller.session_id, caller.token_id, every_client=True, named=True,
        chosen=caller.project,
    )  # fmt: skip


def ran_for(session: Session, caller: Caller) -> str | None:
    """What a result says when its call named a project other than the one chosen in the app."""
    if not caller.named or caller.chosen == caller.project or caller.project is None:
        return None
    owners = {caller.project: "", **({caller.chosen: ""} if caller.chosen else {})}
    for name in owners:
        owner = session.scalar(select(Project.owner).where(Project.name == name))
        owners[name] = client_names.display(session, owner) if owner else name
    ran = f"Ran for {owners[caller.project]} ({caller.project})"
    if caller.chosen is None:
        return f"{ran}; no client is chosen in this app."
    return f"{ran}; the chosen client is {owners[caller.chosen]} ({caller.chosen})."
