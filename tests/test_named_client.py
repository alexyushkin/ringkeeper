"""A call from a pass for every client can name its client or project (services.passes.for_call):
it runs for that project, with that project's checks, and the client chosen in the app stays as
it was. So two chats in one AI app, or a scheduled task and a chat, can work on different
clients at once. Made-up clients only: acme and globex (tests.test_passes)."""

import asyncio
from typing import Any

import pytest
from fastmcp import Client
from sqlalchemy import select

from ringkeeper import bridge
from ringkeeper.calls import Caller
from ringkeeper.db import session_scope
from ringkeeper.models import AuditOutcome, ProjectInstance
from ringkeeper.services import calls, passes
from ringkeeper.services import clients as client_settings
from ringkeeper.vault import Vault
from tests.helpers import make_project
from tests.test_passes import (  # noqa: F401 (clients is a fixture)
    ACME,
    ACME_DB,
    GLOBEX,
    GLOBEX_DB,
    ORDERS,
    audit,
    chosen_call,
    clients,  # pyright: ignore[reportUnusedImport]
    every_pass,
    new_pass,
    status_of,
    text_of,
)

SESSION = "pass:every-client"


@pytest.fixture
def both(clients: tuple[str, Vault]) -> tuple[str, Vault]:  # noqa: F811 (the fixture)
    """The gateway, with Acme's and Globex's projects and databases (tests.test_passes)."""
    return clients


def query(url: str, token: str, instance: str, chosen: str | None, **more: Any) -> Any:
    return chosen_call(
        url, token, "query", {"instance": instance, **ORDERS, **more}, "database", chosen
    )


def test_a_call_names_its_client_and_the_chosen_one_stays(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    # Acme is chosen in the app; this call is for Globex.
    named = query(url, token, GLOBEX_DB, ACME, client="globex")
    assert not named.is_error, text_of(named)
    assert named.structured_content["rows"] == [[9, "GLOBEX-ONLY"]]
    assert named.structured_content["ran_for"] == (
        f"Ran for globex ({GLOBEX}); the chosen client is acme ({ACME})."
    )
    # The next call that names no client is still Acme's.
    plain = query(url, token, ACME_DB, ACME)
    assert [row[1] for row in plain.structured_content["rows"]] == ["paid", "open"]
    assert "ran_for" not in plain.structured_content
    # By the project's name too, and with no client chosen at all.
    unchosen = query(url, token, GLOBEX_DB, None, client=GLOBEX)
    assert unchosen.structured_content["ran_for"].endswith("no client is chosen in this app.")
    # Naming the chosen one changes nothing, and says nothing.
    same = query(url, token, ACME_DB, ACME, client="acme")
    assert "ran_for" not in same.structured_content


def test_the_named_project_s_own_checks_apply(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    # Named Globex, Acme's connection isn't there, whatever is chosen.
    crossed = query(url, token, ACME_DB, ACME, client="globex")
    assert crossed.is_error
    assert f"not available to project '{GLOBEX}'" in text_of(crossed)
    # Globex's link allows only list_tables: its own rule applies to a call that names it.
    with session_scope() as session:
        link = session.scalars(select(ProjectInstance)).all()
        for row in link:
            if row.project.name == GLOBEX:
                row.allowed_tools = ["list_tables"]
    limited = query(url, token, GLOBEX_DB, ACME, client="globex")
    assert limited.is_error
    assert "is not allowed on instance" in text_of(limited)


def test_a_change_named_for_a_client_is_held_as_that_client_s(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    sql = "UPDATE orders SET status = 'shipped' WHERE id = 9"
    args = {"instance": GLOBEX_DB, "sql": sql, "client": "globex"}
    held = chosen_call(url, token, "execute", args, "database", ACME).structured_content
    assert held["status"] == "held_for_approval"
    assert held["ran_for"].startswith(f"Ran for globex ({GLOBEX})")
    [event] = [e for e in audit(SESSION) if e.tool == "execute"]
    assert event.outcome is AuditOutcome.HELD
    assert (event.project, event.chosen_project) == (GLOBEX, ACME)
    # The pass finds what became of it, with Acme still chosen.
    waiting = chosen_call(
        url, token, "check_approval", {"decision_id": held["decision_id"]}, "ringkeeper", ACME
    )
    assert waiting.structured_content["status"] == "pending"
    asyncio.run(calls.approve(held["decision_id"], by="owner", vault=vault))
    assert status_of(9, GLOBEX_DB) == "shipped"


def test_a_client_that_isn_t_there_is_refused_and_nothing_runs(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    nobody = query(url, token, GLOBEX_DB, ACME, client="initech")
    assert nobody.is_error
    assert (
        "There's no client or project called 'initech' in Ringkeeper, so nothing was run"
        in text_of(nobody)
    )
    [event] = audit(SESSION)
    assert event.outcome is AuditOutcome.REFUSED
    assert event.project == ACME  # refused as the caller it came from


def test_a_client_that_must_be_switched_to_first(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    with session_scope() as session:
        client_settings.set_use_without_switching(session, "globex", False)
    refused = query(url, token, GLOBEX_DB, ACME, client="globex")
    assert refused.is_error
    said = text_of(refused)
    assert "globex is set so AI apps must switch to it before using it" in said
    assert "the chosen client is acme" in said
    assert "Ask the user before calling ringkeeper_use_client" in said
    assert audit(SESSION)[-1].outcome is AuditOutcome.REFUSED
    # Nothing chosen: still refused. Chosen Globex: it's just the chosen client.
    assert query(url, token, GLOBEX_DB, None, client="globex").is_error
    assert not query(url, token, GLOBEX_DB, GLOBEX, client="globex").is_error
    # Another project of the chosen client isn't a switch.
    with session_scope() as session:
        make_project(session, "globex-shop", owner="globex")
    chosen_shop = query(url, token, GLOBEX_DB, "globex-shop", client=GLOBEX)
    assert "must switch" not in text_of(chosen_shop)
    # The list says which clients want it.
    listed = chosen_call(url, token, "about", {}, "ringkeeper", None).structured_content
    flags = {p["project"]: p.get("switch_to_it_first") for p in listed["projects"]}
    assert flags[GLOBEX] is True
    assert flags[ACME] is None


def test_a_client_with_several_projects_needs_one_named(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    with session_scope() as session:
        make_project(session, "globex-shop", owner="globex")
    which = query(url, token, GLOBEX_DB, ACME, client="globex")
    assert which.is_error
    assert "globex has several projects (globex-portal, globex-shop)" in text_of(which).replace(
        "Globex", "globex"
    )
    with session_scope() as session:
        client_settings.set_default_project(session, "globex", GLOBEX)
    assert not query(url, token, GLOBEX_DB, ACME, client="globex").is_error


def test_a_one_project_pass_can_only_name_its_own(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = new_pass(vault)  # Acme's
    own = query(url, token, ACME_DB, None, client="acme")
    assert not own.is_error
    assert "ran_for" not in own.structured_content
    other = query(url, token, GLOBEX_DB, None, client="globex")
    assert other.is_error
    assert f"only for the project {ACME}, so it can't run for globex" in text_of(other)


def test_list_instances_ask_and_memory_take_the_client_too(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    listed = chosen_call(url, token, "list_instances", {"client": "globex"}, "database", ACME)
    assert [i["name"] for i in listed.structured_content["instances"]] == [GLOBEX_DB]
    noted = chosen_call(
        url,
        token,
        "remember",
        {"note": "Globex ships on Fridays", "client": "globex"},
        "memory",
        ACME,
    )
    assert not noted.is_error, text_of(noted)
    found = chosen_call(url, token, "recall", {"client": GLOBEX}, "memory", ACME)
    assert "Fridays" in str(found.structured_content)
    mine = chosen_call(url, token, "recall", {}, "memory", ACME)
    assert "Fridays" not in str(mine.structured_content)


def test_a_caller_for_one_call_is_worked_out_from_the_database(both: tuple[str, Vault]) -> None:
    _url, _vault = both
    every = Caller(ACME, SESSION, SESSION, every_client=True)
    with session_scope() as session:
        named = passes.for_call(session, every, "Globex")
        assert (named.project, named.named, named.chosen) == (GLOBEX, True, ACME)
        assert passes.for_call(session, every, ACME) is every
        assert passes.ran_for(session, every) is None


def test_the_bridge_tells_the_ai_to_name_the_client(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)

    async def go() -> dict[str, Any]:
        found = await bridge.about(url, token)
        kinds = await bridge.every_kind(url, token, found["projects"])
        seen: dict[str, Any] = {}
        async with Client(bridge.build_every(url, token, kinds, "every-client")) as app:
            seen["told"] = app.instructions or ""
            tools = {t.name: t for t in await app.list_tools()}
            seen["takes"] = set(tools["database_query"].input_schema["properties"])
            await app.call_tool("ringkeeper_use_client", {"client": "acme"})
            seen["globex"] = await app.call_tool(
                "database_query", {"instance": GLOBEX_DB, **ORDERS, "client": "globex"}
            )
            seen["acme"] = await app.call_tool("database_query", {"instance": ACME_DB, **ORDERS})
            seen["listed"] = (await app.call_tool("ringkeeper_list_clients", {})).structured_content
        return seen

    seen = asyncio.run(go())
    assert "Name the client (or project) in each call's client argument" in seen["told"]
    assert "client" in seen["takes"]
    assert seen["globex"].structured_content["rows"] == [[9, "GLOBEX-ONLY"]]
    assert [row[1] for row in seen["acme"].structured_content["rows"]] == ["paid", "open"]
    assert seen["listed"]["chosen"] == ACME  # naming Globex didn't switch


def test_an_archived_client_is_refused_and_left_off_the_list(both: tuple[str, Vault]) -> None:
    url, vault = both
    token = every_pass(vault)
    with session_scope() as session:
        client_settings.set_archived(session, "globex", True)
    refused = query(url, token, GLOBEX_DB, ACME, client="globex")
    assert refused.is_error
    assert "globex is archived in Ringkeeper, so nothing was run" in text_of(refused)
    listed = chosen_call(url, token, "about", {}, "ringkeeper", None).structured_content
    assert [p["project"] for p in listed["projects"]] == [ACME]
    with session_scope() as session:
        client_settings.set_archived(session, "globex", False)
        client_settings.set_pinned(session, "globex", True)
    assert not query(url, token, GLOBEX_DB, ACME, client="globex").is_error
