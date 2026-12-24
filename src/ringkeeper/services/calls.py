"""The call pipeline: every gateway tool call and every approval goes through here.

Checks run in a fixed order, and the first failure refuses the call:

1. a valid worker token (verified before this module is reached; a missing
   caller is refused here too, defensively)
2. the instance exists (omitted only for reads, via the project's default)
3. the instance is bound to the token's project, and is that project's client's or a
   shared tool (a link forced across clients is still refused)
4. the tool isn't on the connection's never list (services.never_list), and is in the
   binding's allowed_tools (empty = all)
5. the call stays inside the binding's scope, if it has one: IDs it pins are
   filled in or checked, and account-wide tools are refused (ringkeeper.remote)

Then reads run; writes to dev/staging run and are audited; writes to prod are
held as a decision unless the tool is in preapproved_writes.

Agents see one message for "no such instance" and "not bound", so a project
can't discover another client's instance names; the audit row keeps the
precise reason.
"""

import inspect
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, cast

import anyio.to_thread
from sqlalchemy import select
from sqlalchemy.orm import Session

from ringkeeper import browser, plan_limits, remote, sensitive, signed_links
from ringkeeper.adapters import ADAPTERS, agent_name, mcp, vendor
from ringkeeper.adapters.base import (
    IMAGE,
    JSON,
    Adapter,
    Hold,
    Image,
    PlanLimitError,
    Target,
    ToolError,
    ToolKind,
    ToolSpec,
    holds_drafts,
)
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RingkeeperError, RuleViolationError
from ringkeeper.models import (
    AuditEvent,
    AuditOutcome,
    Decision,
    DecisionStatus,
    Env,
    Instance,
    InstanceType,
    Project,
    ProjectInstance,
)
from ringkeeper.scrub import scrub, scrub_obj
from ringkeeper.services import (
    agents,
    audit,
    bindings,
    call_source,
    clients,
    continuations,
    decisions,
    dry_run,
    google_oauth,
    holds,
    instances,
    mcp_oauth,
    mcp_tools,
    never_list,
    passes,
    plan_notes,
    revocations,
    setup_check,
    trusts,
    undo,
)
from ringkeeper.vault import Vault, VaultError

logger = logging.getLogger(__name__)


OFF_KEY = "off"  # in a connection's config: kept, but nothing may use it


class RefusalError(RingkeeperError):
    """A policy refusal. `str()` is for the agent; `reason` is for the audit log."""

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason or message


@dataclass(frozen=True)
class Authorized:
    instance: str
    env: Env
    base_url: str | None
    secret_ref: str
    preapproved: bool
    config: JSON
    scope: dict[str, str] = field(default_factory=dict[str, str])


async def _db[T](fn: Callable[[Session], T]) -> T:
    """Run a unit of DB work in a worker thread (SQLAlchemy here is synchronous)."""

    def work() -> T:
        with session_scope() as session:
            return fn(session)

    return await anyio.to_thread.run_sync(work)


def _usable(project: Project) -> list[ProjectInstance]:
    """The project's links, without any to another client's connection, one that holds notes
    or one that's turned off (all refused anyway)."""
    return [
        b for b in project.bindings
        if not bindings.crosses_clients(project, b.instance)
        and not instances.notes_only(b.instance)
        and not (b.instance.config or {}).get(OFF_KEY)
    ]  # fmt: skip


def _bound_names(project: Project, call: ToolCall) -> str:
    names = sorted(b.instance.name for b in _usable(project) if b.instance_type == call.service)
    return ", ".join(names) or "none"


def _named(session: Session, name: str, unavailable: str) -> Instance:
    instance = session.scalars(select(Instance).where(Instance.name == name)).one_or_none()
    if instance is None:
        raise RefusalError(unavailable, f"instance '{name}' does not exist")
    if instances.notes_only(instance):
        raise RefusalError(
            f"instance '{name}' holds agents' notes, so it isn't a tool. Use recall and remember.",
            f"instance '{name}' is for memory only",
        )
    return instance


def no_project(caller: Caller) -> RefusalError:
    """Why a caller with no project is refused: a pass for every client that hasn't chosen
    one yet is told how to; anything else has no verified caller."""
    from ringkeeper.services import passes  # noqa: PLC0415 (passes reaches projects)

    if passes.is_pass_session(caller.session_id):
        return RefusalError(passes.CHOOSE_FIRST, "every-client pass with no client chosen")
    return RefusalError("a valid worker token is required", "no verified caller")


def _refuse_if_never(instance: Instance, call: ToolCall) -> None:
    """Never run these: before the link's own choices, approvals or grants (this runs again
    when a held call is approved), and for a tool asked for behind call_tool too."""
    if listed := never_list.blocked(instance.never, call.tool, _which(call)):
        raise RefusalError(
            never_list.message(listed, instance.title or instance.name),
            f"{listed} is on the connection's never list",
        )


def authorize(session: Session, call: ToolCall, spec: ToolSpec) -> Authorized:
    """Checks 2-4. Raises RefusalError on the first one that fails."""
    caller = call.caller
    if caller.project is None:
        raise no_project(caller)
    project = session.scalars(select(Project).where(Project.name == caller.project)).one_or_none()
    if project is None:
        raise RefusalError(
            f"project '{caller.project}' from the worker token no longer exists",
            "token project does not exist",
        )

    name = call.instance
    if name is None:
        if spec.kind is ToolKind.WRITE:
            raise RefusalError(
                f"'{call.tool}' writes, so it needs an explicit instance (instance=...). "
                f"{agent_name(call.service)} instances for {project.name}: "
                f"{_bound_names(project, call)}",
                "write without an explicit instance",
            )
        default = next(
            (b for b in _usable(project) if b.is_default and b.instance_type == call.service), None
        )
        if default is None:
            raise RefusalError(
                f"project '{project.name}' has no default {agent_name(call.service)} "
                f"instance; pass instance=... ({_bound_names(project, call)})",
                "read without instance and no default",
            )
        name = default.instance.name

    unavailable = (
        f"instance '{name}' is not available to project '{project.name}'. "
        f"{agent_name(call.service)} instances it can use: {_bound_names(project, call)}"
    )
    instance = _named(session, name, unavailable)
    binding = session.scalars(
        select(ProjectInstance).where(
            ProjectInstance.project_id == project.id, ProjectInstance.instance_id == instance.id
        )
    ).one_or_none()
    if binding is None:
        raise RefusalError(
            unavailable, f"instance '{name}' is not bound to project '{project.name}'"
        )
    if instances.excluded(instance, project):  # never linked; refused even if it were
        raise RefusalError(
            unavailable, f"instance '{name}' is for all projects except '{project.name}'"
        )
    if bindings.crosses_clients(project, instance):  # can't be linked; refused if it is
        raise RefusalError(
            unavailable,
            f"instance '{name}' belongs to client '{instance.owner}', project "
            f"'{project.name}' to '{project.owner}'",
        )
    agent = agents.for_worker_session(session, caller.session_id)
    if agent is not None and instance.name not in agent.connections:
        raise RefusalError(
            f"instance '{name}' isn't one of the {agent.name} agent's connections. It can "
            f"use: {', '.join(agent.connections) or 'none'}",
            f"instance '{name}' is not one of agent '{agent.name}''s connections",
        )
    if (instance.config or {}).get(OFF_KEY):
        raise RefusalError(
            f"connection '{name}' is turned off in Ringkeeper, so nothing was run. The owner can "
            "turn it back on under Connections",
            f"instance '{name}' is turned off",
        )
    if instance.type != call.service:
        raise RefusalError(
            f"instance '{name}' is a {agent_name(instance.type)} instance; "
            f"call it through /mcp/{agent_name(instance.type)}",
            f"instance is {instance.type}, endpoint is {call.service}",
        )

    _refuse_if_never(instance, call)

    # A revert only puts back what one of this link's own tools changed.
    revert = call.tool == undo.REVERT_TOOL
    if binding.allowed_tools and call.tool not in binding.allowed_tools and not revert:
        raise RefusalError(
            f"tool '{call.tool}' is not allowed on instance '{name}' for project "
            f"'{project.name}'. Allowed: {', '.join(binding.allowed_tools)}",
            "tool not in allowed_tools",
        )
    return Authorized(
        instance=instance.name,
        env=instance.env,
        base_url=instance.base_url,
        secret_ref=instance.secret_ref,
        preapproved=call.tool in binding.preapproved_writes,
        # Its title too, as people read it ("Acme's Google"): what a tool labels itself with.
        config={**({"title": instance.title} if instance.title else {}), **(instance.config or {})},
        scope=dict(binding.scope or {}),
    )


def _takes(spec: ToolSpec) -> list[str]:
    return list(inspect.signature(spec.handler).parameters)[1:]


def _reaches_an_account(call: ToolCall, rules: remote.ScopeSpec) -> bool:
    return call.tool == "call_tool" and str(call.args.get("tool", "")) not in rules.open_tools


def narrowed(call: ToolCall, spec: ToolSpec, auth: Authorized) -> JSON:
    """The call's arguments inside the binding's scope (check 5). Raises RefusalError."""
    rules = remote.spec_for(call.service.value, auth.config)
    if rules is not None and rules.required and not auth.scope and _reaches_an_account(call, rules):
        first = rules.fields[0].label.lower()
        why = f"this project's link to {rules.name} doesn't say which {first} it may use"
        raise RefusalError(f"{why}: the user can set it on the link", why)
    if not auth.scope or rules is None:
        return call.args
    if call.service is InstanceType.N8N:
        return call.args  # no argument says which tag a workflow has: the adapter checks
    try:
        if call.service is not InstanceType.MCP:
            return remote.narrow(rules, auth.scope, call.tool, call.args, _takes(spec))
        if call.tool != "call_tool":
            return call.args  # list_tools: filtered after it answers
        tool = str(call.args.get("tool", ""))
        arguments = cast(JSON, call.args.get("arguments") or {})
        takes = cast(JSON, auth.config.get("arguments") or {}).get(tool)
        inner = remote.narrow(rules, auth.scope, tool, arguments, takes)
        return {**call.args, "arguments": inner}
    except remote.ScopeError as error:
        raise RefusalError(str(error), f"outside the link's scope: {error}") from None


def _limit_listing(result: JSON, auth: Authorized) -> JSON:
    """A scoped link's tool list: only what it can call, and what it's limited to."""
    rules = remote.spec_for(InstanceType.MCP.value, auth.config)
    if not auth.scope or rules is None:
        return result
    listed = cast(list[JSON], result.get("tools") or [])
    kept = [
        t for t in listed
        if remote.usable(rules, auth.scope, str(t.get("name")),
                         list(cast(JSON, t.get("input_schema") or {}).get("properties") or {}))
    ]  # fmt: skip
    return {**result, "tools": kept, "limited_to": dict(auth.scope)}


def _record(call: ToolCall, outcome: AuditOutcome, **fields: Any) -> None:
    with session_scope() as session:
        audit.record(session, call, outcome, **fields)


def _named_or_refuse(call: ToolCall) -> ToolCall:
    """A call that names its client or project, with the caller for that project (refused and
    audited when it can't be)."""
    from ringkeeper.services import passes  # noqa: PLC0415 (passes reaches projects)

    with session_scope() as session:
        try:
            return replace(call, caller=passes.for_call(session, call.caller, call.client or ""))
        except RefusalError as refusal:
            caught = refusal
    _record(call, AuditOutcome.REFUSED, reason=caught.reason)
    raise caught


def _authorize_or_refuse(call: ToolCall, spec: ToolSpec) -> Authorized:
    with session_scope() as session:
        try:
            return authorize(session, call, spec)
        except RefusalError as refusal:
            caught = refusal
    _record(call, AuditOutcome.REFUSED, reason=caught.reason)
    raise caught


def _target(vault: Vault, adapter: Adapter, auth: Authorized, project: str | None) -> Target:
    try:
        secret = google_oauth.connection_secret(
            vault, adapter.service, auth.instance, auth.secret_ref
        )
    except VaultError as error:
        raise ToolError(
            f"the key for connection '{auth.instance}' can't be read ({error}); the user can "
            "paste it again on the connection's page"
        ) from None
    except mcp_oauth.SignInError as error:
        raise ToolError(
            f"the sign-in for '{auth.instance}' needs renewing ({error}); the user can sign "
            "in again under Connections"
        ) from None
    secret.also_scrub(*adapter.secret_fragments(secret.reveal()))
    call_source.note_connection(auth.instance, adapter.service, secret.reveal())  # Gmail?
    return Target(
        auth.instance, auth.env, auth.base_url, secret, auth.config, project, dict(auth.scope)
    )


def _service_name(target: Target) -> str:
    """The service as its plans are sold, not this connection's own name."""
    found = remote.BY_KEY.get(str(target.config.get("remote") or ""))
    if found is not None:
        return found.name
    kind = vendor.VENDORS.get(str(target.config.get("vendor") or ""))
    return kind.name if kind is not None else target.name


def _plan_limit(target: Target) -> PlanLimitError:
    found = remote.BY_KEY.get(str(target.config.get("remote") or ""))
    note = found.plan_note if found is not None else ""
    return PlanLimitError(plan_limits.message(_service_name(target), note))


async def _invoke(fn: Callable[..., Any], target: Target, args: dict[str, Any], tool: str) -> JSON:
    try:
        return await fn(target, **args)
    except PlanLimitError:
        raise
    except ToolError as error:
        said = scrub(str(error))
        if plan_limits.found(said):
            raise _plan_limit(target) from None
        raise ToolError(said) from None
    except Exception:
        logger.exception("tool %s failed unexpectedly", tool)  # records are scrubbed
        raise ToolError(
            f"'{tool}' failed unexpectedly. Try again; if it keeps failing, the user can report "
            "a problem from Ringkeeper's Help page."
        ) from None


def runs_without_asking(config: JSON, tool: str) -> bool:
    """The owner let this write run without asking on this connection (a Google
    account's per-tool setting, `write_rules`). It's still audited."""
    rules = cast(dict[str, str], config.get("write_rules") or {})
    return rules.get(tool) == "run"


def unauthenticated(
    service: InstanceType | None, reason: str, caller: Caller | None = None
) -> None:
    """Audit a request refused at the token check (service None: the architect endpoint).

    `caller` is set only for an authentic but revoked token: then we know who it was.
    """
    who = caller or Caller(None, None, None)
    if service is not None:
        _record(ToolCall(who, service, "", None), AuditOutcome.REFUSED, reason=reason)
        return
    with session_scope() as session:
        session.add(
            AuditEvent(
                project=who.project,
                session_id=who.session_id,
                token_id=who.token_id,
                tool="architect",
                outcome=AuditOutcome.REFUSED,
                reason=reason,
            )
        )


def bound_instances(caller: Caller, client: str | None = None) -> list[dict[str, Any]]:
    """The calling project's own instances, for the list_instances tool. No secrets. `client`:
    the client or project the call names (services.passes.for_call)."""
    if client:
        from ringkeeper.services import passes  # noqa: PLC0415 (passes reaches projects)

        with session_scope() as session:
            caller = passes.for_call(session, caller, client)
    if caller.project is None:
        raise no_project(caller)
    with session_scope() as session:
        project = session.scalars(
            select(Project).where(Project.name == caller.project)
        ).one_or_none()
        if project is None:
            raise RefusalError(
                f"project '{caller.project}' from the worker token no longer exists",
                "token project does not exist",
            )
        agent = agents.for_worker_session(session, caller.session_id)
        return [
            {
                "name": b.instance.name,
                "type": agent_name(b.instance.type),
                "env": b.instance.env.value,
                "is_default": b.is_default,
                "allowed_tools": list(b.allowed_tools) or "all",
            }
            # Never run these: asking for one of them is refused, whatever is approved.
            | ({"never": list(b.instance.never)} if b.instance.never else {})
            # A Google account says which one it is ("send from the info@ mailbox").
            | ({"account": b.instance.config["email"]} if b.instance.config.get("email") else {})
            for b in sorted(_usable(project), key=lambda b: (b.instance.type, b.instance.name))
            # An agent sees only its own connections.
            if agent is None or b.instance.name in agent.connections
        ]


def usable_tools(caller: Caller, adapter: Adapter) -> set[str] | None:
    """The tools the calling project's connections of this kind can use: those their links
    allow, and their accounts were given access for. None lists them all (no project, or no
    connection of this kind: a call is refused anyway, and says why). A pass for every client
    sees them all: each call may name another client's project, and is checked as that one's."""
    if caller.project is None or caller.every_client:
        return None
    with session_scope() as session:
        project = session.scalars(
            select(Project).where(Project.name == caller.project)
        ).one_or_none()
        if project is None:
            return None
        agent = agents.for_worker_session(session, caller.session_id)
        links = [
            (list(b.allowed_tools or []), dict(b.instance.config or {}), list(b.instance.never))
            for b in _usable(project)
            if b.instance_type == adapter.service
            and (agent is None or b.instance.name in agent.connections)
        ]
    if not links:
        return None
    return {
        spec.name
        for allowed, config, never in links
        for spec in adapter.tools
        if (not allowed or spec.name in allowed)
        and not never_list.blocked(never, spec.name)
        and (adapter.offers is None or adapter.offers(config, spec.name))
    }


def token_revoked(jti: str) -> bool:
    with session_scope() as session:
        return revocations.is_revoked(session, jti)


async def _refuse_what_cant_be_kept(call: ToolCall) -> None:
    """Before anything can keep the arguments: a held call keeps them as they are. The audit
    row keeps them masked."""
    if what := sensitive.find(call.args):
        reason = f"the arguments contain {what}"
        said = (
            f"The arguments contain {what}, and Ringkeeper never handles those. Nothing was "
            "sent. Use the service's own hosted page for this, or a token or ID it issued."
        )
    elif signed_links.found(call.args):
        reason = "the arguments contain a signed link"
        said = (
            "The arguments contain a signed link, which works for whoever holds it, so Ringkeeper "
            "doesn't keep or pass one on. Nothing was sent. Use the service's own ID for it."
        )
    else:
        return
    await anyio.to_thread.run_sync(partial(_record, call, AuditOutcome.REFUSED, reason=reason))
    raise RefusalError(said, reason)


async def _screened(call: ToolCall, spec: ToolSpec, target: Target, is_write: bool) -> ToolCall:
    """The call as the tool's own screen leaves it; refused in a routine's dry run if it
    would change something, and for a client set to Look only."""
    if is_write and call.tool != undo.REVERT_TOOL:
        await _refuse_for_look_only(call)
    if spec.screen is not None:
        try:
            screened = await anyio.to_thread.run_sync(spec.screen, target, call.args)
        except ToolError as error:
            said = scrub(str(error))
            await anyio.to_thread.run_sync(
                partial(_record, call, AuditOutcome.REFUSED, reason=said)
            )
            raise RefusalError(said, said) from None
        call = replace(call, args=screened)
    if is_write or _saves_a_copy(call, spec):
        await _refuse_in_a_dry_run(call, target)
    return call


def _which(call: ToolCall) -> str:
    """What was really called: a connection's own tool, behind the general one."""
    return str(call.args.get("tool") or call.args.get("operation") or call.tool)


def _saves_a_copy(call: ToolCall, spec: ToolSpec) -> bool:
    """A read that saves a file in the project (save_attachment, microsoft.save_file)."""
    named = _which(call).rsplit(".", 1)[-1]
    return (
        spec.logged is not None
        and call.service is not InstanceType.MCP
        and (named.startswith("save_"))
    )


async def _refuse_for_look_only(call: ToolCall) -> None:
    """A client set to Look only has nothing changed for it, by anyone."""
    from ringkeeper.services import clients  # noqa: PLC0415 (clients reaches projects)

    whose = await _db(partial(clients.look_only, project=call.caller.project))
    if whose is None:
        return
    reason = f"{whose} is set to Look only"
    await anyio.to_thread.run_sync(partial(_record, call, AuditOutcome.REFUSED, reason=reason))
    raise RefusalError(
        f"{whose} is set to Look only in Ringkeeper, so nothing was changed. Reading works. If "
        "this change is wanted, the user turns Look only off on the client's Settings tab.",
        reason,
    )


async def _note_refused(call: ToolCall, name: str, message: str) -> None:
    await anyio.to_thread.run_sync(
        plan_notes.note_task, call.caller.session_id, f"{name}/{_which(call)}", message
    )


async def _run(call: ToolCall, spec: ToolSpec, target: Target) -> JSON:
    """Run it, keeping what its plan said: a plan refusal is noted on the connection and the
    task, and something that worked isn't remembered as refused."""
    try:
        result = await _invoke(spec.handler, target, call.args, call.tool)
    except PlanLimitError as limit:
        await anyio.to_thread.run_sync(plan_notes.note, target.name, _which(call), limit.shown)
        await _note_refused(call, target.name, limit.shown)
        raise
    if _which(call) in cast(JSON, target.config.get(plan_notes.KEY) or {}).get("tools", []):
        await anyio.to_thread.run_sync(plan_notes.clear, target.name, _which(call))
    return result


async def _run_unheld(call: ToolCall, spec: ToolSpec, target: Target, auth: Authorized) -> JSON:
    """A read, or a change that runs without asking, which Activity still lists."""
    try:
        result = await _run(call, spec, target)
    except PlanLimitError as limit:
        await anyio.to_thread.run_sync(
            partial(_record, call, AuditOutcome.FAILED, reason=limit.shown)
        )
        raise
    # A picture goes to the agent as an image: never scrubbed as text, split into parts, or
    # kept in the audit log, which says what was shown instead (name, page, size, type).
    image = result.pop(IMAGE) if isinstance(result.get(IMAGE), Image) else None
    if spec.logged is not None and spec.logged(target, call.args):
        await anyio.to_thread.run_sync(
            partial(_record, call, AuditOutcome.EXECUTED, result=scrub_obj(result))
        )
    if call.service is InstanceType.MCP and call.tool == "list_tools":
        # The server's hints decide later calls without starting it first.
        await anyio.to_thread.run_sync(mcp_tools.remember, auth.instance, result)
        result = _limit_listing(result, auth)
        # What the agent reads: a line per tool, or the one it asked for with its arguments.
        result = mcp.shown(result, call.args.get("words"), call.args.get("tool"))
    shown = continuations.fit(call.caller, scrub_obj(result), spec.rows, list(call.fields))
    return shown if image is None else shown | {IMAGE: image}


async def _browser_runs_here(call: ToolCall, config: JSON) -> bool:
    """The browser's forms, sends and downloads wait in a client's project, not your own;
    code and its saved logins wait everywhere (ringkeeper.browser)."""
    if not browser.is_browser(config) or browser.asks_everywhere(str(call.args.get("tool") or "")):
        return False
    return await _db(partial(clients.owns_project, project=call.caller.project))


async def _refuse_in_a_dry_run(call: ToolCall, target: Target) -> None:
    """A routine's dry run changes nothing: a change is refused, saying what it would have
    done, so the run carries on and reports it (services.dry_run)."""
    if not await _db(partial(dry_run.session_is_dry, session_id=call.caller.session_id)):
        return
    would = dry_run.would_have(_which(call), target.name, call.args)
    reason = f"dry run: {would}"
    await anyio.to_thread.run_sync(partial(_record, call, AuditOutcome.REFUSED, reason=reason))
    raise RefusalError(
        f"Dry run, so nothing was changed: it {would}. Carry on as if it had worked, and list "
        "it in what you would have done.",
        reason,
    )


async def run_call(call: ToolCall, vault: Vault) -> JSON:
    """Run one gateway tool call through every check. Returns a scrubbed result. A call that
    names its client or project runs for that project, and its result says so when that isn't
    the one chosen in the app."""
    if call.client:
        call = await anyio.to_thread.run_sync(_named_or_refuse, call)
    call_source.note_project(call.caller.project)  # whose client the result says it is
    result = await _run_checked(call, vault)
    if call.caller.named:
        from ringkeeper.services import passes  # noqa: PLC0415 (passes reaches projects)

        note = await _db(partial(passes.ran_for, caller=call.caller))
        if note:
            result = {"ran_for": note, **result}
    return result


@dataclass(frozen=True)
class _Checked:
    """A call past every check that comes before deciding whether it's held: the call as its
    tool's screen leaves it, its spec, its target and authorization, and whether it writes."""

    call: ToolCall
    spec: ToolSpec
    target: Target
    auth: Authorized
    is_write: bool


async def _checked(call: ToolCall, vault: Vault) -> _Checked:
    """Every check a call goes through before it's run or held: the link, the never list,
    the link's scope, what can't be kept, its plan, the tool's own screen, Look only, a dry
    run, and secrets in its arguments. Raises on the first that fails. An edited approval
    goes through all of it again (`edit_held`)."""
    adapter = ADAPTERS[call.service]
    spec = adapter.tool(call.tool)
    auth = await anyio.to_thread.run_sync(_authorize_or_refuse, call, spec)
    call_source.note_connection(auth.instance)
    call = replace(call, instance=auth.instance)
    try:
        call = replace(call, args=narrowed(call, spec, auth))
    except RefusalError as refusal:
        await anyio.to_thread.run_sync(
            partial(_record, call, AuditOutcome.REFUSED, reason=refusal.reason)
        )
        raise
    is_write = spec.kind is ToolKind.WRITE

    await _refuse_what_cant_be_kept(call)

    if said := plan_notes.blocked(auth.config, _which(call)):
        # Just refused for its plan: asking again can't help, and shouldn't wait for approval.
        await _note_refused(call, auth.instance, said)
        raise PlanLimitError(said)

    try:
        target = _target(vault, adapter, auth, call.caller.project)
    except ToolError as error:
        if is_write:
            await anyio.to_thread.run_sync(
                partial(_record, call, AuditOutcome.FAILED, reason=str(error))
            )
        raise

    if spec.classify is not None:
        is_write = spec.classify(target, call.args) is ToolKind.WRITE

    call = await _screened(call, spec, target, is_write)

    if scrub_obj(call.args) != call.args:
        # Held decisions keep args verbatim, so a secret must never get in there.
        reason = "arguments contain a secret value"
        await anyio.to_thread.run_sync(partial(_record, call, AuditOutcome.REFUSED, reason=reason))
        raise RefusalError(
            "the arguments contain a secret value from the vault; refusing the call", reason
        )
    return _Checked(call, spec, target, auth, is_write)


async def _run_checked(call: ToolCall, vault: Vault) -> JSON:
    checked = await _checked(call, vault)
    call, spec, target, auth, is_write = (
        checked.call,
        checked.spec,
        checked.target,
        checked.auth,
        checked.is_write,
    )

    if not is_write:
        if _saves_a_copy(call, spec) and await _db(
            partial(setup_check.session_from_check, session_id=call.caller.session_id)
        ):
            reason = "Check my setup changes nothing, so no copy is saved"
            await anyio.to_thread.run_sync(
                partial(_record, call, AuditOutcome.REFUSED, reason=reason)
            )
            raise RefusalError(f"{reason}: read or view the file instead.", reason)
        return await _run_unheld(call, spec, target, auth)

    if await _db(partial(setup_check.session_from_check, session_id=call.caller.session_id)):
        return await _hold(call, spec, target)  # Check my setup changes nothing: the user decides

    hold = spec.hold_for(call.args)
    held = (
        hold is Hold.ALWAYS
        or (hold is Hold.DRAFT and holds_drafts(auth.config))
        or (hold is Hold.PROD and auth.env is Env.PROD and not auth.preapproved)
    ) and not await _browser_runs_here(call, auth.config)
    trusted = False
    # A call that needs the name typed always asks: `trusts` refuses it too.
    if held and (spec.typed is not None or not runs_without_asking(auth.config, call.tool)):
        trusted = await _db(
            partial(
                trusts.allows, project=call.caller.project or "", instance=target.name,
                service=call.service, tool=call.tool, args=call.args,
            )
        )  # fmt: skip
        if not trusted:
            return await _hold(call, spec, target)

    pending = await _keep(call, spec, target)
    try:
        result = await _run(call, spec, target)
    except ToolError as error:
        await anyio.to_thread.run_sync(
            partial(_record, call, AuditOutcome.FAILED, reason=str(error))
        )
        raise
    why = {"reason": "trusted for an hour"} if trusted else {}
    shown = continuations.fit(call.caller, scrub_obj(result), spec.rows, list(call.fields))
    await anyio.to_thread.run_sync(
        partial(_record, call, AuditOutcome.EXECUTED, result=shown, **why)
    )
    await _kept(pending, target, call, result)
    return shown


async def _keep(call: ToolCall, spec: ToolSpec, target: Target) -> undo.Pending | None:
    """Before a write runs: what it will change, kept for undo. Never stops the write."""
    if spec.kind is not ToolKind.WRITE or call.tool == undo.REVERT_TOOL:
        return None
    try:
        task_id = await _db(partial(undo.task_of, session_id=call.caller.session_id))
        return await undo.prepare(task_id, call, spec, target)
    except Exception:
        logger.exception("couldn't keep %s for undo", call.tool)
        return None


async def _kept(pending: undo.Pending | None, target: Target, call: ToolCall, result: JSON) -> None:
    if pending is None:
        return
    try:
        await undo.finish(pending, target, call, result)
    except Exception:
        logger.exception("couldn't keep %s for undo", call.tool)


async def _hold(
    call: ToolCall, spec: ToolSpec, target: Target, *, replaces: str | None = None,
    edited: list[str] | None = None,
) -> JSON:  # fmt: skip
    precondition: JSON | None = None
    if spec.precondition is not None:
        try:
            precondition = await _invoke(spec.precondition, target, call.args, call.tool)
        except ToolError as error:
            await anyio.to_thread.run_sync(
                partial(_record, call, AuditOutcome.FAILED, reason=f"precondition: {error}")
            )
            raise

    can_undo: JSON | None = None
    if call.tool != undo.REVERT_TOOL:
        try:
            can_undo = await undo.check(call.service, spec, target, call.args)
        except Exception:
            logger.exception("couldn't check whether %s can be undone", call.tool)

    names: JSON = {}
    if spec.names is not None:
        try:
            names = await spec.names(target, call.args)
        except Exception as error:  # the card shows the IDs instead
            logger.warning("couldn't name what %s changes: %s", call.tool, type(error).__name__)

    def hold(session: Session) -> tuple[str, str, str, dict[str, str]]:
        before = _replaced(session, replaces) if replaces else None
        decision = decisions.hold(session, call, target.name, precondition=precondition)
        if before is not None:  # the owner's edit of a held call: this one takes its place
            decision.payload = {
                **(decision.payload or {}), "edited_from": str(before.id), "edited": edited or [],
            }  # fmt: skip
            before.payload = {**(before.payload or {}), "replaced_by": str(decision.id)}
        if can_undo is not None:
            decision.payload = {**(decision.payload or {}), "undo": can_undo}
        if names:
            decision.payload = {**(decision.payload or {}), "names": scrub_obj(names)}
        audit.record(session, call, AuditOutcome.HELD, decision_id=decision.id)
        # An app using a pass has no Ringkeeper window of its own: say where to decide.
        where = (
            passes.approval_link(session, get_settings())
            if passes.is_pass_session(call.caller.session_id)
            else {}
        )
        return str(decision.id), decision.expires_at.isoformat(), holds.label(decision), where

    decision_id, expires_at, label, where = await _db(hold)
    return {
        "status": "held_for_approval",
        "decision_id": decision_id,
        "expires_at": expires_at,
        "message": (
            HELD_FOR_AN_APP if passes.is_pass_session(call.caller.session_id) else HELD_MESSAGE
        ).format(label=label),
        **where,
    }


# What the agent reads. The user already sees the held call in Approvals, so the
# agent mustn't ask about it (one action would show up twice) or retry it.
HELD_MESSAGE = (
    "Held: {label} waits for the user's approval in Ringkeeper. They already see it, "
    "so don't ask them about it and don't call it again. Finish anything that doesn't "
    "depend on it, then end your turn with a one-line note of what's waiting. You'll be "
    "resumed with the result once they decide."
)

# What an app using a pass reads: no task will be resumed for it, so it asks.
HELD_FOR_AN_APP = (
    "Held: {label} waits for the user's approval in Ringkeeper. Don't call it again, even "
    "written differently. Tell them it's waiting, give them the `open` link and what to "
    "click (`how`), and use check_approval with this decision_id to see what became of it."
)


# --- Editing a held call ---

# What the owner may change on an approval card: the words a call sends or saves, never who
# it goes to, what it acts on, or which tool or connection does it.
EDITABLE = frozenset({
    "body", "text", "message", "subject", "content", "html", "html_body", "text_body",
    "description", "caption", "comment", "note", "notes", "title", "summary", "markdown",
    "reply", "plain_text", "body_text", "body_html",
})  # fmt: skip
EDIT_MOST = 100_000
EDIT_DEPTH = 4


def editable_fields(args: JSON) -> list[dict[str, str]]:
    """The text an approval card can edit: each a dotted path and its words. Only text that's
    already there, under a name in EDITABLE, in objects (not lists), a few levels deep."""
    found: list[dict[str, str]] = []

    def walk(value: JSON, path: list[str]) -> None:
        if len(path) >= EDIT_DEPTH:
            return
        for key, inner in value.items():
            if isinstance(inner, dict):
                walk(cast(JSON, inner), [*path, key])
            elif isinstance(inner, str) and key.lower() in EDITABLE and len(inner) <= EDIT_MOST:
                found.append({"path": ".".join([*path, key]), "value": inner})

    walk(args, [])
    return found


def _with_edits(args: JSON, edits: dict[str, str]) -> JSON:
    allowed = {f["path"] for f in editable_fields(args)}
    unknown = sorted(set(edits) - allowed)
    if unknown:
        raise RuleViolationError(
            f"Only the text can be edited here, not {', '.join(unknown)}. Ask the agent instead."
        )
    changed = deepcopy(args)
    for path, text in edits.items():
        if not isinstance(text, str) or len(text) > EDIT_MOST:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise RuleViolationError("That text is too long.")
        *parents, last = path.split(".")
        place = changed
        for part in parents:
            place = cast(JSON, place[part])
        place[last] = text
    if changed == args:
        raise RuleViolationError("Nothing changed, so there's nothing new to approve.")
    return changed


def _replaced(session: Session, ident: str) -> Decision:
    """The held call an edit replaces: still waiting, and not answered yet. It's closed as
    replaced, so its task waits for the edited one instead (services.holds)."""
    old = decisions.get_decision(session, ident, lock=True)
    if old.status is not DecisionStatus.PENDING or old.answer:
        raise RuleViolationError("This was decided already, so it can't be edited.")
    old.status = DecisionStatus.DENIED
    old.decided_at = datetime.now(UTC)
    old.decided_by = "owner"
    old.reason = REPLACED
    return old


REPLACED = "Replaced by the version you edited"


async def edit_held(ident: str, edits: dict[str, str], vault: Vault) -> str:
    """The owner's edit of a held call's text. The edited call is a new held call, with its
    own hash, after every check a call goes through (`_checked`), and it always waits for
    approval: no trust for an hour, no running without asking. The one it replaces closes."""

    def load(session: Session) -> ToolCall:
        decision = decisions.get_decision(session, ident)
        if decision.status is not DecisionStatus.PENDING or decision.answer:
            raise RuleViolationError("This was decided already, so it can't be edited.")
        if decision.tool == undo.REVERT_TOOL or (decision.payload or {}).get("revert"):
            raise RuleViolationError("An undo can't be edited.")
        return decisions.held_call(decision)

    call = await _db(load)
    call = replace(call, args=_with_edits(call.args, edits))
    checked = await _checked(call, vault)
    held = await _hold(
        checked.call, checked.spec, checked.target, replaces=ident, edited=sorted(edits)
    )
    return str(held["decision_id"])  # the edited one, waiting for approval


# --- Approval ---


def _finish(decision_id: str, call: ToolCall, outcome: AuditOutcome, **fields: Any) -> Decision:
    error = fields.get("reason") if outcome is not AuditOutcome.EXECUTED else None
    with session_scope() as session:
        decision = decisions.get_decision(session, decision_id, lock=True)
        decisions.finish(session, decision, result=fields.get("result"), error=error)
        audit.record(session, call, outcome, decision_id=decision.id, **fields)
        return decision


async def approve(
    ident: str, *, by: str | None = None, vault: Vault, confirm: str | None = None
) -> Decision:
    """Claim a pending decision, re-check it against today's registry, then run it."""

    def claim(session: Session) -> tuple[str, ToolCall, JSON | None]:
        decisions.expire_stale(session)
        session.commit()
        decision = decisions.claim_for_approval(session, ident, by, confirm=confirm)
        return str(decision.id), decisions.held_call(decision), decision.precondition

    decision_id, call, stored_precondition = await _db(claim)
    finish = partial(_finish, decision_id, call)
    spec = undo.spec_for(call.service, call.tool)

    def recheck(session: Session) -> Authorized | RefusalError:
        try:
            return authorize(session, call, spec)
        except RefusalError as refusal:
            return refusal

    auth = await _db(recheck)
    if not isinstance(auth, RefusalError) and call.tool != undo.REVERT_TOOL:
        try:  # the link's scope as it is now
            narrowed(call, spec, auth)
        except RefusalError as refusal:
            auth = refusal
    if isinstance(auth, RefusalError):
        reason = f"no longer allowed: {auth.reason}"
        return await anyio.to_thread.run_sync(partial(finish, AuditOutcome.REFUSED, reason=reason))

    try:
        target = _target(vault, ADAPTERS[call.service], auth, call.caller.project)
        if spec.precondition is not None and stored_precondition is not None:
            current = await _invoke(spec.precondition, target, call.args, call.tool)
            if current != stored_precondition:
                reason = (
                    "Not reverted: something changed it since you asked to revert. Revert "
                    "again to put back the old values over what's there now."
                    if call.tool == undo.REVERT_TOOL
                    else f"stale: the target changed since the write was held "
                    f"({stored_precondition} -> {current}); ask the agent to redo the change"
                )
                return await anyio.to_thread.run_sync(
                    partial(finish, AuditOutcome.REFUSED, reason=reason)
                )
        pending = await _keep(call, spec, target)
        result = await _run(call, spec, target)
    except ToolError as error:
        return await anyio.to_thread.run_sync(
            partial(finish, AuditOutcome.FAILED, reason=str(error))
        )
    await _kept(pending, target, call, result)
    shown = continuations.fit(call.caller, scrub_obj(result), spec.rows, list(call.fields))
    return await anyio.to_thread.run_sync(partial(finish, AuditOutcome.EXECUTED, result=shown))


async def request_revert(change_id: str, vault: Vault) -> Decision:
    """Revert a kept change: a held action of its own, with what it puts back. Raises
    RuleViolationError when it can't be reverted now."""
    change = undo.find(change_id)
    call = undo.revert_call(change)

    def check(session: Session) -> Authorized:
        undo.check_revertible(session, change)
        try:
            return authorize(session, call, undo.REVERT_SPEC)
        except RefusalError as refusal:
            raise RuleViolationError(
                f"It can't be reverted now: {refusal}. Link the connection to the project "
                "again, then revert."
            ) from None

    auth = await _db(check)
    # How things are now, to refuse the revert if they change before it's approved. A
    # server's api may not reach the connection (the gateway does): then no check.
    now: JSON | None = None
    try:
        target = _target(vault, ADAPTERS[call.service], auth, call.caller.project)
        now = await undo.undoer(change).current(target, change.kept or {})
    except ToolError:
        logger.warning("couldn't read the current state of change %s", change.id)

    def hold(session: Session) -> Decision:
        decision = decisions.hold(session, call, change.instance, precondition=now)
        decision.payload = {
            **(decision.payload or {}),
            "revert": change.restores, "what": change.what,
            "changed_since": None if now is None else now != change.after,
        }  # fmt: skip
        audit.record(session, call, AuditOutcome.HELD, decision_id=decision.id)
        session.flush()
        return decision

    decision = await _db(hold)
    undo.mark(change, revert_decision=str(decision.id))
    return decision


def deny(ident: str, *, by: str | None = None, reason: str | None = None) -> Decision:
    with session_scope() as session:
        decisions.expire_stale(session)
        session.commit()
        return decisions.deny(session, ident, by=by, reason=reason)
