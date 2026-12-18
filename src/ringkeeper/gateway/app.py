"""The MCP gateway: one Streamable HTTP endpoint per service type.

    /mcp/supabase   /mcp/n8n   (one per registered adapter)
    /health

Every request must carry `Authorization: Bearer <worker token>`. The token is
verified on every request (the endpoints are stateless), so an expired token
stops working mid-session. Everything about the caller comes from the token;
the tool call then goes through `services.calls.run_call`.
"""

import base64
import inspect
import json
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any, get_type_hints

import anyio
import anyio.to_thread
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError as McpToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.http import StarletteWithLifespan
from fastmcp.tools.base import ToolResult
from fastmcp.tools.function_tool import FunctionTool
from mcp_types import ImageContent, TextContent, ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from ringkeeper import __version__
from ringkeeper.adapters import ADAPTERS, agent_name
from ringkeeper.adapters.base import IMAGE, Adapter, Image, ToolError, ToolKind, ToolSpec
from ringkeeper.adapters.paging import PAGE_CHARS, Offset, PageLimit
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RingkeeperError
from ringkeeper.gateway import model_proxy
from ringkeeper.gateway.approvals import approval_loop
from ringkeeper.gateway.architect import build_architect_server
from ringkeeper.gateway.arguments import CheckedArguments
from ringkeeper.gateway.listing import ListedTools, lean
from ringkeeper.gateway.memory import build_memory_server
from ringkeeper.gateway.pass_server import build_pass_server
from ringkeeper.gateway.sourced import SourceTagged
from ringkeeper.keys import load_master_key
from ringkeeper.models import InstanceType
from ringkeeper.scrub import install_log_scrubbing, scrub
from ringkeeper.services import continuations, passes
from ringkeeper.services.calls import (
    bound_instances,
    run_call,
    token_revoked,
    unauthenticated,
)
from ringkeeper.tokens import TokenError, TokenRole, verify_token
from ringkeeper.vault import Vault, get_vault

CALLER_KEY = "ringkeeper_caller"

InstanceArg = Annotated[
    str | None, Field(description="The connection to use; reads may leave it out for the default.")
]
# After every write's own help. The result says more when a call is held, and so do the
# worker's instructions: this only needs to say it may happen.
WRITE_NOTE = "[write] Name the instance. It may wait for the user's approval."


def _pass_caller(token: str, chosen: str | None) -> Caller:
    with session_scope() as session:
        return passes.verify(session, token, chosen)


class WorkerTokenAuth:
    """ASGI middleware: verify the bearer worker token, or answer 401 with the reason."""

    def __init__(
        self,
        app: ASGIApp,
        service: InstanceType | None,
        role: TokenRole = TokenRole.WORKER,
    ) -> None:
        self.app = app
        self.service = service  # None: the architect endpoint
        self.role = role

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scheme, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            reason = "a bearer worker token is required (Authorization: Bearer <token>)"
        elif passes.is_pass_token(token.strip()):
            reason = await self._pass(token.strip(), scope, receive, send)
            if reason is None:
                return
        else:
            try:
                claims = await anyio.to_thread.run_sync(verify_token, token.strip())
            except TokenError as error:
                reason = str(error)
            else:
                caller = Caller(claims.project, claims.session_id, claims.token_id)
                reason = None
                if claims.role is not self.role:
                    reason = (
                        "this endpoint needs an architect token"
                        if self.role is TokenRole.ARCHITECT
                        else "a model token can only reach the model"
                        if claims.role is TokenRole.MODEL
                        else "an architect token can only use /mcp/architect"
                    )
                elif await anyio.to_thread.run_sync(token_revoked, claims.token_id):
                    reason = "worker token has been revoked"
                if reason is not None:
                    await anyio.to_thread.run_sync(unauthenticated, self.service, reason, caller)
                    await self._refuse(reason, scope, receive, send)
                    return
                scope.setdefault("state", {})[CALLER_KEY] = caller
                await self.app(scope, receive, send)
                return
        await anyio.to_thread.run_sync(unauthenticated, self.service, reason)
        await self._refuse(reason, scope, receive, send)

    async def _pass(self, token: str, scope: Scope, receive: Receive, send: Send) -> str | None:
        """Serve a pass's request, or say why it can't be. A pass reaches what a task's
        worker does, and nothing else."""
        if self.role is not TokenRole.WORKER:
            return "a pass can't use this endpoint"
        chosen = Headers(scope=scope).get(passes.PROJECT_HEADER) or None
        try:
            caller = await anyio.to_thread.run_sync(_pass_caller, token, chosen)
        except passes.PassError as error:
            return str(error)
        # A pass for every client with no client chosen goes on with no project: its tools
        # are listed, and each call says to choose one first (services.calls.no_project).
        scope.setdefault("state", {})[CALLER_KEY] = caller
        await self.app(scope, receive, send)
        return None

    async def _refuse(self, reason: str, scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse(
            {"error": "invalid_token", "error_description": reason},
            status_code=401,
            headers={
                "WWW-Authenticate": f'Bearer error="invalid_token", error_description="{reason}"'
            },
        )
        await response(scope, receive, send)


RowFields = Annotated[
    list[str] | None,
    Field(
        description="Only these fields of each row (its id comes too): ask for the ones you "
        "need, not every column.",
        max_length=50,
    ),
]
Where = Annotated[
    dict[str, str] | None,
    Field(
        description='Only the rows whose field equals or contains a value, any case: {"field": '
        '"Status", "equals": "Open"} or {"field": "Notes", "contains": "urgent"}.'
    ),
]


ClientArg = Annotated[
    str | None,
    Field(
        description="Only with a connection for every client: the client (its name) or project "
        "this call is for. It runs for that one, and the client chosen with "
        "ringkeeper_use_client stays as it is. Leave it out to use the chosen one.",
        max_length=200,
    ),
]


def current_caller() -> Caller:
    state: dict[str, Any] = get_http_request().scope.get("state", {})
    caller = state.get(CALLER_KEY)
    return caller if isinstance(caller, Caller) else Caller(None, None, None)


def _agent_description(spec: ToolSpec) -> str:
    """A tool's help as one paragraph: a docstring's line breaks and indents only cost tokens."""
    said = " ".join(spec.description.split())
    return said if spec.kind is ToolKind.READ else f"{said} {WRITE_NOTE}"


def _answer(result: dict[str, Any]) -> dict[str, Any] | ToolResult:
    """A picture in the result goes as MCP image content, beside the rest as text."""
    image = result.pop(IMAGE, None)
    if not isinstance(image, Image):
        return result
    shown = ImageContent(
        type="image", data=base64.b64encode(image.data).decode("ascii"), mime_type=image.mime
    )
    text = TextContent(type="text", text=json.dumps(result, ensure_ascii=False, default=str))
    return ToolResult(content=[text, shown])


def make_tool(service: InstanceType, spec: ToolSpec, vault: Vault) -> Callable[..., Awaitable[Any]]:
    """Wrap an adapter handler as an MCP tool: drop `target`, add `instance`."""
    hints = get_type_hints(spec.handler, include_extras=True)
    handler_params = list(inspect.signature(spec.handler).parameters.values())[1:]
    params = [
        p.replace(kind=inspect.Parameter.KEYWORD_ONLY, annotation=hints[p.name])
        for p in handler_params
    ]
    params.append(
        inspect.Parameter(
            "instance", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=InstanceArg
        )
    )
    named = "client" not in hints  # a tool's own `client` argument stays its own
    if named:
        params.append(
            inspect.Parameter(
                "client", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=ClientArg
            )
        )
    shaped = spec.rows is not None and "fields" not in hints
    if shaped:  # a list tool: only the fields asked for (services.rows)
        params.append(
            inspect.Parameter(
                "fields", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=RowFields
            )
        )

    async def tool(**kwargs: Any) -> dict[str, Any] | ToolResult:
        instance = kwargs.pop("instance", None)
        client = (kwargs.pop("client", None) or None) if named else None
        fields = tuple(kwargs.pop("fields", None) or ()) if shaped else ()
        call = ToolCall(current_caller(), service, spec.name, instance, kwargs, fields, client)
        try:
            return _answer(await run_call(call, vault))
        except RingkeeperError as error:
            # Shown to the agent verbatim, so it can relay the refusal.
            raise McpToolError(scrub(str(error))) from None

    tool.__name__ = spec.name
    tool.__doc__ = _agent_description(spec)
    tool.__signature__ = inspect.Signature(params, return_annotation=dict[str, Any])  # pyright: ignore[reportFunctionMemberAccess]
    tool.__annotations__ = {p.name: p.annotation for p in params} | {"return": dict[str, Any]}
    return tool


def build_server(adapter: Adapter, vault: Vault) -> FastMCP:
    name = agent_name(adapter.service)
    what = "databases (Postgres: Supabase, Neon or another)" if name == "database" else name
    server = FastMCP(
        name=f"ringkeeper-{name}",
        version=__version__,
        instructions=(
            f"Ringkeeper gateway for {what}. You can only reach instances bound to "
            "your project. Refusals explain why; relay them rather than retrying."
        ),
        mask_error_details=True,  # unexpected exceptions never reach the agent
    )
    server.add_middleware(SourceTagged(adapter.service, current_caller))  # outermost
    server.add_middleware(CheckedArguments(adapter.tools))
    server.add_middleware(ListedTools(adapter, current_caller))

    async def list_instances(client: ClientArg = None) -> dict[str, Any]:
        """List the instances your project can use, on every service: name, type, env,
        whether it's the default for its type, and the tools allowed on it."""
        try:
            instances = await anyio.to_thread.run_sync(
                bound_instances, current_caller(), client or None
            )
        except RingkeeperError as error:
            raise McpToolError(scrub(str(error))) from None
        return {"instances": instances}

    async def read_more(
        continuation: Annotated[
            str, Field(description="From the result.", min_length=8, max_length=64)
        ],
        offset: Offset = 0,
        limit: PageLimit = PAGE_CHARS,
        fields: RowFields = None,
        where: Where = None,
        page: Annotated[int | None, Field(ge=1, description="A saved list's page, from 1.")] = None,
    ) -> dict[str, Any]:
        """Read on in a long result, for about half an hour. A result that says
        `continuation` is only part of what came back. A saved list (it says how many rows
        were saved) is read a page at a time: fields= gives only those, where= only the rows
        that match (total_rows counts them), page= the next page. Anything else: pass its
        next_offset until it's null."""
        try:
            return continuations.read_more(
                current_caller(), continuation, offset, limit, fields=fields, where=where,
                page=page,
            )  # fmt: skip
        except ToolError as error:
            raise McpToolError(scrub(str(error))) from None

    for extra in (list_instances, read_more):
        server.tool(
            extra,
            name=extra.__name__,
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
        )
    for spec in adapter.tools:
        is_read = spec.kind is ToolKind.READ
        made = FunctionTool.from_function(
            make_tool(adapter.service, spec, vault),
            name=spec.name,
            description=_agent_description(spec),
            annotations=ToolAnnotations(
                read_only_hint=is_read, destructive_hint=not is_read, open_world_hint=True
            ),
            # One that can answer with a picture has no output schema: its answer is content.
            **({"output_schema": None} if spec.shows else {}),
        )
        server.add_tool(made.model_copy(update={"parameters": lean(made.parameters)}))
    return server


async def health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "services": sorted(ADAPTERS)})


def create_app(vault: Vault | None = None) -> Starlette:
    install_log_scrubbing()
    # The gateway never mints a master key: a fresh one would silently orphan the
    # vault and every token. Create it on the host first (any secret/token command).
    load_master_key(get_settings(), create=False)
    vault = vault or get_vault()
    routes: list[Route] = [Route("/health", health), model_proxy.make_route(vault)]
    apps: list[StarletteWithLifespan] = []
    for service, adapter in ADAPTERS.items():
        # /mcp/database, and /mcp/supabase for anything that already uses it.
        names = dict.fromkeys((agent_name(service), service.value))
        for name in names:
            path = f"/mcp/{name}"
            app = build_server(adapter, vault).http_app(
                path=path, stateless_http=True, json_response=True
            )
            apps.append(app)
            # Route (not Mount) keeps the full path: no trailing slash needed.
            routes.append(
                Route(
                    path, endpoint=WorkerTokenAuth(app, service), methods=["GET", "POST", "DELETE"]
                )
            )

    memory_app = build_memory_server(current_caller).http_app(
        path="/mcp/memory", stateless_http=True, json_response=True
    )
    apps.append(memory_app)
    routes.append(
        Route(
            "/mcp/memory",
            endpoint=WorkerTokenAuth(memory_app, None),
            methods=["GET", "POST", "DELETE"],
        )
    )

    # What a pass has besides the connections (a worker token is refused inside).
    pass_app = build_pass_server(current_caller).http_app(
        path="/mcp/ringkeeper", stateless_http=True, json_response=True
    )
    apps.append(pass_app)
    routes.append(
        Route(
            "/mcp/ringkeeper",
            endpoint=WorkerTokenAuth(pass_app, None),
            methods=["GET", "POST", "DELETE"],
        )
    )

    architect_app = build_architect_server(current_caller).http_app(
        path="/mcp/architect", stateless_http=True, json_response=True
    )
    apps.append(architect_app)
    routes.append(
        Route(
            "/mcp/architect",
            endpoint=WorkerTokenAuth(architect_app, None, TokenRole.ARCHITECT),
            methods=["GET", "POST", "DELETE"],
        )
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        # Each FastMCP app has its own session manager; nested lifespans don't run
        # by themselves, so start them all here.
        # The task group goes outside: its cancel scope must close after the
        # session managers' own, or shutting down fails ("cancel scope that
        # isn't the current task's").
        stop = threading.Event()
        async with anyio.create_task_group() as group:
            try:
                async with AsyncExitStack() as stack:
                    for app in apps:
                        await stack.enter_async_context(app.lifespan(app))
                    group.start_soon(approval_loop, vault, get_settings(), stop)
                    yield
            finally:
                stop.set()
                group.cancel_scope.cancel()

    return Starlette(routes=routes, lifespan=lifespan)
