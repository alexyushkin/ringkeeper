"""Google accounts on Google's own Workspace MCP servers (adapters.google_mcp): signed in
through the Google app's AI-agent client, Google's tools passed through as Google's, the same
approvals as any write, the daily quota counted per Google app, the switch that keeps the
account, and the app's own (REST) tools closed to agents on time."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp import Client, Context, FastMCP
from mcp import types as mcp_types
from sqlalchemy import select

from ringkeeper.adapters import google, google_mcp
from ringkeeper.adapters.base import ToolError
from ringkeeper.calls import Caller, ToolCall
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Env, GoogleQuota, InstanceType, Setting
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

    def client(self, product: str, token: str, target: Any = None) -> Client[Any]:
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
                      title="Acme's Google (info@acme.example)",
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
    assert listed["from"] == (
        "Acme's Google (info@acme.example)'s Gmail: Google's own tool (gmailmcp.googleapis.com), "
        "passed through unchanged by Ringkeeper"
    )
    runs = {t["name"]: t["runs"] for t in listed["tools"]}
    assert runs == {"search_threads": "without asking", "send_message": "after the user approves",
                    "create_draft": "after the user approves"}  # fmt: skip
    fake.arrive("m1", "Anna <anna@northwind.example>", "Re: the proposal")
    found = call("call_google_tool", "acme-info", product="gmail", name="search_threads",
                 arguments={"query": "newer_than:1d"})  # fmt: skip
    assert "Gmail: Google's own tool" in found["from"]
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


def test_rest_for_agents_closes_at_the_end_of_jan_31_pacific(fake: FakeGoogle) -> None:
    del fake
    legacy = {"access": ACCESS}
    last_minute = datetime(2027, 1, 31, 23, 59, tzinfo=PACIFIC)
    assert google_mcp.rest_refusal(legacy, last_minute) is None
    after = datetime(2027, 2, 1, 0, 0, tzinfo=PACIFIC)
    assert "Switch to Google's servers" in str(google_mcp.rest_refusal(legacy, after))


@pytest.mark.parametrize(("before", "allowed"), [(True, True), (False, False)])
def test_rest_for_agents_is_only_for_a_computer_set_up_before(
    fake: FakeGoogle, before: bool, allowed: bool
) -> None:
    """As in Ringkeeper Connect: decided once, when this version first runs (migration 0049)."""
    del fake
    with session_scope() as session:
        session.merge(Setting(key=google_mcp.REST_SETTING, value={"on": before}))
    google_mcp.forget_rest_setting()
    last_minute = datetime(2027, 1, 31, 23, 59, tzinfo=PACIFIC)
    assert (google_mcp.rest_refusal({"access": ACCESS}, last_minute) is None) is allowed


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
        assert "4,000 of today's free 5,000 Google Gmail requests" in took.note
        drive = google_quota.take_now(session, app, "drive", 1, noon)
        assert drive.note is None  # each product has its own 5,000


def test_past_the_free_quota_calls_still_go_and_say_so(fake: FakeGoogle) -> None:
    """Counted, never stopped: the Google app may be on Google's paid tier. Google decides."""
    with session_scope(commit=False) as session:
        app = str(instances.get_instance(session, "acme-info").config["app"])
    now = datetime.now(UTC)
    with session_scope() as session:
        session.add(GoogleQuota(app=app, product="gmail", day=google_quota.day_of(now),
                                used=google_quota.LIMIT - 5))  # fmt: skip
    answer = call("call_google_tool", "acme-info", product="gmail", name="search_threads",
                  arguments={"query": "x"})  # fmt: skip
    assert "throttled" not in answer
    assert "past Google's free 5,000" in answer["quota"]
    assert fake.tokens == ["a-agent"]  # it went to Google


def test_google_s_own_throttling_reaches_the_model_as_plain_data(fake: FakeGoogle) -> None:
    fake.busy = True
    answer = call("call_google_tool", "acme-info", product="gmail", name="search_threads",
                  arguments={"query": "x"})  # fmt: skip
    assert answer["throttled"] is True
    assert answer["limit"] == "Google's daily limit for Gmail on this Google app"
    assert "Google said" in answer["says"]
    assert answer["resets_at"] == google_quota.resets_at(datetime.now(UTC)).isoformat()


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


# --- Like Ringkeeper Connect ---


def test_an_app_made_for_ai_tools_signs_in_through_its_own_client() -> None:
    """Connect's Google apps marked for AI tools are one client: so here."""
    settings = get_settings()
    app = google_oauth.add_app(settings, "Initech Cloud", "11-ai.apps.googleusercontent.com", "s",
                               made_for_ai=True)  # fmt: skip
    assert app.has_agent
    url = google_oauth.start(settings, "http://127.0.0.1:17845/oauth/callback", ["mail_read"],
                             {}, app.id, agent=True)  # fmt: skip
    assert parse_qs(urlsplit(url).query)["client_id"] == ["11-ai.apps.googleusercontent.com"]
    with pytest.raises(RuleViolationError, match="made for AI tools already"):
        google_oauth.set_agent_client(settings, app.id, "12-x.apps.googleusercontent.com", "s")


def test_chat_and_tasks_read_only_by_name() -> None:
    assert google_mcp.reads("chat", "list_messages")
    assert google_mcp.reads("tasks", "search_tasks")
    assert not google_mcp.reads("chat", "send_message")
    assert not google_mcp.reads("gmail", "list_secret_things")  # Gmail's reads are listed


def test_google_s_own_approval_form_is_put_to_the_owner(
    fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google's /mcp/v1 asks before it sends: the owner answers, like any server's question."""
    from ringkeeper.adapters.base import Target  # noqa: PLC0415
    from ringkeeper.services import tool_questions  # noqa: PLC0415

    sure = {"type": "object", "properties": {"sure": {"type": "boolean", "title": "Sure?"}},
            "required": ["sure"]}  # fmt: skip

    @fake.gmail.tool
    async def forward(ctx: Context, to: str) -> str | mcp_types.InputRequiredResult:
        """Forward a message (Google asks first, as its /mcp/v1 servers do)."""
        answers = ctx.input_responses
        if not answers:
            ask = mcp_types.ElicitRequest(params=mcp_types.ElicitRequestFormParams(
                message=f"Forward this message to {to}?", requested_schema=sure))  # fmt: skip
            return mcp_types.InputRequiredResult(input_requests={"confirm": ask})
        return str(cast(Any, answers["confirm"]).action)

    asked: list[str] = []

    async def owner_answers(title: str, project: Any, message: str, *rest: Any, **kw: Any) -> Any:
        asked.append(f"{title}: {message}")
        return tool_questions.Outcome("accept", {"sure": True})

    monkeypatch.setattr(tool_questions, "ask", owner_answers)
    real = fake.client

    def with_asker(product: str, token: str, target: Any = None) -> Client[Any]:
        client = real(product, token, target)
        return Client(client.transport, elicitation_handler=google_mcp._asker(target))  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(google_mcp, "client_for", with_asker)
    target = Target("acme-info", Env.DEV, None, get_vault().resolve(INFO_REF),
                    {"title": "Acme's Google", "access": ACCESS, "route": "mcp",
                     "app": "acme-s-google-cloud"}, project="acme-web")  # fmt: skip
    done = asyncio.run(google_mcp.call_google_tool(target, "gmail", "forward",
                                                   {"to": "anna@northwind.example"}))  # fmt: skip
    assert done["text"] == "accept"
    assert asked == ["Acme's Google: Forward this message to anna@northwind.example?"]


# --- Where each result came from (services.call_source): the Board's 30-day rule ---


def through_the_gateway(
    monkeypatch: pytest.MonkeyPatch, tool: str, **args: Any
) -> mcp_types.CallToolResult:
    """One call over MCP, as an agent makes it, through every middleware."""
    from ringkeeper.adapters import ADAPTERS  # noqa: PLC0415
    from ringkeeper.gateway import app as gateway_app  # noqa: PLC0415

    caller = Caller("acme-web", "session-1", "token-1")
    monkeypatch.setattr(gateway_app, "current_caller", lambda: caller)
    server = gateway_app.build_server(ADAPTERS[InstanceType.GOOGLE], get_vault())

    async def go() -> mcp_types.CallToolResult:
        async with Client(server) as client:
            answer = await client.call_tool_mcp(tool, args)
        return answer

    return asyncio.run(go())


def source_of(answer: mcp_types.CallToolResult) -> dict[str, Any]:
    meta = answer.meta or {}
    return cast(dict[str, Any], meta["ringkeeper/source"])


ACME_GMAIL = {"client": "acme", "connection": "acme-info", "product": "gmail", "workspace": True}


def test_a_result_says_whose_google_workspace_data_it_is(
    fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = through_the_gateway(monkeypatch, "call_google_tool", instance="acme-info",
                                 product="gmail", name="search_threads",
                                 arguments={"query": "invoice"})  # fmt: skip
    assert not answer.is_error
    assert source_of(answer) == ACME_GMAIL
    assert fake.tokens == ["a-agent"]


def test_google_s_throttling_says_where_it_came_from_too(
    fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.busy = True
    answer = through_the_gateway(monkeypatch, "call_google_tool", instance="acme-info",
                                 product="gmail", name="search_threads",
                                 arguments={"query": "x"})  # fmt: skip
    assert "throttled" in json.dumps(answer.structured_content)
    assert source_of(answer) == ACME_GMAIL


def test_errors_and_refusals_say_where_they_came_from(
    fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    del fake
    refused = through_the_gateway(monkeypatch, "call_google_tool", instance="nope",
                                  product="drive", name="search_files", arguments={})  # fmt: skip
    assert refused.is_error
    assert source_of(refused) == {"client": "acme", "connection": None, "product": "drive",
                                  "workspace": True}  # fmt: skip
    wrong = through_the_gateway(
        monkeypatch, "call_google_tool", instance="acme-info", product="gmail"
    )  # no tool named: the arguments don't fit
    assert wrong.is_error
    assert source_of(wrong)["workspace"] is True
    # Ringkeeper's own Google tools, before February: Gmail all the same.
    old = through_the_gateway(monkeypatch, "search_mail", instance="acme-old", query="x")
    assert source_of(old)["product"] == "gmail"
    assert source_of(old)["workspace"] is True


@pytest.mark.parametrize(
    ("service", "tool", "args", "said"),
    [
        (InstanceType.GOOGLE, "google_tools", {"product": "calendar"}, ("calendar", True)),
        (InstanceType.GOOGLE, "read_doc", {}, ("docs", True)),
        (InstanceType.GOOGLE, "analytics_report", {}, ("analytics", False)),
        (InstanceType.GMAIL, "search_mail", {}, ("gmail", True)),
        (InstanceType.SUPABASE, "run_sql", {}, ("supabase", False)),
        (None, "about", {}, ("ringkeeper", False)),
    ],
)
def test_which_products_are_workspace_data(
    service: InstanceType | None, tool: str, args: dict[str, Any], said: tuple[str, bool]
) -> None:
    from ringkeeper.services import call_source  # noqa: PLC0415

    assert call_source.product_of(service, tool, args) == said


def test_a_session_given_workspace_content_is_noted_for_its_30_days(
    fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """services.workspace_retention takes what such a session left after 30 days."""
    from ringkeeper.models import WorkspaceRead  # noqa: PLC0415

    del fake
    through_the_gateway(monkeypatch, "call_google_tool", instance="acme-info", product="gmail",
                        name="search_threads", arguments={"query": "x"})  # fmt: skip
    through_the_gateway(monkeypatch, "list_instances")  # no Workspace content: not noted
    with session_scope(commit=False) as session:
        reads = session.execute(select(WorkspaceRead.session_id, WorkspaceRead.connection))
        assert reads.tuples().all() == [("session-1", "acme-info")]
