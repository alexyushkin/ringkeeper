"""What a tool call is, independent of MCP: who asked, for what, with which args."""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from ringkeeper.models import InstanceType
from ringkeeper.scrub import scrub_obj


@dataclass(frozen=True)
class Caller:
    """Taken only from a verified worker token (all None if the token failed)."""

    project: str | None
    session_id: str | None
    token_id: str | None
    # A pass for every client: `project` is the one chosen in the app (None: none yet).
    every_client: bool = False
    # This call named its own client or project (services.passes.for_call); `chosen` is the
    # project the app had chosen then (None: none).
    named: bool = False
    chosen: str | None = None


@dataclass(frozen=True)
class ToolCall:
    caller: Caller
    service: InstanceType
    tool: str
    instance: str | None
    args: dict[str, Any] = field(default_factory=dict[str, Any])
    # A list tool's `fields`: applied to its answer by the gateway, never sent to the service.
    fields: tuple[str, ...] = ()
    # The client or project this call names (a pass for every client): checked and applied
    # before anything else (services.passes.for_call).
    client: str | None = None


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def args_hash(args: dict[str, Any]) -> str:
    """sha256 over the *redacted* args, so the hash can't be used to guess a secret."""
    return hashlib.sha256(canonical_json(scrub_obj(args)).encode()).hexdigest()
