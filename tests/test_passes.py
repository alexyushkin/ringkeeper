"""Passes, end to end: a real MCP client with a pass token against the running gateway.

Two made-up clients, each with a production database (SQLite files in the demo folder, so these
run without Postgres). A pass reaches its project's connections the way a task does, through
the same checks on every call.
"""

import asyncio
import json
import sqlite3
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from sqlalchemy import select

from ringkeeper import bridge
from ringkeeper.adapters import sqlite_file
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.channels import links
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.gateway import pass_server
from ringkeeper.models import (
    AuditEvent,
    AuditOutcome,
    Env,
    Instance,
    Message,
    Pass,
    Project,
    ProjectInstance,
    Task,
    TaskStatus,
    Thread,
)
from ringkeeper.services import calls, decisions, passes, tasks, threads, undo
from ringkeeper.vault import Vault, get_vault
from tests import test_web_api
from tests.helpers import bind, make_instance, make_project

ACME, GLOBEX = "acme-web", "globex-portal"
ACME_DB, GLOBEX_DB = "acme-db", "globex-db"


def _database(name: str, rows: list[tuple[int, str]]) -> str:
    folder = sqlite_file.demo_folder()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.db"
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT NOT NULL)")
        conn.executemany("INSERT INTO orders VALUES (?, ?)", rows)
    conn.close()
    return f"{sqlite_file.PREFIX}{path.as_posix()}"


@pytest.fixture
def clients(bare_gateway: str) -> tuple[str, Vault]:
    vault = get_vault()
    vault.store("file://acme/db", _database(ACME_DB, [(1, "paid"), (2, "open")]))
    vault.store("file://globex/db", _database(GLOBEX_DB, [(9, "GLOBEX-ONLY")]))
    with session_scope() as session:
        make_project(session, ACME)
        make_project(session, GLOBEX, owner="globex")
        for name, owner in ((ACME_DB, "acme"), (GLOBEX_DB, "globex")):
            make_instance(
                session, name, env=Env.PROD, owner=owner, secret_ref=f"file://{owner}/db",
                config={"demo": True},
            )  # fmt: skip
    bind(ACME, ACME_DB)
    bind(GLOBEX, GLOBEX_DB)
    return bare_gateway, vault


def new_pass(vault: Vault, name: str = "acme-desktop", project: str = ACME) -> str:
    with session_scope() as session:
        passes.create(session, vault, name, project)
    return vault.resolve(passes.ref(name)).reveal()


def mcp(url: str, token: str, service: str = "database") -> Client[Any]:
    headers = {"Authorization": f"Bearer {token}"}
    return Client(StreamableHttpTransport(f"{url}/mcp/{service}", headers=headers))


def call(url: str, token: str, tool: str, args: dict[str, Any], service: str = "database") -> Any:
    async def go() -> Any:
        async with mcp(url, token, service) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def audit(session_id: str) -> list[AuditEvent]:
    with session_scope() as session:
        query = select(AuditEvent).where(AuditEvent.session_id == session_id)
        return list(session.scalars(query.order_by(AuditEvent.id)).all())


def status_of(order: int, name: str = ACME_DB) -> str:
    conn = sqlite3.connect(sqlite_file.demo_folder() / f"{name}.db")
    try:
        return str(conn.execute("SELECT status FROM orders WHERE id = ?", (order,)).fetchone()[0])
    finally:
        conn.close()


def test_a_pass_reads_its_own_project(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)
    found = call(url, token, "query", {"instance": ACME_DB, "sql": "SELECT status FROM orders"})
    assert found.structured_content["rows"] == [["paid"], ["open"]]
    assert audit("pass:acme-desktop") == []  # reads run, as a task's do
    with session_scope() as session:  # the token is only in the vault
        stored = session.scalars(select(Pass)).one()
        assert stored.token_hash != token
        assert token not in str(stored.__dict__)
        assert stored.last_used_at is not None


def test_a_pass_can_t_reach_another_client_s_connection(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)
    with pytest.raises(ToolError, match=f"not available to project '{ACME}'"):
        call(url, token, "query", {"instance": GLOBEX_DB, "sql": "SELECT * FROM orders"})
    [row] = audit("pass:acme-desktop")
    assert row.outcome is AuditOutcome.REFUSED
    assert row.reason == f"instance '{GLOBEX_DB}' is not bound to project '{ACME}'"


def test_every_pass_call_gets_the_same_client_check(clients: tuple[str, Vault]) -> None:
    """A link to the other client's database forced into the database (past every check
    on linking) is still refused on each call from a pass, as it is from a task."""
    url, vault = clients
    token = new_pass(vault)
    with session_scope() as session:
        project = session.scalars(select(Project).where(Project.name == ACME)).one()
        other = session.scalars(select(Instance).where(Instance.name == GLOBEX_DB)).one()
        session.add(ProjectInstance(project=project, instance=other))
    for _ in range(2):
        with pytest.raises(ToolError, match="not available"):
            call(url, token, "query", {"instance": GLOBEX_DB, "sql": "SELECT * FROM orders"})
    rows = audit("pass:acme-desktop")
    assert [r.outcome for r in rows] == [AuditOutcome.REFUSED] * 2
    assert {r.reason for r in rows} == {
        f"instance '{GLOBEX_DB}' belongs to client 'globex', project '{ACME}' to 'acme'"
    }
    listed = call(url, token, "list_instances", {})
    assert GLOBEX_DB not in str(listed.structured_content)


def test_a_change_from_a_pass_is_held_approved_and_undone(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)
    sql = "UPDATE orders SET status = 'shipped' WHERE id = 1"
    held = call(url, token, "execute", {"instance": ACME_DB, "sql": sql}).structured_content
    assert held["status"] == "held_for_approval"
    assert "check_approval" in held["message"]
    assert "resumed" not in held["message"]  # no task waits for it
    assert status_of(1) == "paid"

    waiting = call(url, token, "check_approval", {"decision_id": held["decision_id"]}, "ringkeeper")
    assert waiting.structured_content["status"] == "pending"

    asyncio.run(calls.approve(held["decision_id"], by="owner", vault=vault))
    assert status_of(1) == "shipped"
    ran = call(url, token, "check_approval", {"decision_id": held["decision_id"]}, "ringkeeper")
    assert ran.structured_content["status"] == "executed"

    with session_scope(commit=False) as session:
        [change] = [c for c in undo.for_project(session, ACME) if c["can_revert"]]
    revert = asyncio.run(calls.request_revert(str(change["id"]), vault))
    asyncio.run(calls.approve(str(revert.id), by="owner", vault=vault))
    assert status_of(1) == "paid"


def test_a_held_change_says_where_to_approve_it(
    clients: tuple[str, Vault], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The app has no Ringkeeper window: the held result and check_approval give the signed
    # Open link to Approvals (as Slack and Telegram do) and what to click there.
    monkeypatch.setenv("RINGKEEPER_MODE", "desktop")
    url, vault = clients
    token = new_pass(vault)
    sql = "UPDATE orders SET status = 'shipped' WHERE id = 1"
    held = call(url, token, "execute", {"instance": ACME_DB, "sql": sql}).structured_content
    port = get_settings().hooks_port
    assert held["open"].startswith(f"http://127.0.0.1:{port}/open?to=%2Fapprovals&sig=")
    with session_scope(commit=False) as session:
        assert links.signed(session, "/approvals", held["open"].rsplit("sig=", 1)[1])
    assert "Approve or Deny" in held["how"]
    assert "`open` link" in held["message"]

    ident = {"decision_id": held["decision_id"]}
    waiting = call(url, token, "check_approval", ident, "ringkeeper").structured_content
    assert (waiting["status"], waiting["open"], waiting["how"]) == (
        "pending", held["open"], held["how"],
    )  # fmt: skip
    asyncio.run(calls.approve(held["decision_id"], by="owner", vault=vault))
    ran = call(url, token, "check_approval", ident, "ringkeeper").structured_content
    assert ran["status"] == "executed"
    assert "open" not in ran  # nothing left to decide


def test_check_approval_shows_only_the_pass_s_own(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    first = new_pass(vault)
    second = new_pass(vault, "acme-cursor")
    sql = "UPDATE orders SET status = 'x' WHERE id = 2"
    held = call(url, first, "execute", {"instance": ACME_DB, "sql": sql}).structured_content
    with pytest.raises(ToolError, match="no held call with that id for this pass"):
        call(url, second, "check_approval", {"decision_id": held["decision_id"]}, "ringkeeper")


def test_a_revoked_pass_stops_on_its_next_call(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)
    call(url, token, "list_instances", {})
    with session_scope() as session:
        passes.revoke(session, "acme-desktop", by="owner")
    response = httpx2.post(
        f"{url}/mcp/database",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert response.status_code == 401
    assert response.json()["error_description"] == "the pass acme-desktop has been revoked"
    with session_scope() as session:
        refused = session.scalars(
            select(AuditEvent).where(AuditEvent.outcome == AuditOutcome.REFUSED)
        ).all()
    assert any(r.reason == "the pass acme-desktop has been revoked" for r in refused)


@pytest.mark.parametrize("path", ["/mcp/architect", "/model/anthropic/v1/messages"])
def test_a_pass_reaches_neither_the_architect_nor_the_model(
    clients: tuple[str, Vault], path: str
) -> None:
    url, vault = clients
    token = new_pass(vault)
    response = httpx2.post(f"{url}{path}", json={}, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_a_removed_pass_leaves_nothing_behind(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)
    with session_scope() as session:
        passes.remove(session, vault, "acme-desktop")
    with pytest.raises(Exception):  # noqa: B017, PT011 (the vault's own error)
        vault.resolve(passes.ref("acme-desktop"))
    response = httpx2.post(
        f"{url}/mcp/database", json={}, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 401


# --- The bridge an AI app starts (ringkeeper mcp --pass) ---


def test_the_bridge_shows_the_project_s_connections_and_checks_nothing_itself(
    clients: tuple[str, Vault],
) -> None:
    url, vault = clients
    token = new_pass(vault)

    async def go() -> tuple[set[str], Any, Any]:
        kinds = await bridge.services(url, token)
        async with Client(bridge.build(url, token, kinds, "acme-desktop")) as app:
            names = {t.name for t in await app.list_tools()}
            read = await app.call_tool(
                "database_query", {"instance": ACME_DB, "sql": "SELECT id FROM orders"}
            )
            refused = await app.call_tool(
                "database_query",
                {"instance": GLOBEX_DB, "sql": "SELECT * FROM orders"},
                raise_on_error=False,
            )
        return names, read, refused

    names, read, refused = asyncio.run(go())
    assert {"database_query", "database_execute", "memory_recall"} <= names
    assert {"ringkeeper_check_approval", "ringkeeper_ask", "ringkeeper_task_status"} <= names
    assert "ringkeeper_about" in names
    assert not any(n.startswith("airtable_") for n in names)  # only what the project has
    assert read.structured_content["rows"] == [[1], [2]]
    assert refused.is_error  # the gateway's refusal, passed through
    assert "not available" in text_of(refused)


def test_a_pass_says_whose_connections_these_are(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    found = call(url, new_pass(vault), "about", {}, "ringkeeper").structured_content
    assert found["client"] == "acme"
    assert found["project"] == ACME
    assert found["project_title"]
    assert found["rule"] == pass_server.RULE


def test_an_app_is_told_to_use_only_the_pass_for_the_client_s_data(
    clients: tuple[str, Vault],
) -> None:
    # A real mix-up: asked about a client's Notion, the AI used its own Notion connector, which
    # reached the user's workspace instead of the client's.
    url, vault = clients
    token = new_pass(vault)

    async def go() -> tuple[str, str]:
        kinds = await bridge.services(url, token)
        found = await bridge.about(url, token)
        async with Client(bridge.build(url, token, kinds, "acme-desktop", found)) as app:
            bridged = app.instructions or ""
        async with mcp(url, token, "ringkeeper") as direct:  # an app with no bridge
            told = direct.instructions or ""
        return bridged, told

    bridged, told = asyncio.run(go())
    assert bridged.startswith("acme's connections, for the project ")
    assert "only these, for acme's data" in bridged
    assert "Never use another connector" in bridged
    assert pass_server.RULE in told


def test_the_rule_still_goes_with_a_ringkeeper_too_old_to_name_the_client() -> None:
    told = bridge.instructions({})
    assert told.startswith("One Ringkeeper project's connections, through Ringkeeper.")
    assert "only these, for this client's data" in told


def test_the_bridge_says_when_ringkeeper_isn_t_running(tmp_path: Path) -> None:
    with pytest.raises(bridge.BridgeError, match="Ringkeeper isn't running"):
        bridge.gateway_of(tmp_path)
    (tmp_path / "desktop.json").write_text('{"url": "http://127.0.0.1:1"}', encoding="utf-8")
    with pytest.raises(bridge.BridgeError, match="update it"):
        bridge.gateway_of(tmp_path)


def test_the_bridge_says_when_the_pass_is_revoked(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)
    with session_scope() as session:
        passes.revoke(session, "acme-desktop", by="owner")
    with pytest.raises(bridge.BridgeError, match="refused this pass"):
        asyncio.run(bridge.services(url, token))


def text_of(result: Any) -> str:
    return "\n".join(getattr(block, "text", "") for block in result.content)


# --- Settings > Passes ---

owner, admin, setup_code = test_web_api.owner, test_web_api.admin, test_web_api.setup_code


def test_the_app_makes_shows_and_revokes_a_pass_without_showing_its_token(
    owner: TestClient,
) -> None:
    with session_scope() as session:
        make_project(session, ACME)
    made = owner.post("/passes", json={"name": "acme-code", "project": ACME})
    assert made.status_code == 201, made.text
    shown = made.json()
    assert shown["project"] == ACME
    assert shown["last_used_at"] is None
    setup = shown["setup"]
    assert setup["server"] == "ringkeeper-acme-code"
    started = json.loads(setup["json"])["mcpServers"]["ringkeeper-acme-code"]
    assert started["command"] == passes.python()
    assert started["args"][:5] == ["-m", "ringkeeper", "mcp", "--pass", "acme-code"]
    assert started["args"][5:] == ["--data-dir", str(get_settings().data_dir)]
    assert " '--' " in setup["claude_code"]  # PowerShell's claude.ps1 would eat a bare --
    token = get_vault().resolve(passes.ref("acme-code")).reveal()
    assert passes.PREFIX not in made.text
    assert token not in owner.get("/passes").text

    assert owner.post("/passes", json={"name": "acme-code", "project": ACME}).status_code == 409
    bad = owner.post("/passes", json={"name": "Acme Code", "project": ACME})
    assert bad.status_code == 409
    assert "lowercase letters, digits and dashes" in bad.json()["detail"]
    assert owner.get("/passes/acme-code/changes").json() == []

    revoked = owner.post("/passes/acme-code/revoke")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked_at"] is not None
    gone = owner.delete("/passes/acme-code")
    assert gone.status_code == 200, gone.text
    assert gone.json() == {"removed_from": [], "left_in": []}  # a server: no AI apps here
    assert owner.get("/passes").json()["passes"] == []
    assert owner.get("/passes/acme-code/changes").status_code == 404
    audit = test_web_api.audit_text()
    for said in ("made the pass acme-code", "revoked the pass acme-code", "removed the pass"):
        assert said in audit


def test_a_scratch_install_s_keychain_name_goes_into_the_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("RINGKEEPER_KEYCHAIN_SERVICE", "RingkeeperScratch")
    monkeypatch.setenv("RINGKEEPER_ENV_FILE", str(tmp_path / "missing.env"))
    started = passes.launch(get_settings(), "acme-code")
    assert started["env"] == {"RINGKEEPER_KEYCHAIN_SERVICE": "RingkeeperScratch"}
    monkeypatch.delenv("RINGKEEPER_KEYCHAIN_SERVICE")
    assert passes.launch(get_settings(), "acme-code")["env"] == {}
    # The app runs its backend with no .env; the bridge reads none either, wherever it starts.
    monkeypatch.setenv("RINGKEEPER_ENV_FILE", "")
    assert passes.launch(get_settings(), "acme-code")["env"] == {"RINGKEEPER_ENV_FILE": ""}


def test_claude_desktop_gets_the_pass_as_an_extension_file(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ringkeeper.api import passes_routes  # noqa: PLC0415

    monkeypatch.setattr(passes_routes, "downloads", lambda: tmp_path)
    # The desktop app's pass card looks for Claude Code and Cursor: in a home of its own here.
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    with session_scope() as session:
        make_project(session, ACME)
    assert owner.post("/passes", json={"name": "acme-desk", "project": ACME}).status_code == 201
    # Only the desktop app has a bridge on this computer to start.
    assert owner.post("/passes/acme-desk/claude-desktop").status_code == 409

    desktop = get_settings().model_copy(update={"mode": "desktop"})
    monkeypatch.setattr(passes_routes, "get_settings", lambda: desktop)
    saved = owner.post("/passes/acme-desk/claude-desktop")
    assert saved.status_code == 200, saved.text
    path = Path(saved.json()["path"])
    assert path == tmp_path / "Ringkeeper-acme-desk.mcpb"
    with zipfile.ZipFile(path) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        everything = b"".join(bundle.read(n) for n in bundle.namelist())
    assert manifest["name"] == "ringkeeper-acme-desk"
    assert manifest["display_name"] == "Ringkeeper: Acme web"
    started = manifest["server"]["mcp_config"]
    assert started["command"] == "node"  # Claude's own, running the relay
    assert started["args"][:2] == ["${__dirname}/server/relay.js", passes.python()]
    assert started["args"][5:7] == ["--pass", "acme-desk"]
    assert bundle_has_relay(path)
    token = get_vault().resolve(passes.ref("acme-desk")).reveal()
    assert token.encode() not in everything
    assert passes.PREFIX.encode() not in everything

    assert owner.post("/passes/acme-desk/revoke").status_code == 200
    assert owner.post("/passes/acme-desk/claude-desktop").status_code == 409


def bundle_has_relay(path: Path) -> bool:
    with zipfile.ZipFile(path) as bundle:
        return bundle.read("server/relay.js").startswith(b"// Ringkeeper's relay")


# --- ringkeeper_ask: a request handed to Ringkeeper becomes a task in the pass's project ---


def quick_asks(monkeypatch: pytest.MonkeyPatch, wait: float = 0.3) -> None:
    from ringkeeper.services import pass_tasks  # noqa: PLC0415

    def waits(*_: object) -> float:
        return wait

    monkeypatch.setattr(pass_tasks, "wait_seconds", waits)
    monkeypatch.setattr(pass_tasks, "CHECK_SECONDS", 0.05)
    monkeypatch.setenv("RINGKEEPER_MODE", "desktop")  # the links are the app's signed ones


def asked_task(task_id: str) -> tuple[Task, Message, Thread]:
    with session_scope() as session:
        task = session.get(Task, uuid.UUID(task_id))
        assert task is not None
        message = session.get(Message, task.message_id)
        assert message is not None
        thread = session.get(Thread, message.thread_id)
        assert thread is not None
        session.expunge_all()
        return task, message, thread


def test_ask_starts_a_task_in_the_pass_s_project_and_says_it_s_running(
    clients: tuple[str, Vault], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, vault = clients
    quick_asks(monkeypatch)
    token = new_pass(vault)
    request = "Find the open orders in Globex's database and mark them shipped"
    found = call(url, token, "ask", {"request": request}, "ringkeeper").structured_content
    assert found["status"] == "running"
    assert "ringkeeper_task_status" in found["says"]
    page = links.task_page(get_settings(), found["task_id"])
    assert found["task"].startswith(f"http://127.0.0.1:{get_settings().hooks_port}/open?to=")
    with session_scope(commit=False) as session:  # the task, in Ringkeeper
        assert links.signed(session, page, found["task"].rsplit("sig=", 1)[1])

    task, message, thread = asked_task(found["task_id"])
    assert task.project == ACME  # its own project, whatever the request names
    assert task.prompt == request
    assert task.status is TaskStatus.QUEUED
    assert (thread.source, message.author) == ("pass", "pass:acme-desktop")
    assert message.routed_at is not None  # the router doesn't pick it up again
    with session_scope() as session:
        replies = [m.body for m in threads.thread_messages(session, thread.id)]
        logged = session.scalars(
            select(AuditEvent).where(AuditEvent.session_id == "pass:acme-desktop")
        ).all()
    assert replies[1].startswith("Asked through the pass acme-desktop. Working on it in ")
    [entry] = logged
    assert (entry.tool, entry.project) == ("task.asked", ACME)
    assert (entry.reason or "").startswith(f"started a task: {request}")


def test_ask_returns_the_result_once_the_task_is_done(
    clients: tuple[str, Vault], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, vault = clients
    quick_asks(monkeypatch, wait=20)
    token = new_pass(vault)

    def finish_it() -> None:  # what the worker does, from here
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with session_scope() as session:
                task = session.scalars(select(Task).where(Task.project == ACME)).first()
                if task is not None:
                    task.status, task.summary = TaskStatus.SUCCEEDED, "Order 2 is still open."
                    return
            time.sleep(0.05)

    worker = threading.Thread(target=finish_it)
    worker.start()
    found = call(url, token, "ask", {"request": "Is order 2 open?"}, "ringkeeper")
    worker.join()
    shown = found.structured_content
    assert (shown["status"], shown["result"]) == ("done", "Order 2 is still open.")
    again = call(url, token, "task_status", {"task_id": shown["task_id"]}, "ringkeeper")
    assert again.structured_content["result"] == "Order 2 is still open."


def test_a_task_from_ask_that_hits_a_hold_returns_the_approval_link(
    clients: tuple[str, Vault], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, vault = clients
    quick_asks(monkeypatch, wait=20)
    token = new_pass(vault)
    sql = "UPDATE orders SET status = 'shipped' WHERE id = 2"

    def hold_it() -> None:  # the task's worker writes to production: held, as from a task
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with session_scope() as session:
                task = session.scalars(select(Task).where(Task.project == ACME)).first()
                if task is not None:
                    worker = Caller(ACME, str(task.sessions[0].id), "worker-token")
                    kind = session.scalars(select(Instance).where(Instance.name == ACME_DB)).one()
                    db = ToolCall(worker, kind.type, "execute", ACME_DB, {"sql": sql})
                    decisions.hold(session, db, ACME_DB)
                    return
            time.sleep(0.05)

    worker = threading.Thread(target=hold_it)
    worker.start()
    found = call(url, token, "ask", {"request": "Ship order 2"}, "ringkeeper").structured_content
    worker.join()
    assert found["status"] == "held"
    assert "%2Fapprovals&sig=" in found["open"]  # signed, as for a call held directly
    assert found["open"] != found["task"]
    assert "Approve" in found["how"]
    assert len(found["held"]) == 1
    assert status_of(2) == "open"  # nothing ran


def test_task_status_shows_only_the_pass_s_own_tasks(
    clients: tuple[str, Vault], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, vault = clients
    quick_asks(monkeypatch)
    token = new_pass(vault)
    other = new_pass(vault, "acme-cursor")
    found = call(url, token, "ask", {"request": "Count the orders"}, "ringkeeper")
    ident = {"task_id": found.structured_content["task_id"]}
    with pytest.raises(ToolError, match="no task with that id for this pass"):
        call(url, other, "task_status", ident, "ringkeeper")
    with session_scope() as session:  # nor a task the user started in the app
        made = tasks.create_task(session, get_settings(), project=ACME, prompt="Tidy up")
        theirs = {"task_id": str(made.id)}
    with pytest.raises(ToolError, match="no task with that id for this pass"):
        call(url, token, "task_status", theirs, "ringkeeper")

    with session_scope() as session:
        passes.revoke(session, "acme-desktop", by="owner")
    with pytest.raises(Exception, match=r"error response|401"):  # refused at the door
        call(url, token, "ask", {"request": "Count the orders again"}, "ringkeeper")


def test_ask_waits_50_seconds_at_most_and_it_s_a_setting(owner: TestClient) -> None:
    from ringkeeper.services import pass_tasks  # noqa: PLC0415

    def waits() -> float:
        with session_scope() as session:
            return pass_tasks.wait_seconds(session, get_settings())

    assert waits() == 50  # AI apps commonly give up on a tool call after about 60 seconds
    assert owner.patch("/settings", json={"pass_ask_wait_seconds": 20}).status_code == 200
    assert waits() == 20
    assert owner.get("/settings").json()["values"]["pass_ask_wait_seconds"] == 20
    for wrong in (60, 120, 2):
        assert owner.patch("/settings", json={"pass_ask_wait_seconds": wrong}).status_code == 422
    assert waits() == 20


# --- A pass for every client: one client's project at a time ---


def every_pass(vault: Vault, name: str = "every-client") -> str:
    with session_scope() as session:
        passes.create(session, vault, name, None)
    return vault.resolve(passes.ref(name)).reveal()


def chosen_call(
    url: str, token: str, tool: str, args: dict[str, Any], service: str, project: str | None
) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    if project:
        headers[passes.PROJECT_HEADER] = project

    async def go() -> Any:
        transport = StreamableHttpTransport(f"{url}/mcp/{service}", headers=headers)
        async with Client(transport) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


ORDERS = {"sql": "SELECT * FROM orders"}


def signed_in(url: str, token: str, project: str) -> str:
    """Why the gateway turned a pass away, naming this project (its 401's reason)."""
    headers = {"Authorization": f"Bearer {token}", passes.PROJECT_HEADER: project}
    answer = httpx2.post(f"{url}/mcp/database", headers=headers, json={}, timeout=10)
    assert answer.status_code == 401
    return str(answer.json()["error_description"])


def test_the_bridge_and_the_gateway_name_the_same_header() -> None:
    assert bridge.PROJECT_HEADER == passes.PROJECT_HEADER


def test_nothing_answers_until_a_client_is_chosen(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = every_pass(vault)
    before = chosen_call(url, token, "query", {"instance": ACME_DB, **ORDERS}, "database", None)
    assert before.is_error
    assert "say which one this call is for with client=" in text_of(before)
    assert "ringkeeper_use_client" in text_of(before)
    listed = chosen_call(url, token, "about", {}, "ringkeeper", None).structured_content
    assert listed["every_client"] is True
    assert [p["project"] for p in listed["projects"]] == [ACME, GLOBEX]  # by client
    assert listed["rule"]
    asked = chosen_call(url, token, "ask", {"request": "count the orders"}, "ringkeeper", None)
    assert asked.is_error
    assert "say which one this call is for" in text_of(asked)


def test_each_call_reaches_only_the_chosen_client_s_project(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = every_pass(vault)
    acme = chosen_call(url, token, "query", {"instance": ACME_DB, **ORDERS}, "database", ACME)
    assert [row[1] for row in acme.structured_content["rows"]] == ["paid", "open"]
    globex = chosen_call(url, token, "query", {"instance": GLOBEX_DB, **ORDERS}, "database", GLOBEX)
    assert globex.structured_content["rows"] == [[9, "GLOBEX-ONLY"]]
    # Chosen Acme, it can't reach Globex's connection: the same check as Acme's own pass.
    crossed = chosen_call(url, token, "query", {"instance": GLOBEX_DB, **ORDERS}, "database", ACME)
    assert crossed.is_error
    assert "not available" in text_of(crossed)


def test_a_project_that_isn_t_there_is_refused(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = every_pass(vault)
    assert "there's no project no-such-project" in signed_in(url, token, "no-such-project")


def test_a_one_project_pass_can_t_name_another(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = new_pass(vault)  # Acme's
    assert signed_in(url, token, GLOBEX) == "the pass acme-desktop is for acme-web only"
    mine = chosen_call(url, token, "query", {"instance": ACME_DB, **ORDERS}, "database", ACME)
    assert not mine.is_error


def test_a_switch_is_in_activity(clients: tuple[str, Vault]) -> None:
    url, vault = clients
    token = every_pass(vault)
    now = chosen_call(
        url, token, "about", {"switched": True}, "ringkeeper", GLOBEX
    ).structured_content
    assert (now["client"], now["project"]) == ("globex", GLOBEX)
    [switched] = [e for e in audit("pass:every-client") if e.tool == "pass.switched"]
    assert switched.project == GLOBEX
    assert "switched to globex's globex-portal" in str(switched.reason)


def test_the_ai_lists_chooses_and_switches_clients_through_the_bridge(
    clients: tuple[str, Vault],
) -> None:
    url, vault = clients
    token = every_pass(vault)

    async def go() -> dict[str, Any]:
        found = await bridge.about(url, token)
        kinds = await bridge.every_kind(url, token, found["projects"])
        seen: dict[str, Any] = {}
        async with Client(bridge.build_every(url, token, kinds, "every-client")) as app:
            seen["told"] = app.instructions or ""
            seen["names"] = {t.name for t in await app.list_tools()}
            seen["before"] = await app.call_tool(
                "database_query", {"instance": ACME_DB, **ORDERS}, raise_on_error=False
            )
            seen["listed"] = (await app.call_tool("ringkeeper_list_clients", {})).structured_content
            seen["acme"] = (
                await app.call_tool("ringkeeper_use_client", {"client": "acme"})
            ).structured_content
            seen["acme_rows"] = await app.call_tool(
                "database_query", {"instance": ACME_DB, **ORDERS}
            )
            await app.call_tool("ringkeeper_use_client", {"client": GLOBEX})
            seen["globex_rows"] = await app.call_tool(
                "database_query", {"instance": GLOBEX_DB, **ORDERS}
            )
            seen["crossed"] = await app.call_tool(
                "database_query", {"instance": ACME_DB, **ORDERS}, raise_on_error=False
            )
            seen["nobody"] = await app.call_tool(
                "ringkeeper_use_client", {"client": "initech"}, raise_on_error=False
            )
        return seen

    seen = asyncio.run(go())
    assert "Name the client (or project) in each call's client argument" in seen["told"]
    assert "Never use another connector" in seen["told"]
    assert {"ringkeeper_list_clients", "ringkeeper_use_client", "database_query"} <= seen["names"]
    assert seen["before"].is_error
    assert "say which one this call is for" in text_of(seen["before"])
    assert seen["listed"]["chosen"] is None
    assert {p["client"] for p in seen["listed"]["projects"]} == {"acme", "globex"}
    assert seen["acme"]["project"] == ACME
    assert [row[1] for row in seen["acme_rows"].structured_content["rows"]] == ["paid", "open"]
    assert seen["globex_rows"].structured_content["rows"] == [[9, "GLOBEX-ONLY"]]
    assert seen["crossed"].is_error  # Globex chosen: Acme's connection isn't there
    assert seen["nobody"].is_error
    assert "There's no client or project initech" in text_of(seen["nobody"])


def test_a_client_with_several_projects_is_asked_which() -> None:
    listed = [
        {"client": "Acme", "client_id": "acme", "project": "acme-web", "project_title": "Acme web"},
        {"client": "Acme", "client_id": "acme", "project": "acme-shop", "project_title": "Shop"},
        {
            "client": "Globex Corp",
            "client_id": "globex",
            "project": "globex-portal",
            "project_title": "Globex portal",
        },
    ]
    assert bridge.pick(listed, "Globex Corp")["project"] == "globex-portal"  # by its name
    assert bridge.pick(listed, "globex")["project"] == "globex-portal"  # by its id
    assert bridge.pick(listed, "shop")["project"] == "acme-shop"  # by its title
    with pytest.raises(bridge.BridgeError, match="Acme has several projects: acme-web"):
        bridge.pick(listed, "acme")


def test_a_pass_for_every_client_is_made_and_shown(clients: tuple[str, Vault]) -> None:
    _url, vault = clients
    with session_scope() as session:
        make_project(session, "initech-site", owner="initech")
    every_pass(vault)
    with session_scope() as session:
        row = passes.get(session, "every-client")
        assert row.project is None
        assert passes.for_every_client(row)
