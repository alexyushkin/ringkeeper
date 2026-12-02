"""A trigger's filters: plain choices, stored as JSON in the routine's event, checked here on
the server against the event's fields. Every one set must pass. Each says why, in words the
event log shows ("the sender isn't from @acme.example").

    {"sender": "anna@acme.example, @acme.example", "subject": "invoice",
     "keyword": "urgent", "amount_over": 500, "channel": "sales",
     "event_type": "invoice.paid, charge.*"}
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ringkeeper.errors import RuleViolationError

KEYS = ("sender", "subject", "keyword", "amount_over", "channel", "event_type")
MAX_TEXT = 200


@dataclass(frozen=True)
class Verdict:
    passed: bool
    why: str


def checked(filters: Mapping[str, Any] | None) -> dict[str, Any]:
    """The filters as stored: known keys only, blanks dropped, values in range."""
    found: dict[str, Any] = {}
    for key, value in (filters or {}).items():
        if key not in KEYS:
            raise RuleViolationError(f"There's no filter called {key}.")
        if value is None or value == "":
            continue
        if key == "amount_over":
            try:
                amount = float(value)
            except (TypeError, ValueError):
                raise RuleViolationError("The amount is a number, like 500.") from None
            if amount < 0:
                raise RuleViolationError("The amount is 0 or more.")
            found[key] = amount
            continue
        text = str(value).strip()
        if len(text) > MAX_TEXT:
            raise RuleViolationError(f"Keep each filter under {MAX_TEXT} characters.")
        if text:
            found[key] = text
    return found


def _senders(value: str) -> list[str]:
    return [s.strip().lower() for s in value.replace(";", ",").split(",") if s.strip()]


def _sender_ok(wanted: str, address: str) -> bool:
    for one in _senders(wanted):
        if "@" in one and not one.startswith("@"):
            if address == one:
                return True
        elif address.endswith("@" + one.lstrip("@")) or address.endswith("." + one.lstrip("@")):
            return True
    return False


def _sender(wanted: Any, fields: Mapping[str, Any]) -> Verdict:
    address = str(fields.get("sender") or "").lower()
    if not _sender_ok(str(wanted), address):
        return Verdict(False, f"the sender ({address or 'unknown'}) isn't {wanted}")
    return Verdict(True, f"the sender is {wanted}")


def _subject(wanted: Any, fields: Mapping[str, Any]) -> Verdict:
    if str(wanted).lower() not in str(fields.get("subject") or "").lower():
        return Verdict(False, f'the subject doesn\'t contain "{wanted}"')
    return Verdict(True, f'the subject contains "{wanted}"')


def _keyword(wanted: Any, fields: Mapping[str, Any]) -> Verdict:
    text = " ".join(str(fields.get(k) or "") for k in ("subject", "text", "what"))
    if str(wanted).lower() not in text.lower():
        return Verdict(False, f'it doesn\'t mention "{wanted}"')
    return Verdict(True, f'it mentions "{wanted}"')


def _amount_over(wanted: Any, fields: Mapping[str, Any]) -> Verdict:
    amount = fields.get("amount")
    if not isinstance(amount, int | float) or amount <= float(wanted):
        shown = "no amount" if amount is None else f"{amount:g}"
        return Verdict(False, f"the amount ({shown}) isn't over {float(wanted):g}")
    return Verdict(True, f"the amount is over {float(wanted):g}")


def _channel(wanted: Any, fields: Mapping[str, Any]) -> Verdict:
    channel = str(fields.get("channel") or "").lstrip("#").lower()
    name = str(wanted).lstrip("#")
    if channel != name.lower():
        return Verdict(False, f"it's in #{channel or 'another channel'}, not #{name}")
    return Verdict(True, f"it's in #{name}")


def _event_type_ok(wanted: str, kind: str) -> bool:
    for one in (w.strip().lower() for w in wanted.split(",") if w.strip()):
        if kind == one or (one.endswith("*") and kind.startswith(one[:-1])):
            return True
    return False


def _event_type(wanted: Any, fields: Mapping[str, Any]) -> Verdict:
    kind = str(fields.get("event_type") or "").lower()
    if not _event_type_ok(str(wanted), kind):
        return Verdict(False, f"it's {kind or 'another kind of event'}, not {wanted}")
    return Verdict(True, f"it's {kind}")


CHECKS = {
    "sender": _sender, "subject": _subject, "keyword": _keyword, "amount_over": _amount_over,
    "channel": _channel, "event_type": _event_type,
}  # fmt: skip


def verdict(filters: Mapping[str, Any] | None, fields: Mapping[str, Any]) -> Verdict:
    """Whether the event passes every filter, and why (or why not)."""
    rules = dict(filters or {})
    if not rules:
        return Verdict(True, "no filters, so every new one runs it")
    said: list[str] = []
    for key, wanted in rules.items():
        found = CHECKS[key](wanted, fields)
        if not found.passed:
            return found
        said.append(found.why)
    return Verdict(True, "; ".join(said))
