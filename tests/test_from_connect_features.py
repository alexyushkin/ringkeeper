"""What Ringkeeper Connect had that Ringkeeper didn't: slow first starts, pasted keys for more
services, Namecheap, DataForSEO and Asana, and Look only for a whole client. Made-up clients."""

import asyncio
import json
from typing import Any

import pytest

from ringkeeper import remote
from ringkeeper.adapters import mcp
from ringkeeper.adapters.base import JSON, Target, ToolError
from ringkeeper.db import session_scope
from ringkeeper.models import AuditOutcome, Env, InstanceType
from ringkeeper.services import claude_desktop, developer_apps, mcp_tools, remote_connections
from ringkeeper.services import clients as client_settings
from ringkeeper.services.remote_connections import NewConnection
from ringkeeper.vault import Vault, get_vault
from tests.helpers import make_instance
from tests.test_passes import (  # noqa: F401 (clients is a fixture)
    ACME_DB,
    ORDERS,
    audit,
    chosen_call,
    clients,  # pyright: ignore[reportUnusedImport]
    new_pass,
    status_of,
    text_of,
)

# --- 1. A tool's first start can take minutes ---


def test_tools_get_five_minutes_to_start() -> None:
    # Twilio, ElevenLabs and Namecheap have taken close to 2 minutes the first time.
    assert mcp.TIMEOUT_SECONDS >= 240
    assert mcp_tools.TIMEOUT_SECONDS == mcp.TIMEOUT_SECONDS


def test_a_tool_list_that_s_still_starting_says_so(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_scope() as session:
        make_instance(session, "slow-tool", type=InstanceType.MCP, secret_ref="file://x/slow")
    get_vault().store("file://x/slow", json.dumps({"command": "npx", "args": [], "env": {}}))

    async def never(_target: Target) -> JSON:
        await asyncio.sleep(10)
        return {}

    monkeypatch.setattr(mcp, "tools_of", never)
    monkeypatch.setattr(mcp_tools, "TIMEOUT_SECONDS", 0.05)
    with pytest.raises(ToolError, match="slow-tool is still starting: the first start can take"):
        mcp_tools.refresh("slow-tool")


# --- 3. Pasted keys where Connect took them ---


def new(key: str) -> NewConnection:
    return NewConnection(name=f"acme-{key}", owner="acme", env=Env.PROD, remote=key)


@pytest.mark.parametrize(
    ("key", "header", "value"),
    [
        ("stripe", "Authorization", "Bearer rk_test_abc"),
        ("apify", "Authorization", "Bearer rk_test_abc"),
        ("lemlist", "X-API-Key", "rk_test_abc"),
        ("hunter", "X-API-Key", "rk_test_abc"),
        ("metricool", "X-Mc-Auth", "rk_test_abc"),
        ("dataforseo_mcp", "Authorization", "Basic rk_test_abc"),
    ],
)
def test_a_pasted_key_goes_where_the_service_wants_it(key: str, header: str, value: str) -> None:
    found = remote.BY_KEY[key]
    assert found.paste
    assert found.paste_steps
    secret = json.loads(remote_connections.token_secret(new(key), " rk_test_abc "))
    assert secret == {"url": found.url, "headers": {header: value}}


# --- 4. Namecheap, DataForSEO and Asana ---


def test_namecheap_runs_here_with_its_keys_from_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    def found(_command: str) -> None:
        return None

    monkeypatch.setattr(claude_desktop, "missing_command", found)
    shelf = {s["key"]: s for s in remote_connections.catalog_shelf()}
    fields = [f["env"] for f in shelf["namecheap"]["local_fields"]]
    assert fields == ["NAMECHEAP_API_USER", "NAMECHEAP_API_KEY", "NAMECHEAP_CLIENT_IP"]
    good = {
        "NAMECHEAP_API_USER": "acme",
        "NAMECHEAP_API_KEY": "k",
        "NAMECHEAP_CLIENT_IP": "203.0.113.7",
    }
    secret = json.loads(remote_connections.fields_secret(new("namecheap"), good))
    assert secret == {"command": "npx", "args": ["-y", "namecheap-api-mcp@1.0.1"], "env": good}
    for ip in ("2001:db8::1", "203.0.113", "256.1.1.1"):
        with pytest.raises(Exception, match="Four numbers separated by dots"):
            remote_connections.fields_secret(new("namecheap"), good | {"NAMECHEAP_CLIENT_IP": ip})
    with pytest.raises(Exception, match="Fill in api key"):
        remote_connections.fields_secret(new("namecheap"), good | {"NAMECHEAP_API_KEY": " "})
    assert remote_connections.resolve(new("namecheap")).url is None


def test_asana_signs_in_through_your_own_app() -> None:
    found = remote.BY_KEY["asana"]
    assert (found.url, found.provider) == ("https://mcp.asana.com/v2/mcp", "asana")
    asana = developer_apps.provider("asana")
    assert asana.authorize == "https://app.asana.com/-/oauth_authorize"
    assert asana.token == "https://app.asana.com/-/oauth_token"
    assert asana.scopes == ()  # Asana's MCP apps ask for no scopes
    assert asana.hosted  # comes back through the https page
    assert "MCP app" in " ".join(asana.steps)


# --- 5. Look only for a whole client ---


def test_a_look_only_client_reads_but_nothing_is_changed(clients: tuple[str, Vault]) -> None:  # noqa: F811
    url, vault = clients
    token = new_pass(vault)
    with session_scope() as session:
        client_settings.set_look_only(session, "acme", True)
    read = chosen_call(url, token, "query", {"instance": ACME_DB, **ORDERS}, "database", None)
    assert not read.is_error
    sql = "UPDATE orders SET status = 'shipped' WHERE id = 1"
    refused = chosen_call(
        url, token, "execute", {"instance": ACME_DB, "sql": sql}, "database", None
    )
    assert refused.is_error
    assert "acme is set to Look only in Ringkeeper, so nothing was changed" in text_of(refused)
    assert status_of(1) == "paid"
    [event] = audit("pass:acme-desktop")
    assert (event.outcome, event.reason) == (AuditOutcome.REFUSED, "acme is set to Look only")
    with session_scope() as session:
        client_settings.set_look_only(session, "acme", False)
    held: Any = chosen_call(
        url, token, "execute", {"instance": ACME_DB, "sql": sql}, "database", None
    )
    assert held.structured_content["status"] == "held_for_approval"  # as before


# --- 6. Turning a tool, or a whole connection, off ---


def test_a_tool_turned_off_isnt_offered_and_is_refused() -> None:
    config = {"tool_rules": {"delete_page": "off", "get_page": "read"}}
    assert mcp.turned_off(config, "delete_page")
    assert not mcp.turned_off(config, "get_page")
    listed = {"tools": [{"name": "delete_page", "off": True}, {"name": "get_page"}]}
    assert [t["name"] for t in mcp.shown(listed)["tools"]] == ["get_page"]
    with pytest.raises(ToolError, match="no tool named 'delete_page'"):
        mcp.shown(listed, tool="delete_page")
    target = Target("acme-notes", Env.PROD, None, None, config)  # type: ignore[arg-type]
    with pytest.raises(ToolError, match="'delete_page' is turned off on acme-notes"):
        mcp._screen(target, {"tool": "delete_page", "arguments": {}})  # pyright: ignore[reportPrivateUsage]
    assert "off" in mcp_tools.LABELS


def test_a_connection_turned_off_is_kept_but_refused(clients: tuple[str, Vault]) -> None:  # noqa: F811
    url, vault = clients
    token = new_pass(vault)
    with session_scope() as session:
        from ringkeeper.services import instances  # noqa: PLC0415

        found = instances.get_instance(session, ACME_DB)
        found.config = {**(found.config or {}), "off": True}
    refused = chosen_call(url, token, "query", {"instance": ACME_DB, **ORDERS}, "database", None)
    assert refused.is_error
    assert f"connection '{ACME_DB}' is turned off in Ringkeeper" in text_of(refused)
    listed = chosen_call(url, token, "list_instances", {}, "database", None)
    assert listed.structured_content["instances"] == []


# --- 10. Codex's own helpers aren't offered for import ---


@pytest.mark.parametrize(
    ("name", "command", "args"),
    [
        ("node_repl", "C:/Users/x/AppData/Local/OpenAI/Codex/bin/a1/node_repl.exe", []),
        ("node_repl", "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl", []),
        ("cua_repl", "node", ["/opt/x/node_modules/@oai/cua-repl/bin/cua-repl.mjs"]),
        (
            "computer-use",
            "/Applications/Codex Computer Use.app/Contents/MacOS/SkyComputerUseClient",
            ["mcp"],
        ),
        ("helper", r"C:\Program Files\WindowsApps\OpenAI.Codex_1.2_x64\app\thing.exe", []),
    ],
)
def test_codex_s_own_helpers_are_left_out(name: str, command: str, args: list[str]) -> None:
    from ringkeeper.services import ai_apps  # noqa: PLC0415

    assert ai_apps.app_only(name, {"command": command, "args": args}) == "Codex"


def test_ordinary_servers_are_still_offered() -> None:
    from ringkeeper.services import ai_apps  # noqa: PLC0415

    servers: list[JSON] = [
        {"command": "npx", "args": ["-y", "@playwright/mcp"]},
        {"url": "https://x/mcp"},
        {"command": "node_repl_tools", "args": []},
    ]
    for raw in servers:
        assert ai_apps.app_only("tool", raw) is None


def test_ai_apps_can_ask_ringkeeper_s_guide() -> None:
    from ringkeeper.gateway import pass_server  # noqa: PLC0415

    found = pass_server.help_sections("How do I make a pass for every client?")
    assert found
    assert any("pass" in s["title"].lower() for s in found)
    assert all(s["link"].startswith("http") or "/" in s["link"] for s in found)
    assert pass_server.help_sections("zzzqqq") == []


def test_an_older_sse_server_connects_over_sse() -> None:
    from fastmcp.client.transports import SSETransport, StreamableHttpTransport  # noqa: PLC0415

    from ringkeeper.vault import Secret  # noqa: PLC0415

    def made(spec: JSON) -> object:
        target = Target("acme-old", Env.PROD, None, Secret("file://x/old", json.dumps(spec)))
        return mcp._transport(target)  # pyright: ignore[reportPrivateUsage]

    assert isinstance(made({"url": "https://old.example/sse", "transport": "sse"}), SSETransport)
    assert isinstance(made({"url": "https://new.example/mcp"}), StreamableHttpTransport)


# --- 9. Meta Ads with a System User token ---


def test_meta_ads_with_a_token_that_doesn_t_expire() -> None:
    from ringkeeper.adapters.vendor import VENDORS  # noqa: PLC0415
    from ringkeeper.adapters.vendor_spec import HELD, READ  # noqa: PLC0415
    from ringkeeper.adapters.vendors import ads  # noqa: PLC0415

    meta = VENDORS["meta_ads_token"]
    levels = {op.name: op.level for op in meta.ops}
    assert levels == {
        "get_me": READ, "list_ad_accounts": READ, "list_campaigns": READ, "list_ad_sets": READ,
        "list_ads": READ, "get_insights": READ, "pause": HELD,
    }  # fmt: skip
    pause = next(op for op in meta.ops if op.name == "pause")
    assert pause.shape is not None
    assert pause.shape({"status": "ACTIVE"}, None) == {"status": "PAUSED"}  # it can only pause
    assert meta.never_trusted
    assert meta.base == ads.META_GRAPH
