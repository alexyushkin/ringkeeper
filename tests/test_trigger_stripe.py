"""Stripe events as a trigger (services.triggers.sources.stripe): read through the gateway with
a restricted key that only reads events, every event written once, and a server's signed
webhook landing in the same log, so an event that comes both ways runs a routine once."""

import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ringkeeper.adapters import vendor
from ringkeeper.adapters.base import ToolError
from ringkeeper.adapters.vendors.payments import STRIPE_EVENTS
from ringkeeper.api.app import create_app
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import NotFoundError, RuleViolationError
from ringkeeper.models import Env, Instance, InstanceType, RoutineRun, Task, TriggerEvent
from ringkeeper.services import agents, routines
from ringkeeper.services.agents import AgentIn
from ringkeeper.services.routines import RoutineIn
from ringkeeper.services.triggers import pipeline
from ringkeeper.services.triggers.filters import verdict
from ringkeeper.services.triggers.sources import stripe
from ringkeeper.vault import get_vault
from tests.conftest import CLAUDE_API_KEY
from tests.helpers import bind, make_instance, make_project

ACME, GLOBEX = "acme-web", "globex-portal"
KEY = "rk_test_" + "a1B2c3D4e5" * 3
SIGNING = "whsec_" + "Zx9Yw8Vu7T" * 3
REF = "file://acme/stripe-events"


class FakeStripe:
    """Stripe's /v1/events, newest first, as the restricted key sees it."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.requests: list[httpx2.Request] = []

    def add(self, ident: str, kind: str, created: int, **thing: Any) -> dict[str, Any]:
        event = {
            "id": ident, "object": "event", "type": kind, "created": created, "livemode": False,
            "data": {"object": {"object": kind.split(".", maxsplit=1)[0], "id": f"obj_{ident}",
                                **thing}},
        }  # fmt: skip
        self.events.append(event)
        return event

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        assert request.url.path == "/v1/events"
        since = int(request.url.params.get("created[gte]") or 0)
        found = sorted(
            (e for e in self.events if e["created"] >= since), key=lambda e: -e["created"]
        )
        return httpx2.Response(200, json={"object": "list", "data": found, "has_more": False})


@pytest.fixture
def fake(database_url: str) -> Iterator[FakeStripe]:
    """Acme's project with its Stripe events connection; Globex's project (another client)."""
    del database_url
    api = FakeStripe()
    before = vendor.transport
    vendor.transport = httpx2.MockTransport(api.handle)
    vault = get_vault()
    vault.store(get_settings().claude_api_key_ref, CLAUDE_API_KEY)
    secret = {"vendor": "stripe_events", "api_key": KEY, "webhook_secret": SIGNING}
    vault.store(REF, json.dumps(secret))
    with session_scope() as session:
        make_project(session, ACME)
        make_project(session, GLOBEX, owner="globex")
        make_instance(session, "acme-stripe", type=InstanceType.VENDOR, secret_ref=REF,
                      config={"vendor": "stripe_events"})  # fmt: skip
    bind(ACME, "acme-stripe")
    with session_scope() as session:
        agents.create_agent(session, ACME, AgentIn("Billing", connections=("acme-stripe",)))
        agents.create_agent(session, GLOBEX, AgentIn("Billing"))
    yield api
    vendor.transport = before


def trigger(name: str, project: str = ACME, **filters: Any) -> str:
    data = RoutineIn(
        name, "billing", "Thank them: {{event.what}}", "event",
        event={"source": "stripe", "connection": "acme-stripe", "filters": filters},
    )  # fmt: skip
    with session_scope() as session:
        made = routines.create_routine(session, project, data, tz="UTC")
        routines.set_paused(session, str(made.id), False, now=datetime.now(UTC))
        return str(made.id)


LOOKS = [0]


def tick() -> list[str]:
    """As the scheduler does it, each a few minutes after the last; the Stripe events each
    run started on."""
    LOOKS[0] += 1
    now = datetime.now(UTC) + timedelta(minutes=3 * LOOKS[0])
    with session_scope(commit=False) as session:
        watches = pipeline.due_watches(session, get_settings(), now)
    fetched = pipeline.fetch_all(watches)
    with session_scope() as session:
        started = routines.tick(session, get_settings(), now, fetched)
        return [str((s.run.event or {}).get("link", "")).rsplit("/", 1)[-1]
                for s in started if s.task is not None]  # fmt: skip


def signed(body: bytes, secret: str = SIGNING, stamp: int | None = None) -> str:
    stamp = int(time.time()) if stamp is None else stamp
    mac = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={mac}"


def connection_id() -> str:
    with session_scope(commit=False) as session:
        found = session.scalars(select(Instance).where(Instance.name == "acme-stripe")).one()
        return str(found.id)


# --- Polling ---


def test_an_invoice_paid_runs_the_routine_and_other_events_dont(fake: FakeStripe) -> None:
    paid = trigger("Paid invoices", event_type="invoice.paid", amount_over=100)
    assert tick() == []  # the first look: from here on, nothing is asked for yet
    assert fake.requests == []
    now = int(time.time())
    fake.add("evt_1", "invoice.paid", now, amount_paid=12500, currency="usd",
             customer_email="anna@northwind.example", number="INV-7")  # fmt: skip
    fake.add("evt_2", "customer.created", now, email="bo@contoso.example")
    fake.add("evt_3", "invoice.paid", now, amount_paid=5000, currency="usd")
    assert tick() == ["evt_1"]
    [sent] = fake.requests
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert int(sent.url.params["created[gte]"]) <= now
    with session_scope(commit=False) as session:
        why = {r.external_id: r.outcomes[0]["why"] for r in session.scalars(select(TriggerEvent))}
        [prompt] = [t.prompt for t in session.scalars(select(Task))]
        [routine_id] = [str(r.routine_id) for r in session.scalars(select(RoutineRun))]
    assert routine_id == paid
    assert prompt == "Thank them: An invoice was paid: 125 USD, anna@northwind.example."
    assert why["evt_2"] == "it's customer.created, not invoice.paid"
    assert why["evt_3"] == "the amount (50) isn't over 100"
    # Looked at again: the same second is asked for again, and nothing runs twice.
    assert tick() == []
    assert len(fake.requests) == 2


def test_a_signed_webhook_and_a_look_find_one_event_and_run_once(fake: FakeStripe) -> None:
    trigger("Every event")
    tick()
    event = fake.add("evt_9", "charge.refunded", int(time.time()), amount=2000, currency="eur")
    body = json.dumps(event).encode()
    with TestClient(create_app()) as outside:  # no sign-in: Stripe's signature is the check
        path = f"/hooks/stripe/{connection_id()}/events"
        sent = outside.post(path, content=body, headers={"Stripe-Signature": signed(body)})
        assert sent.status_code == 202, sent.text
        assert sent.json() == {"started": 1}
        again = outside.post(path, content=body, headers={"Stripe-Signature": signed(body)})
        assert again.json() == {"started": 0}
        forged = outside.post(
            path, content=body, headers={"Stripe-Signature": signed(body, "whsec_x")}
        )
        assert forged.status_code == 404
        unsigned = outside.post(path, content=body)
        assert unsigned.status_code == 404
        elsewhere = outside.post("/hooks/stripe/not-a-connection/events", content=body,
                                 headers={"Stripe-Signature": signed(body)})  # fmt: skip
        assert elsewhere.status_code == 404
    assert tick() == []  # the look finds it in the log already
    with session_scope(commit=False) as session:
        assert len(session.scalars(select(RoutineRun)).all()) == 1


def test_a_webhook_without_a_signing_secret_saved_is_refused(fake: FakeStripe) -> None:
    get_vault().store(REF, json.dumps({"vendor": "stripe_events", "api_key": KEY}))
    body = json.dumps(fake.add("evt_1", "invoice.paid", int(time.time()))).encode()
    with session_scope() as session, pytest.raises(NotFoundError):
        pipeline.pushed(session, get_settings(), "stripe", connection_id(), body,
                        signed(body), datetime.now(UTC))  # fmt: skip


# --- Who may watch ---


def test_another_clients_project_cant_watch_this_stripe_account(fake: FakeStripe) -> None:
    del fake
    with pytest.raises(RuleViolationError, match="Stripe events connection linked to"):
        trigger("Peek", project=GLOBEX)


def test_only_a_stripe_events_connection_will_do(fake: FakeStripe) -> None:
    del fake
    get_vault().store("file://acme/clerk", json.dumps({"vendor": "clerk", "api_key": "sk_test_x"}))
    with session_scope() as session:
        make_instance(session, "acme-clerk", type=InstanceType.VENDOR,
                      secret_ref="file://acme/clerk", config={"vendor": "clerk"})  # fmt: skip
    bind(ACME, "acme-clerk")
    data = RoutineIn("Wrong", "billing", "x", "event",
                     event={"source": "stripe", "connection": "acme-clerk"})  # fmt: skip
    with session_scope() as session, pytest.raises(RuleViolationError):
        routines.create_routine(session, ACME, data, tz="UTC")


def test_a_watch_never_runs_an_operation_that_changes_something() -> None:
    assert pipeline.only_reads(InstanceType.VENDOR, "call_operation",
                           {"operation": "stripe_events.list_events"})  # fmt: skip
    assert not pipeline.only_reads(InstanceType.VENDOR, "call_operation",
                               {"operation": "lemonsqueezy.refund_order"})  # fmt: skip
    assert not pipeline.only_reads(InstanceType.VENDOR, "call_operation", {"operation": "nope"})


# --- The key ---


@pytest.mark.parametrize(
    "key",
    ["sk_test_" + "a" * 24, "sk_live_" + "a" * 24, "pk_live_" + "a" * 24, "rk_test_short"],
)
def test_only_a_restricted_key_is_taken(key: str) -> None:
    with pytest.raises(ToolError, match="doesn't look like a Stripe events Restricted key"):
        vendor.settings(json.dumps({"vendor": "stripe_events", "api_key": key}))


def test_a_live_key_is_live_data() -> None:
    live = json.dumps({"vendor": "stripe_events", "api_key": "rk_live_" + "b" * 24})
    with pytest.raises(ToolError, match="production"):
        vendor.check_env(live, Env.DEV)
    vendor.check_env(live, Env.PROD)


def test_the_tile_says_where_the_key_is_made_and_can_only_read() -> None:
    assert STRIPE_EVENTS.key_url == "https://dashboard.stripe.com/apikeys/create"
    assert "Events to Read" in STRIPE_EVENTS.steps
    assert {op.level for op in STRIPE_EVENTS.ops} == {"read"}


# --- What an event says, and its signature ---


def test_an_event_reads_plainly() -> None:
    raw = {
        "id": "evt_5", "type": "payment_intent.payment_failed", "created": 1_790_000_000,
        "livemode": True,
        "data": {"object": {"object": "payment_intent", "id": "pi_1", "amount": 5000,
                            "currency": "jpy", "receipt_email": "kai@contoso.example"}},
    }  # fmt: skip
    event = stripe.normalize(raw)
    assert event.type == "payment_intent.payment_failed"
    assert event.external_id == "evt_5"
    assert event.fields["what"] == "A payment failed: 5,000 JPY, kai@contoso.example."
    assert event.fields["amount"] == 5000  # yen have no cents
    assert event.fields["link"] == "https://dashboard.stripe.com/events/evt_5"
    assert verdict({"event_type": "payment_intent.*", "sender": "@contoso.example"},
                   event.fields).passed  # fmt: skip
    assert not verdict({"event_type": "invoice.*"}, event.fields).passed


def test_a_signature_is_checked_for_its_secret_and_its_age() -> None:
    body = b'{"id": "evt_1"}'
    assert stripe.verify_webhook(body, signed(body), SIGNING)
    assert stripe.verify_webhook(body, f"{signed(body)},v1=00", SIGNING)  # a rolled secret
    assert not stripe.verify_webhook(body, signed(body, "whsec_other"), SIGNING)
    assert not stripe.verify_webhook(b'{"id": "evt_2"}', signed(body), SIGNING)
    old = int(time.time()) - 600
    assert not stripe.verify_webhook(body, signed(body, stamp=old), SIGNING)
    assert not stripe.verify_webhook(body, "v1=abc", SIGNING)
    assert not stripe.verify_webhook(body, "", SIGNING)
