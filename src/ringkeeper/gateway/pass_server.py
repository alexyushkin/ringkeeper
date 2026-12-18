"""/mcp/ringkeeper: what an AI app with a pass has besides the project's connections.

A task is resumed with what happened to its held calls. An app using a pass isn't, so it asks
here. It sees only its own held calls: the decision must be its pass's and its project's.
It can also hand Ringkeeper a request (ask): a task in its project, which it can follow.
"""

import time
from collections.abc import Callable
from typing import Annotated, Any

import anyio.to_thread
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError as McpToolError
from mcp_types import ToolAnnotations
from pydantic import Field
from sqlalchemy import select

from ringkeeper import __version__
from ringkeeper.calls import Caller
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RingkeeperError
from ringkeeper.gateway.arguments import CheckedArguments
from ringkeeper.gateway.sourced import SourceTagged
from ringkeeper.models import Client, Decision, DecisionStatus
from ringkeeper.scrub import scrub
from ringkeeper.services import (
    admin_audit,
    call_source,
    clients,
    decisions,
    holds,
    pass_tasks,
    passes,
    projects,
    titles,
)

RESULT_CHARS = 4000
# An AI app also has connectors of its own, often to the same services. Those reach the user's
# own accounts, not the client's: used for a client's data they read or change the wrong one.
RULE = (
    "Use these tools, and only these, for this client's data. Never use another connector, "
    "integration or built-in tool for it, even one for the same service (an Airtable, Notion, "
    "Google or database connector of your own, say): those reach other accounts, not this "
    "client's, and would read or change the wrong one."
)
NOT_YOURS = "There's no held call with that id for this pass."
SAYS = {
    DecisionStatus.PENDING: "It's still waiting for the user's approval in Ringkeeper.",
    DecisionStatus.APPROVED: "The user approved it, and it's running now.",
    DecisionStatus.EXECUTED: "The user approved it, and it ran.",
    DecisionStatus.FAILED: "The user approved it, but it failed.",
    DecisionStatus.DENIED: "The user said no. Don't try it again.",
    DecisionStatus.EXPIRED: "No one decided in time, so it didn't run.",
}


def approval(caller: Caller, decision_id: str) -> dict[str, Any]:
    if not passes.is_pass_session(caller.session_id):
        raise RingkeeperError("only a pass can check its held calls here")
    with session_scope() as session:  # the first link makes the Open links' key
        try:
            decision = decisions.get_decision(session, decision_id)
        except RingkeeperError:
            raise RingkeeperError(NOT_YOURS) from None
        # A pass for every client may have made it for any client (a call can name its own).
        theirs = caller.every_client or decision.project == caller.project
        if decision.session_id != caller.session_id or not theirs:
            raise RingkeeperError(NOT_YOURS)
        found: dict[str, Any] = {
            "status": decision.status.value,
            "call": holds.label(decision),
            "says": SAYS.get(decision.status, decision.status.value),
        }
        if decision.status is DecisionStatus.PENDING:  # where to decide, again
            found |= passes.approval_link(session, get_settings())
        if decision.status is DecisionStatus.EXECUTED:
            found["result"] = scrub((decision.result or "")[:RESULT_CHARS])
        _sourced(decision)
        if decision.status is DecisionStatus.FAILED:
            found["error"] = scrub(decision.error or "")
        if decision.status is DecisionStatus.DENIED and decision.reason:
            found["reason"] = scrub(decision.reason)
        return found


def _sourced(decision: Decision) -> None:
    """The held call's own connection and product, for this answer's source
    (services.call_source)."""
    args: dict[str, Any] = dict(decision.args or {})
    product, workspace = call_source.product_of(decision.service, decision.tool or "", args)
    source = call_source.current()
    if source is not None:
        source.connection, source.product, source.workspace = decision.instance, product, workspace
        source.project = decision.project or source.project


def whose(caller: Caller, switched: bool = False) -> dict[str, Any]:
    """The client and project a pass is for: the client by its name, and its id. A pass for
    every client that hasn't chosen one gets the list to choose from instead. `switched`: the
    bridge just chose this project, so Activity says so."""
    if not passes.is_pass_session(caller.session_id):
        raise RingkeeperError("only a pass can ask whose connections these are")
    with session_scope() as session:
        owners = projects.owners(session)

        def client(project: str) -> dict[str, str | None]:
            owner = owners.get(project)
            return {
                "client": clients.display(session, owner) if owner else None,
                "client_id": owner,
            }

        if caller.project is None:
            shown = titles.mapping(session)
            every = list(session.scalars(select(Client)))
            switch_first = {c.slug for c in every if not c.use_without_switching}
            archived = {c.slug for c in every if c.archived_at is not None}

            def first(owner: str) -> bool:  # AI apps must switch to this client first
                return clients.key(owner) in switch_first

            listed = [
                {
                    **client(name), "project": name, "project_title": shown.get(name) or name,
                    **({"switch_to_it_first": True} if first(owners[name]) else {}),
                }
                for name in owners
                if clients.key(owners[name]) not in archived
            ]  # fmt: skip
            listed.sort(key=lambda row: (str(row["client"]).casefold(), str(row["project"])))
            return {"every_client": True, "projects": listed, "rule": RULE}
        theirs = client(caller.project)
        if switched:
            name = str(caller.session_id).removeprefix(passes.SESSION)
            admin_audit.record(
                session, "pass.switched",
                f"the pass {name} switched to {theirs['client']}'s {caller.project}",
                by="owner", project=caller.project, session_id=caller.session_id,
            )  # fmt: skip
        return {
            **theirs,
            "project": caller.project,
            "project_title": titles.of(session, caller.project),
            "rule": RULE,
        }


HELP_CHARS = 3000  # of each section returned


def help_sections(question: str) -> list[dict[str, str]]:
    """The guide's best sections for a question (services.help.search): no model."""
    from ringkeeper.services import help as guide  # noqa: PLC0415 (help reaches the router)

    return [
        {"title": s.title, "text": s.text[:HELP_CHARS], "link": s.url}
        for s in guide.search(question, limit=4)
    ]


def chosen(caller: Caller) -> Caller:
    """The caller, once a pass for every client has chosen a project. Raises otherwise."""
    if caller.project is None:
        raise RingkeeperError(passes.CHOOSE_FIRST)
    return caller


def mine(caller: Caller) -> Caller:
    """The caller for looking up what this pass did: a pass for every client needs no project
    chosen, since what it asked for may be any client's."""
    return caller if caller.every_client else chosen(caller)


def for_call(caller: Caller, client: str | None) -> Caller:
    """The caller for a call that may name its client or project (services.passes.for_call)."""
    if not client:
        return chosen(caller)
    with session_scope() as session:
        return chosen(passes.for_call(session, caller, client))


def asked(caller: Caller, request: str) -> tuple[str, float]:
    """The task started, and how long to wait for it."""
    with session_scope() as session:
        task = pass_tasks.start(session, get_settings(), caller, request)
        return str(task.id), pass_tasks.wait_seconds(session, get_settings())


def task_status(caller: Caller, task_id: str) -> dict[str, Any]:
    with session_scope() as session:  # the first link makes the Open links' key
        return pass_tasks.status(session, get_settings(), caller, task_id)


async def ask_and_wait(caller: Caller, request: str, ctx: Context | None = None) -> dict[str, Any]:
    """Start the task and wait for it (Settings > Passes, 50 seconds at most): its result once
    it's done, where to decide once it waits on the user, or that it's still running."""
    task_id, wait = await anyio.to_thread.run_sync(asked, caller, request)
    started = time.monotonic()
    while True:
        found = await anyio.to_thread.run_sync(task_status, caller, task_id)
        waited = time.monotonic() - started
        if found["status"] != "running":
            return found
        if waited >= wait:
            return {**found, "says": pass_tasks.STILL_RUNNING}
        if ctx is not None:  # so the app knows it's still coming
            await ctx.report_progress(waited, wait, "Ringkeeper is on it")
        await anyio.sleep(pass_tasks.CHECK_SECONDS)


def build_pass_server(current_caller: Callable[[], Caller]) -> FastMCP:
    server = FastMCP(
        name="ringkeeper",
        version=__version__,
        instructions=(
            "You're using Ringkeeper projects' connections through a pass; about says "
            f"whose. {RULE} Changes to production are held for the user's approval in "
            "Ringkeeper; check_approval says what became of one. ask hands Ringkeeper a whole "
            "request to do as a task in the project (with a pass for every client, name it in "
            "client); task_status follows it. help answers questions about Ringkeeper itself "
            "from its guide."
        ),
        mask_error_details=True,
    )
    server.add_middleware(SourceTagged(None, current_caller))  # outermost
    server.add_middleware(CheckedArguments())

    async def about(
        switched: Annotated[
            bool, Field(description="Left out: only the bridge sets it, as it switches.")
        ] = False,
    ) -> dict[str, Any]:
        """Whose connections these are: the client and the project this pass is for, and the
        rule for that client's data. A connection for every client that hasn't chosen one
        lists the clients and projects to choose from."""
        try:
            return await anyio.to_thread.run_sync(whose, current_caller(), switched)
        except RingkeeperError as error:
            raise McpToolError(scrub(str(error))) from None

    async def check_approval(
        decision_id: Annotated[
            str, Field(description="The decision_id a held call returned.", max_length=64)
        ],
    ) -> dict[str, Any]:
        """What became of a call that was held for the user's approval: still waiting,
        approved and run (with its result), failed, denied, or expired."""
        try:
            return await anyio.to_thread.run_sync(approval, mine(current_caller()), decision_id)
        except RingkeeperError as error:
            raise McpToolError(scrub(str(error))) from None

    async def ask(
        request: Annotated[
            str,
            Field(
                description="What Ringkeeper should do, in plain words, as the user would type it.",
                min_length=1,
                max_length=20_000,
            ),
        ],
        ctx: Context,
        client: Annotated[
            str | None,
            Field(
                description="Only with a connection for every client: the client or project "
                "the task is for. Left out: the one chosen with ringkeeper_use_client.",
                max_length=200,
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Hand Ringkeeper a request to do as a task in this project, with its usual approvals,
        limits and audit log. Waits up to 50 seconds: returns the result if it's done, the
        approval link if it waits on the user, or the task_id to check later with task_status.
        The user sees the request and the task in Ringkeeper."""
        try:
            caller = await anyio.to_thread.run_sync(for_call, current_caller(), client)
            return await ask_and_wait(caller, request, ctx)
        except RingkeeperError as error:
            raise McpToolError(scrub(str(error))) from None

    async def task_status_tool(
        task_id: Annotated[
            str, Field(description="The task_id ask returned.", min_length=1, max_length=64)
        ],
    ) -> dict[str, Any]:
        """Where a task started with ask stands: running, waiting for the user's approval (with
        the link), asking the user something, done (with its result), or failed."""
        try:
            return await anyio.to_thread.run_sync(task_status, mine(current_caller()), task_id)
        except RingkeeperError as error:
            raise McpToolError(scrub(str(error))) from None

    async def help_tool(
        question: Annotated[
            str,
            Field(
                description="What the user asked about Ringkeeper itself: setting it up, a "
                "connection, a pass, approvals, why something isn't working.",
                min_length=2,
                max_length=500,
            ),
        ],
    ) -> dict[str, Any]:
        """Answers questions about Ringkeeper itself from its own guide (this version's): the
        sections that match, each with its link. Use it instead of guessing how Ringkeeper
        works; it never changes anything."""
        found = await anyio.to_thread.run_sync(help_sections, question)
        if not found:
            return {"sections": [], "says": "The guide has nothing on that. Say so, and suggest "
                    "Help > Ask in Ringkeeper."}  # fmt: skip
        return {"sections": found}

    reads = ToolAnnotations(read_only_hint=True, destructive_hint=False)
    server.tool(about, name="about", annotations=reads)
    server.tool(help_tool, name="help", annotations=reads)
    server.tool(check_approval, name="check_approval", annotations=reads)
    starts = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
    server.tool(ask, name="ask", annotations=starts)
    server.tool(task_status_tool, name="task_status", annotations=reads)
    return server
