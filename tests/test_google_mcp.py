"""Google accounts on Google's own Workspace MCP servers (adapters.google_mcp): signed in
through the Google app's AI-agent client, Google's tools passed through as Google's, the same
approvals as any write, the daily quota counted per Google app, the switch that keeps the
account, and the app's own (REST) tools closed to agents on time."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp import Client, FastMCP
from sqlalchemy import select

from ringkeeper.adapters import google, google_mcp
from ringkeeper.adapters.base import ToolError
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Env, GoogleQuota, InstanceType
from ringkeeper.services import (
    agents,
    google_connections,
    google_oauth,
    google_quota,
    instances,
    routines,
)
from ringkeeper.services.agents import AgentIn
from ringkeeper.services.calls import run_call
from ringkeeper.services.routines import RoutineIn
from ringkeeper.services.secrets_in import CONNECTION_REF
from ringkeeper.services.triggers import pipeline
from ringkeeper.vault import get_vault
from tests.conftest import CLAUDE_API_KEY
from tests.helpers import bind, make_instance, make_project

APP_CLIENT = "1234-app.apps.googleusercontent.com"
AGENT_CLIENT = "5678-agent.apps.googleusercontent.com"
ACCESS = ["mail_read", "mail_send", "mail_drafts", "drive_files"]
PACIFIC = google_mcp.PACIFIC
INFO_REF = CONNECTION_REF.format(name="acme-info")
OLD_REF = CONNECTION_REF.format(name="acme-old")


class FakeGoogle:
    """Google's Gmail and Drive MCP servers, as an account's token reaches them."""

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.threads: list[dict[str, Any]] = []
        self.busy = False
        self.gmail: FastMCP[Any] = FastMCP("gmail")
        self.drive: FastMCP[Any] = FastMCP("drive")

        @self.gmail.tool
        def search_threads(query: str, max_results: int = 20) -> dict[str, Any]:
            """Search Gmail threads."""
            if self.busy:
                raise RuntimeError("429 Too Many Requests: quota exceeded")
            return {"threads": list(reversed(self.threads))[:max_results], "query": query}

        @self.gmail.tool
        def send_message(to: list[str], subject: str, body: str) -> dict[str, Any]:
            """Send an email."""
            self.sent.append({"to": to, "subject": subject, "body": body})
            return {"id": "sent-1"}

        @self.gmail.tool
        def create_draft(to: list[str], subject: str, body: str) -> dict[str, Any]:
            """Save a draft."""
            return {"id": "draft-1"}

        @self.drive.tool
        def search_files(query: str) -> dict[str, Any]:
            """Search Drive files."""
            return {"files": [{"id": "f1", "name": "Proposal"}]}

    def arrive(self, ident: str, sender: str, subject: str) -> None:
        self.threads.append({
            "id": f"t-{ident}", "messages": [{
                "id": ident, "snippet": f"About {subject}.", "labelIds": ["INBOX"],
                "internalDate": str(int(time.time() * 1000)),
                "payload": {"headers": [{"name": "From", "value": sender},
                                        {"name": "Subject", "value": subject}]},
            }],
        })  # fmt: skip

    def client(self, product: str, token: str) -> Client[Any]:
        self.tokens.append(token)
        return Client({"gmail": self.gmail, "drive": self.drive}[product])


@pytest.fixture
def fake(database_url: str, monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    """Acme's project with its Google account on Google's servers (acme-info), and an older
    one on the app's own tools (acme-old)."""
    del database_url
    google_fake = FakeGoogle()
    monkeypatch.setattr(google_mcp, "client_for", google_fake.client)
    settings = get_settings()
    app = google_oauth.add_app(settings, "Acme's Google Cloud", APP_CLIENT, "app-s3cret")
    google_oauth.set_agent_client(settings, app.id, AGENT_CLIENT, "agent-s3cret")
    later = int(time.time()) + 3600
    vault = get_vault()
    vault.store(INFO_REF, json.dumps({
        "email": "info@acme.example", "refresh_token": "r-agent", "access_token": "a-agent",
        "expires_at": later, "app": app.id, "via": "agent",
        "rest": {"refresh_token": "r-app", "access_token": "a-app", "expires_at": later,
                 "app": app.id},
    }))  # fmt: skip
    vault.store(OLD_REF, json.dumps({
        "email": "old@acme.example", "refresh_token": "r-old", "access_token": "a-old",
        "expires_at": later, "app": app.id,
    }))  # fmt: skip
    with session_scope() as session:
        make_project(session, "acme-web")
        make_instance(session, "acme-info", type=InstanceType.GOOGLE, secret_ref=INFO_REF,
                      config={"email": "info@acme.example", "access": ACCESS, "app": app.id,
                              "route": "mcp"})  # fmt: skip
        old = {"email": "old@acme.example", "access": ACCESS, "app": app.id}
        make_instance(session, "acme-old", type=InstanceType.GOOGLE, secret_ref=OLD_REF,
                      config=old)  # fmt: skip
    bind("acme-web", "acme-info")
    bind("acme-web", "acme-old")
    return google_fake


def call(tool: str, instance: str, **args: Any) -> Any:
    caller = Caller("acme-web", "session-1", "token-1")
    return asyncio.run(
        run_call(ToolCall(caller, InstanceType.GOOGLE, tool, instance, args), get_vault())
    )


# --- Google's tools, as Google's ---


def test_google_s_tools_are_listed_and_called_as_google_s(fake: FakeGoogle) -> None:
    listed = call("google_tools", "acme-info", product="gmail")
    assert listed["from"] == "Google's Gmail MCP server (gmailmcp.googleapis.com)"
    runs = {t["name"]: t["runs"] for t in listed["tools"]}
    assert runs == {"search_threads": "without asking", "send_message": "after the user approves",
                    "create_draft": "after the user approves"}  # fmt: skip
    fake.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal")
    found = call("call_google_tool", "acme-info", product="gmail", name="search_threads",
                 arguments={"query": "newer_than:1d"})  # fmt: skip
    assert found["from"].startswith("Google's Gmail MCP server")
    assert found["structured"]["threads"][0]["id"] == "t-m1"
    assert set(fake.tokens) == {"a-agent"}  # the account's AI-agent sign-in, nothing else


def test_a_send_waits_for_approval_and_a_draft_runs(fake: FakeGoogle) -> None:
    email = {"to": ["anna@northwind.example"], "subject": "Hi", "body": "Hello"}
    held = call("call_google_tool", "acme-info", product="gmail", name="send_message",
                arguments=email)  # fmt: skip
    assert held["status"] == "held_for_approval"
    assert fake.sent == []
    draft = call("call_google_tool", "acme-info", product="gmail", name="create_draft",
                 arguments=email)  # fmt: skip
    assert draft["structured"] == {"id": "draft-1"}


def test_each_account_sees_only_the_tools_it_can_use(fake: FakeGoogle) -> None:
    on_mcp = {"route": "mcp", "access": ACCESS}
    on_rest = {"access": ACCESS}
    offers = google.ADAPTER.offers
    assert offers is not None
    assert offers(on_mcp, "call_google_tool")
    assert not offers(on_mcp, "search_mail")
    assert offers(on_rest, "search_mail")
    assert not offers(on_rest, "call_google_tool")
    with pytest.raises(ToolError, match="on Google's own servers"):
        call("search_mail", "acme-info", query="invoice")
    with pytest.raises(ToolError, match="isn't on Google's own servers yet"):
        call("google_tools", "acme-old", product="gmail")


def test_a_product_the_account_wasnt_given_is_refused(fake: FakeGoogle) -> None:
    with pytest.raises(ToolError, match="wasn't given access to Calendar"):
        call("google_tools", "acme-info", product="calendar")


# --- The app's own tools, for agents, until Google's date ---


def test_rest_for_agents_closes_at_the_end_of_jan_31_pacific() -> None:
    legacy = {"access": ACCESS}
    last_minute = datetime(2027, 1, 31, 23, 59, tzinfo=PACIFIC)
    assert google_mcp.rest_refusal(legacy, last_minute) is None
    after = datetime(2027, 2, 1, 0, 0, tzinfo=PACIFIC)
    assert "Switch to Google's servers" in str(google_mcp.rest_refusal(legacy, after))
    new_setup = {"access": ACCESS, "rest_for_agents": False}
    assert google_mcp.rest_refusal(new_setup, last_minute) is not None


def test_until_then_an_older_account_still_works_for_agents(
    fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    del fake
    monkeypatch.setattr(google_mcp, "REST_CUTOFF", datetime.now(UTC) - timedelta(seconds=1))
    with pytest.raises(ToolError, match="Google's rules send AI agents"):
        call("search_mail", "acme-old", query="invoice")


# --- The daily quota, per Google app ---


def test_the_quota_counts_per_app_and_product_and_warns_at_80(fake: FakeGoogle) -> None:
    del fake
    app = "acme-s-google-cloud"
    noon = datetime(2027, 3, 3, 12, 0, tzinfo=PACIFIC)
    with session_scope() as session:
        session.add(GoogleQuota(app=app, product="gmail", day=google_quota.day_of(noon), used=3990))
    with session_scope() as session:
        took = google_quota.take_now(session, app, "gmail", 10, noon)
        assert took.note is not None
        assert "4,000 of today's 5,000 Google Gmail requests" in took.note
        drive = google_quota.take_now(session, app, "drive", 1, noon)
        assert drive.note is None  # each product has its own 5,000


def test_past_the_quota_nothing_is_sent_and_the_model_hears_when_it_resets(
    fake: FakeGoogle,
) -> None:
    with session_scope(commit=False) as session:
        app = str(instances.get_instance(session, "acme-info").config["app"])
    now = datetime.now(UTC)
    with session_scope() as session:
        session.add(GoogleQuota(app=app, product="gmail", day=google_quota.day_of(now),
                                used=google_quota.LIMIT - 5))  # fmt: skip
    answer = call("call_google_tool", "acme-info", product="gmail", name="search_threads",
                  arguments={"query": "x"})  # fmt: skip
    assert answer["throttled"] is True
    assert answer["resets_at"] == google_quota.resets_at(now).isoformat()
    assert fake.tokens == []  # not sent to Google


def test_google_s_own_throttling_reaches_the_model_as_plain_data(fake: FakeGoogle) -> None:
    fake.busy = True
    answer = call("call_google_tool", "acme-info", product="gmail", name="search_threads",
                  arguments={"query": "x"})  # fmt: skip
    assert answer["throttled"] is True
    assert "Google said" in answer["says"]
    with session_scope(commit=False) as session:
        app = str(instances.get_instance(session, "acme-info").config["app"])
        used = google_quota.today(session)[app]["gmail"]
    assert used == google_quota.LIMIT  # nothing more until it resets


def test_the_quota_day_resets_at_midnight_pacific() -> None:
    evening = datetime(2027, 3, 3, 23, 30, tzinfo=PACIFIC)
    assert google_quota.resets_at(evening) == datetime(2027, 3, 4, 8, 0, tzinfo=UTC)
    assert google_quota.day_of(evening) == "2027-03-03"


# --- Signing in, and the switch ---


def test_the_agent_client_is_its_own_and_signs_in_on_the_fixed_address() -> None:
    settings = get_settings()
    app = google_oauth.add_app(settings, "Globex Cloud", "9-g.apps.googleusercontent.com", "s")
    with pytest.raises(google_oauth.SignInError, match="Add the AI-agent client"):
        google_oauth.start(settings, "http://127.0.0.1:1/x", ["mail_read"], {}, app.id, agent=True)
    with pytest.raises(RuleViolationError, match="separate one for AI agents"):
        google_oauth.set_agent_client(settings, app.id, app.client_id, "s")
    google_oauth.set_agent_client(settings, app.id, "10-a.apps.googleusercontent.com", "s2")
    url = google_oauth.start(settings, "http://127.0.0.1:17845/oauth/callback", ["mail_read"],
                             {}, app.id, agent=True)  # fmt: skip
    asked = parse_qs(urlsplit(url).query)
    assert asked["client_id"] == ["10-a.apps.googleusercontent.com"]
    assert asked["redirect_uri"] == ["http://127.0.0.1:17845/oauth/callback"]


def test_the_switch_keeps_the_account_and_its_app_s_own_sign_in(fake: FakeGoogle) -> None:
    del fake
    settings = get_settings()
    with session_scope(commit=False) as session:
        before = instances.get_instance(session, "acme-old")
        app_id, owner = str(before.config["app"]), before.owner
    found = google_oauth.Pending("http://127.0.0.1:17845/oauth/callback", "v", ACCESS,
                                 {"replace": "acme-old"}, app_id, agent=True)  # fmt: skip
    new = json.dumps({"email": "old@acme.example", "refresh_token": "r-new-agent",
                      "access_token": "a-new", "expires_at": int(time.time()) + 3600,
                      "app": app_id, "via": "agent"})  # fmt: skip
    with session_scope() as session:
        name = google_connections._store(  # pyright: ignore[reportPrivateUsage]
            session, settings, found, new, "old@acme.example", ACCESS
        )
    assert name == "acme-old"
    with session_scope(commit=False) as session:
        after = instances.get_instance(session, "acme-old")
        assert (after.owner, after.config["app"], after.config["route"]) == (owner, app_id, "mcp")
        secret = json.loads(get_vault().resolve(after.secret_ref).reveal())
    assert secret["via"] == "agent"
    assert secret["rest"]["refresh_token"] == "r-old"  # kept for backups
    rest = json.loads(google_oauth.resolve_rest(settings, get_vault(), "acme-old",
                                                OLD_REF).reveal())  # fmt: skip
    assert rest["access_token"] == "a-old"


def test_an_agent_only_account_cant_hold_backups(fake: FakeGoogle) -> None:
    del fake
    get_vault().store("file://acme/agent-only", json.dumps({
        "email": "a@acme.example", "refresh_token": "r", "access_token": "a",
        "expires_at": int(time.time()) + 3600, "app": "x", "via": "agent",
    }))  # fmt: skip
    with pytest.raises(google_oauth.SignInError, match="for AI agents only"):
        google_oauth.resolve_rest(get_settings(), get_vault(), "agent-only",
                                  "file://acme/agent-only")  # fmt: skip


def test_the_quota_shows_per_client(fake: FakeGoogle) -> None:
    call("call_google_tool", "acme-info", product="gmail", name="search_threads",
         arguments={"query": "x"})  # fmt: skip
    with session_scope(commit=False) as session:
        rows = google_quota.by_client(session)
    [row] = rows
    assert (row["connection"], row["today"]["gmail"]) == ("acme-info", 10)
    assert row["warn"] is False


def test_it_is_all_in_the_database_not_a_file(fake: FakeGoogle) -> None:
    call("call_google_tool", "acme-info", product="drive", name="search_files",
         arguments={"query": "Proposal"})  # fmt: skip
    with session_scope(commit=False) as session:
        assert [r.product for r in session.scalars(select(GoogleQuota))] == ["drive"]
    assert Env.DEV  # the accounts above are never "prod": every write asks anyway


# --- A Gmail routine on Google's servers ---


def test_a_gmail_routine_on_google_s_servers_runs_once_on_new_mail(fake: FakeGoogle) -> None:
    get_vault().store(get_settings().claude_api_key_ref, CLAUDE_API_KEY)
    with session_scope() as session:
        agents.create_agent(session, "acme-web", AgentIn("Mailer", connections=("acme-info",)))
        made = routines.create_routine(session, "acme-web", RoutineIn(
            "Replies", "mailer", "Reply to: {{event.what}}", "event",
            event={"source": "gmail", "connection": "acme-info"}), tz="UTC")  # fmt: skip
        routines.set_paused(session, str(made.id), False)
    start = datetime.now(UTC)

    def tick(at: datetime) -> list[str]:
        with session_scope(commit=False) as session:
            watches = pipeline.due_watches(session, get_settings(), at)
        fetched = pipeline.fetch_all(watches)
        with session_scope() as session:
            started = routines.tick(session, get_settings(), at, fetched)
            return [str((s.run.event or {}).get("message_id")) for s in started if s.task]

    assert tick(start) == []  # the first look on Google's servers: from here on
    fake.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal")
    fake.arrive("m2", "Acme <info@acme.example>", "Our own reply")
    assert tick(start + timedelta(minutes=3)) == []  # every 10 minutes there, not 2
    assert tick(start + timedelta(minutes=11)) == ["m1"]  # its own mail isn't news
    assert tick(start + timedelta(minutes=22)) == []  # once
