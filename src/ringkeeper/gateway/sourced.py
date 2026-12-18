"""Every tool result says where it came from, in its MCP `_meta` (services.call_source): the
answer, a refusal, an error, Google's throttling. The outermost middleware, so nothing a tool
or another middleware says leaves without it. An error is returned as an error result
(isError), with the same words it had."""

import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import anyio
import mcp.types as mt
from fastmcp.exceptions import FastMCPError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult

from ringkeeper.calls import Caller
from ringkeeper.models import InstanceType
from ringkeeper.scrub import scrub
from ringkeeper.services import call_source

log = logging.getLogger(__name__)


class SourceTagged(Middleware):
    """`service`: this server's (None: the pass server, whose tools reach no one service)."""

    def __init__(self, service: InstanceType | None, caller: Callable[[], Caller]) -> None:
        self.service = service
        self.caller = caller

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        message = context.message
        arguments: dict[str, Any] = dict(message.arguments or {})
        source = call_source.start(self.service, message.name, arguments)
        with suppress(RuntimeError):  # no request: a test calling the server in memory
            caller = self.caller()
            call_source.note_caller(caller.project, caller.session_id)
        try:
            result = await call_next(context)
        except FastMCPError as error:  # a refusal or a tool's own error: its words, as they were
            result = _error(str(error))
        except Exception:
            log.exception("tool %s failed", message.name)
            result = _error(f"Error calling tool {message.name!r}")
        await anyio.to_thread.run_sync(call_source.finish, source)
        return ToolResult(
            content=result.content,
            structured_content=result.structured_content,
            meta={**(result.meta or {}), **source.meta()},
            is_error=result.is_error,
        )


def _error(text: str) -> ToolResult:
    return ToolResult(content=[mt.TextContent(type="text", text=scrub(text))], is_error=True)
