"""Google's daily quota for its Workspace MCP servers, counted here: per Google app (one
Google Cloud project), per product, per Google quota day, which starts at midnight Pacific.

Google's free tier allows 5,000 requests a day per project per product, and a few tools
count as several (adapters.google_mcp.WEIGHTS). The count is shown, never enforced: a project
may be on Google's paid tier, where that isn't the limit, and Google itself says when a limit
is reached (the agent then gets plain data saying which, and when it resets). From 80% each
answer says how much of the free 5,000 is used, and each client's Google accounts show it (the
quota is the project's, shared by every account on it; more is Google's paid tier, on the
same project).
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ringkeeper.db import session_scope
from ringkeeper.models import GoogleQuota, Instance, InstanceType
from ringkeeper.storage import sql

LIMIT = 5000
WARN_AT = 0.8
PACIFIC_LOCK = 0x600613  # one Google quota count at a time (Postgres; SQLite has one writer)


def _pacific() -> Any:
    from ringkeeper.adapters.google_mcp import PACIFIC  # noqa: PLC0415 (no cycle at import)

    return PACIFIC


def day_of(moment: datetime) -> str:
    return moment.astimezone(_pacific()).date().isoformat()


def resets_at(moment: datetime) -> datetime:
    """The next midnight, Pacific: when Google's quota day starts again."""
    local = moment.astimezone(_pacific())
    tomorrow = datetime.combine(local.date() + timedelta(days=1), time(0), _pacific())
    return tomorrow.astimezone(UTC)


@dataclass(frozen=True)
class Took:
    used: int
    resets_at: datetime
    note: str | None = None


def _note(product: str, used: int, at: datetime) -> str | None:
    from ringkeeper.adapters.google_mcp import PRODUCTS  # noqa: PLC0415

    if used < LIMIT * WARN_AT:
        return None
    when = at.astimezone(_pacific()).strftime("%H:%M")
    named = PRODUCTS.get(product, product)
    if used > LIMIT:
        return (
            f"{used:,} Google {named} requests today for this Google app: past Google's free "
            f"{LIMIT:,}. Fine if the app is on Google's paid tier; if not, Google will refuse "
            f"calls until midnight Pacific ({when} there now)."
        )
    return (
        f"{used:,} of today's free {LIMIT:,} Google {named} requests for this Google app are "
        f"used; it starts again at midnight Pacific ({when} there now)."
    )


def take_now(session: Session, app: str, product: str, weight: int, now: datetime) -> Took:
    """Count a call (never refused here: Google decides)."""
    sql.lock(session, PACIFIC_LOCK)
    day = day_of(now)
    row = session.get(GoogleQuota, (app, product, day))
    if row is None:
        row = GoogleQuota(app=app, product=product, day=day, used=0)
        session.add(row)
    row.used += weight
    session.flush()
    return Took(row.used, resets_at(now), _note(product, row.used, now))


def _take(app: str, product: str, weight: int, now: datetime) -> Took:
    with session_scope() as session:
        return take_now(session, app, product, weight, now)


async def take(app: str, product: str, weight: int, now: datetime | None = None) -> Took:
    return await asyncio.to_thread(_take, app, product, weight, now or datetime.now(UTC))


def today(session: Session, now: datetime | None = None) -> dict[str, dict[str, int]]:
    """Today's count, {app: {product: requests}}."""
    day = day_of(now or datetime.now(UTC))
    found: dict[str, dict[str, int]] = {}
    for row in session.scalars(select(GoogleQuota).where(GoogleQuota.day == day)):
        found.setdefault(row.app, {})[row.product] = row.used
    return found


def by_client(session: Session, now: datetime | None = None) -> list[dict[str, Any]]:
    """Each Google account on Google's servers, with its client and its Google app's count
    today (shared by every account on that app), and the busiest product's share."""
    from ringkeeper.adapters.google_mcp import ROUTE_MCP  # noqa: PLC0415

    moment = now or datetime.now(UTC)
    counts = today(session, moment)
    rows: list[dict[str, Any]] = []
    for instance in session.scalars(
        select(Instance).where(Instance.type == InstanceType.GOOGLE).order_by(Instance.name)
    ):
        config = instance.config or {}
        if config.get("route") != ROUTE_MCP:
            continue
        used = counts.get(str(config.get("app") or ""), {})
        busiest = max(used.values(), default=0)
        rows.append({
            "connection": instance.name, "client": instance.owner, "app": config.get("app"),
            "today": used, "limit": LIMIT, "warn": busiest >= LIMIT * WARN_AT,
            "resets_at": resets_at(moment).isoformat(),
        })  # fmt: skip
    return rows
