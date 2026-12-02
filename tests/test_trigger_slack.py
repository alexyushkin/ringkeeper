"""Slack as a trigger (services.triggers.sources.slack): a channel of a client's workspace,
read through the client's own read-only Slack app, which must be invited to the channel."""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from sqlalchemy import select

from ringkeeper.adapters import vendor
from ringkeeper.adapters.base import Target
from ringkeeper.adapters.vendors.messaging import CREATE_APP, MANIFEST, SLACK
from ringkeeper.api import routines_routes
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Env, InstanceType, Task, TriggerEvent
from ringkeeper.services import agents, routines
from ringkeeper.services.agents import AgentIn
from ringkeeper.services.routines import RoutineIn
from ringkeeper.services.triggers import pipeline
from ringkeeper.vault import Secret, get_vault
from tests.conftest import CLAUDE_API_KEY
from tests.helpers import bind, make_instance, make_project

ACME, GLOBEX = "acme-web", "globex-portal"
TOKEN = "xoxb-1234567890-0987654321-" + "aBcD" * 6
ME = "U0APP"


class FakeSlack:
    """Slack's Web API as the client's app sees it: one workspace, a few channels."""

    def __init__(self) -> None:
        self.members = {"C1": True, "C2": False}
        self.messages: list[dict[str, Any]] = []
        self.requests: list[httpx2.Request] = []
        self.token_ok = True

    def post(self, ts: float, text: str, user: str = "U1", **more: Any) -> None:
        self.messages.append({"type": "message", "ts": f"{ts:.6f}", "user": user, "text": text,
                              **more})  # fmt: skip

    def answer(self, method: str, asked: dict[str, str]) -> dict[str, Any]:
        if not self.token_ok:
            return {"ok": False, "error": "invalid_auth"}
        if method == "auth.test":
            return {"ok": True, "team": "Acme", "user": "ringkeeper", "user_id": ME,
                    "bot_id": "B0APP", "url": "https://acme-team.slack.com/"}  # fmt: skip
        if method == "conversations.list":
            return {"ok": True, "channels": [
                {"id": "C1", "name": "support", "is_member": self.members["C1"]},
                {"id": "C2", "name": "sales", "is_member": self.members["C2"]},
            ]}  # fmt: skip
        if method == "conversations.history":
            if not self.members.get(asked["channel"]):
                return {"ok": False, "error": "not_in_channel"}
            oldest = float(asked.get("oldest") or 0)
            found = [m for m in self.messages if float(m["ts"]) > oldest]
            return {"ok": True, "messages": sorted(found, key=lambda m: -float(m["ts"])),
                    "has_more": False}  # fmt: skip
        if method == "users.info":
            return {"ok": True, "user": {"name": "anna", "profile": {
                "real_name": "Anna Lee", "email": "anna@northwind.example"}}}  # fmt: skip
        raise AssertionError(method)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        method = request.url.path.removeprefix("/api/")
        asked = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        return httpx2.Response(200, json=self.answer(method, asked))


@pytest.fixture
def fake(database_url: str) -> Iterator[FakeSlack]:
    """Acme's project with its Slack connection; Globex's project (another client)."""
    del database_url
    api = FakeSlack()
    before = vendor.transport
    vendor.transport = httpx2.MockTransport(api.handle)
    vault = get_vault()
    vault.store(get_settings().claude_api_key_ref, CLAUDE_API_KEY)
    vault.store("file://acme/slack", json.dumps({"vendor": "slack", "api_key": TOKEN}))
    with session_scope() as session:
        make_project(session, ACME)
        make_project(session, GLOBEX, owner="globex")
        make_instance(session, "acme-slack", type=InstanceType.VENDOR,
                      secret_ref="file://acme/slack", config={"vendor": "slack"})  # fmt: skip
    bind(ACME, "acme-slack")
    with session_scope() as session:
        agents.create_agent(session, ACME, AgentIn("Support", connections=("acme-slack",)))
        agents.create_agent(session, GLOBEX, AgentIn("Support"))
    yield api
    vendor.transport = before


def trigger(name: str, channel: str = "#support", project: str = ACME, **event: Any) -> str:
    data = RoutineIn(
        name, "support", "Answer: {{event.what}}", "event",
        event={"source": "slack", "connection": "acme-slack", "channel": channel, **event},
    )  # fmt: skip
    with session_scope() as session:
        made = routines.create_routine(session, project, data, tz="UTC")
        routines.set_paused(session, str(made.id), False, now=datetime.now(UTC))
        return str(made.id)


LOOKS = [0]


def tick() -> list[str]:
    """As the scheduler does it, a few minutes apart; what each run's message said."""
    LOOKS[0] += 1
    now = datetime.now(UTC) + timedelta(minutes=3 * LOOKS[0])
    with session_scope(commit=False) as session:
        watches = pipeline.due_watches(session, get_settings(), now)
    fetched = pipeline.fetch_all(watches)
    with session_scope() as session:
        started = routines.tick(session, get_settings(), now, fetched)
        return [str((s.run.event or {}).get("text")) for s in started if s.task is not None]


def now() -> float:
    return datetime.now(UTC).timestamp()


# --- Watching a channel ---


def test_a_new_message_runs_it_and_joins_and_its_own_posts_dont(fake: FakeSlack) -> None:
    ident = trigger("Support questions", filters={"keyword": "help"})
    assert tick() == []  # the first look: finds the channel, notes the time
    fake.post(now() + 1, "Can you help with the export?")
    fake.post(now() + 2, "", subtype="channel_join")
    fake.post(now() + 3, "Thanks, all fine")
    fake.post(now() + 4, "help, posted by the app", user=ME)
    assert tick() == ["Can you help with the export?"]
    sent = [r for r in fake.requests if r.url.path == "/api/conversations.history"]
    assert sent[0].headers["authorization"] == f"Bearer {TOKEN}"
    with session_scope(commit=False) as session:
        rows = {r.payload["text"]: r for r in session.scalars(select(TriggerEvent))}
        why = {text: row.outcomes[0]["why"] for text, row in rows.items()}
        [prompt] = [t.prompt for t in session.scalars(select(Task))]
        link = rows["Can you help with the export?"].payload["link"]
        sender = rows["Can you help with the export?"].payload["sender"]
    assert set(rows) == {"Can you help with the export?", "Thanks, all fine",
                         "help, posted by the app"}  # fmt: skip
    assert why["Thanks, all fine"] == 'it doesn\'t mention "help"'
    assert why["help, posted by the app"].startswith("the connected account did it itself")
    assert prompt == "Answer: Anna Lee in #support: Can you help with the export?"
    assert sender == "anna@northwind.example"
    assert link.startswith("https://acme-team.slack.com/archives/C1/p")
    # The member's name was looked up once, and the next look asks only for what's newer.
    assert len([r for r in fake.requests if r.url.path == "/api/users.info"]) == 1
    assert tick() == []
    del ident


def test_a_channel_the_app_isnt_in_says_how_to_invite_it(fake: FakeSlack) -> None:
    ident = trigger("Sales", channel="sales")
    assert tick() == []
    with session_scope(commit=False) as session:
        error = routines.get_routine(session, ident).state["error"]
    assert "invite" in error.lower()
    assert "/invite @Ringkeeper" in error
    fake.members["C2"] = True  # invited: the next look starts from there
    tick()
    fake.post(now() + 1, "New lead: Contoso")
    assert tick() == ["New lead: Contoso"]


def test_check_match_reads_the_channels_latest_messages(fake: FakeSlack) -> None:
    ident = trigger("Support questions", filters={"keyword": "help"})
    fake.post(now() - 30, "help: the export fails")
    fake.post(now() - 10, "lunch?")
    look = asyncio.run(routines_routes.check_match(ident))
    assert (look["found"], look["passes"]) == (True, True)
    assert look["what"] == "Anna Lee in #support: help: the export fails"


# --- Who may watch, and the app ---


def test_another_clients_project_cant_watch_this_workspace(fake: FakeSlack) -> None:
    del fake
    with pytest.raises(RuleViolationError, match="Slack connection linked to"):
        trigger("Peek", project=GLOBEX)


def test_a_channel_must_be_named(fake: FakeSlack) -> None:
    del fake
    with pytest.raises(RuleViolationError, match="which Slack channel"):
        trigger("No channel", channel="")


def test_the_app_can_only_read_and_one_link_makes_it() -> None:
    scopes = MANIFEST["oauth_config"]["scopes"]["bot"]
    assert not [s for s in scopes if s.endswith(":write") or s.startswith("chat:")]
    assert {op.level for op in SLACK.ops} == {"read"}
    asked = parse_qs(urlsplit(CREATE_APP).query)
    assert asked["new_app"] == ["1"]
    assert json.loads(asked["manifest_json"][0]) == MANIFEST
    assert SLACK.key_url == CREATE_APP
    assert "/invite @Ringkeeper" in SLACK.steps


def test_a_bad_token_says_so_on_the_test_button(fake: FakeSlack) -> None:
    fake.token_ok = False
    target = Target("acme-slack", Env.DEV, None,
                    Secret("r", json.dumps({"vendor": "slack", "api_key": TOKEN})))  # fmt: skip
    with pytest.raises(Exception, match="didn't accept the bot token"):
        asyncio.run(vendor.probe(target))


def test_only_a_bot_token_is_taken() -> None:
    for token in ("xoxp-1234567890-" + "a" * 20, "xapp-1-" + "a" * 20, "xoxb-short"):
        with pytest.raises(Exception, match="doesn't look like a Slack Bot token"):
            vendor.settings(json.dumps({"vendor": "slack", "api_key": token}))
