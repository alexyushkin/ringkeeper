"""Stripe: each new event in the client's Stripe account (invoice.paid, a payment failed, a new
customer), read with a restricted key that may only read events (adapters.vendors.payments).

Each look asks for events created since the last one, newest first, a page at a time, and
keeps the ids it saw: Stripe counts time in whole seconds, so the last second is asked for
again. The first look only notes the time. A server that Stripe can reach may also be sent
each event as it happens (verify_webhook): it lands in the same log, under the same key, so
an event that comes both ways runs a routine once.
"""

import hashlib
import hmac
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON
from ringkeeper.adapters.vendor import WHOLE_CURRENCIES
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Instance, InstanceType, Project
from ringkeeper.services.triggers.base import SEEN_KEPT, Event, Polled, Read

NAME = "stripe"
KIND: InstanceType | None = InstanceType.VENDOR
WORDS = "a Stripe events"
VENDOR = "stripe_events"
PAGE = 100
PAGES = 5
SIGNATURE_AGE = 300  # seconds: Stripe's own libraries allow five minutes

WHAT = {
    "invoice.paid": "An invoice was paid",
    "invoice.payment_failed": "An invoice payment failed",
    "invoice.finalized": "An invoice was sent",
    "payment_intent.succeeded": "A payment went through",
    "payment_intent.payment_failed": "A payment failed",
    "charge.succeeded": "A payment went through",
    "charge.failed": "A payment failed",
    "charge.refunded": "A payment was refunded",
    "charge.dispute.created": "A payment was disputed",
    "checkout.session.completed": "A checkout was completed",
    "customer.created": "A new customer",
    "customer.subscription.created": "A new subscription",
    "customer.subscription.deleted": "A subscription was canceled",
}
AMOUNTS = ("amount_paid", "amount_received", "amount_total", "amount", "amount_due")
EMAILS = ("customer_email", "receipt_email", "billing_details.email", "customer_details.email",
          "email")  # fmt: skip
NAMES = ("customer_name", "billing_details.name", "customer_details.name", "name")


def scope(config: Mapping[str, Any]) -> str:
    return ""


def owns(instance: Instance) -> bool:
    """A Stripe events connection (a business-system connection for that vendor)."""
    return instance.type is InstanceType.VENDOR and instance.config.get("vendor") == VENDOR


def check(project: Project, config: Mapping[str, Any]) -> None:
    name = str(config.get("connection") or "")
    found = next((b.instance for b in project.bindings if b.instance.name == name), None)
    if found is None or not owns(found):
        raise RuleViolationError(f"Choose a Stripe events connection linked to {project.name}.")


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    if "at" not in cursor:  # the first look: from here on
        return Polled([], {"at": int(time.time()), "seen": []})
    at = int(cursor["at"])
    seen = [str(s) for s in cast(list[Any], cursor.get("seen") or [])]
    events: list[JSON] = []
    query: dict[str, Any] = {"limit": PAGE, "created[gte]": at}
    for _ in range(PAGES):
        page = await read("call_operation", operation=f"{VENDOR}.list_events", query=query)
        found = cast(list[JSON], page.get("data") or [])
        events += found
        if not page.get("has_more") or not found:
            break
        query = {**query, "starting_after": found[-1]["id"]}
    new = [e for e in reversed(events) if str(e.get("id")) not in seen]
    latest = max((int(e.get("created") or at) for e in events), default=at)
    seen = (seen + [str(e["id"]) for e in new])[-SEEN_KEPT:]
    return Polled(new, {"at": latest, "seen": seen})


async def latest(read: Read, config: Mapping[str, Any]) -> list[JSON]:
    """The newest few events, for Check match. Newest first."""
    page = await read("call_operation", operation=f"{VENDOR}.list_events", query={"limit": 20})
    return cast(list[JSON], page.get("data") or [])


def _at(value: Mapping[str, Any], dotted: str) -> Any:
    found: Any = value
    for part in dotted.split("."):
        if not isinstance(found, Mapping):
            return None
        found = cast(Mapping[str, Any], found).get(part)
    return found


def _first(value: Mapping[str, Any], paths: tuple[str, ...]) -> Any:
    return next((v for p in paths if (v := _at(value, p)) not in (None, "")), None)


def _amount(thing: Mapping[str, Any]) -> tuple[float | None, str]:
    currency = str(thing.get("currency") or "").upper()
    raw = _first(thing, AMOUNTS)
    if not isinstance(raw, int | float):
        return None, currency
    return (float(raw) if currency in WHOLE_CURRENCIES else raw / 100), currency


def normalize(raw: JSON) -> Event:
    kind = str(raw.get("type") or "")
    thing = cast(JSON, cast(JSON, raw.get("data") or {}).get("object") or {})
    amount, currency = _amount(thing)
    email = str(_first(thing, EMAILS) or "")
    live = bool(raw.get("livemode"))
    what = WHAT.get(kind, f"Stripe: {kind}")
    if amount is not None:
        what += f": {amount:,.2f} {currency}".replace(".00 ", " ")
    if email:
        what += f", {email}"
    fields: JSON = {
        "what": what + ".", "event_type": kind, "object": thing.get("object"),
        "object_id": thing.get("id"), "amount": amount, "currency": currency or None,
        "customer": email or None, "sender": email or None,
        "customer_name": _first(thing, NAMES), "description": thing.get("description"),
        "number": thing.get("number"), "status": thing.get("status"), "livemode": live,
        "text": " ".join(str(v) for v in (thing.get("description"), thing.get("number")) if v),
        "link": f"https://dashboard.stripe.com/{'' if live else 'test/'}events/{raw.get('id')}",
    }  # fmt: skip
    when = datetime.fromtimestamp(int(raw.get("created") or time.time()), UTC)
    return Event(kind, str(raw.get("id")), when, fields)


def verify_webhook(payload: bytes, header: str, secret: str, now: float | None = None) -> bool:
    """Whether Stripe signed this body with the endpoint's signing secret, lately: the
    Stripe-Signature header is t=<seconds>,v1=<hex>[,v1=...]."""
    parts = [p.split("=", 1) for p in header.split(",") if "=" in p]
    stamps = [v for k, v in parts if k.strip() == "t"]
    signed = [v.strip() for k, v in parts if k.strip() == "v1"]
    if len(stamps) != 1 or not signed or not stamps[0].strip().isdigit():
        return False
    stamp = int(stamps[0])
    if abs((time.time() if now is None else now) - stamp) > SIGNATURE_AGE:
        return False
    wanted = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(wanted, s) for s in signed)
