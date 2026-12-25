"""A social post as its approval card shows it: its words, pictures and links, and when it goes
out, so nothing needs Show details.

Instagram and Threads publish in two steps, and Facebook can too: the call that publishes only
names what was made earlier. The card then shows that earlier call, found in the activity log by
the exact ID the service gave back, in the same project and on the same connection. When it isn't
there, the card says so."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from ringkeeper.models import AuditEvent, AuditOutcome, Decision, DecisionKind, InstanceType

JSON = dict[str, Any]
SERVICES = {
    "bluesky": "Bluesky", "facebook": "Facebook", "instagram": "Instagram", "threads": "Threads",
}  # fmt: skip
POSTS = frozenset({
    "create_post", "create_photo_post", "upload_photo", "edit_post", "reply_to_comment",
    "prepare_post", "publish_post",
})  # fmt: skip
WORDS = ("text", "message", "caption")
# In the order the card shows them: Postgres doesn't keep the order a call's fields came in.
LABELS = {
    "url": "Picture", "file": "Picture", "image_url": "Picture", "video_url": "Video",
    "alt": "Described as", "alt_text": "Described as", "alt_text_custom": "Described as",
    "link": "Link", "link_attachment": "Link", "reply_to_id": "Reply to", "media_type": "Kind",
    "langs": "Language", "post_id": "Post", "comment_id": "Reply to", "account": "Account",
}  # fmt: skip
ORDER = {key: place for place, key in enumerate(LABELS)}
SCHEDULED = "scheduled_publish_time"
UNPUBLISHED = "Nobody sees it until it's published"
MOST_PIECES = 20  # a carousel's or a post's pictures, each made by its own call


def _row(key: str, value: Any) -> dict[str, str]:
    """One line of the card. A field without a name here still shows, under its own."""
    if isinstance(value, list) and all(isinstance(v, str) for v in cast(list[Any], value)):
        value = ", ".join(cast(list[str], value))
    said = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"label": LABELS.get(key, key.replace("_", " ").capitalize()), "value": said}


def _when(value: Any) -> dict[str, str]:
    """Its time: `at` is for the page to show in the owner's own timezone."""
    at: datetime | None = None
    try:
        at = datetime.fromtimestamp(int(value), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        try:
            at = datetime.fromisoformat(str(value))
        except ValueError:
            at = None
    row = {"label": "Goes out", "value": str(value)}
    return {**row, "at": at.isoformat()} if at is not None and at.tzinfo is not None else row


def _objects(value: Any) -> Iterator[JSON]:
    for item in cast(list[Any], value) if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            yield cast(JSON, item)


def _pieces(body: JSON) -> list[str]:
    """The IDs of pictures and videos made by earlier calls: a carousel's, or a Page post's."""
    given = body.get("children")
    children = given.split(",") if isinstance(given, str) else given
    ids = [str(c).strip() for c in cast(list[Any], children)] if isinstance(children, list) else []
    ids += [str(m.get("media_fbid") or "") for m in _objects(body.get("attached_media"))]
    return [i for i in ids if i]


class _Made:
    """What earlier calls on this connection made, by the ID the service gave each."""

    def __init__(self, session: Session, decision: Decision) -> None:
        self.session, self.decision = session, decision

    def _ran(self, holding: str) -> Iterator[tuple[AuditEvent, str, JSON, JSON]]:
        """Calls that ran here with this ID in their answer or arguments, newest first."""
        column = AuditEvent.result
        events = self.session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.project == self.decision.project,
                AuditEvent.instance == self.decision.instance,
                AuditEvent.service == InstanceType.VENDOR,
                AuditEvent.outcome == AuditOutcome.EXECUTED,
                column.contains(holding, autoescape=True),
            )
            .order_by(AuditEvent.at.desc(), AuditEvent.id.desc())
            .limit(50)
        )
        for event in events:
            args = event.args or {}
            try:
                result = json.loads(event.result or "")
            except ValueError:
                continue
            if isinstance(result, dict):
                yield event, str(args.get("operation") or ""), args, cast(JSON, result)

    def by_id(self, ident: str) -> tuple[AuditEvent, JSON] | None:
        """The call that made this: its answer's own ID is exactly this one."""
        if not ident:
            return None
        for event, operation, args, result in self._ran(ident):
            name = operation.partition(".")[2]
            made = {str(result.get("id")), str(result.get("post_id"))}
            if ident in made and name in POSTS - {"publish_post", "edit_post", "reply_to_comment"}:
                return event, args
        return None

    def edited(self, ident: str, since: AuditEvent) -> str | None:
        """The words an edit through Ringkeeper gave a Page's post after it was made."""
        events = self.session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.project == self.decision.project,
                AuditEvent.instance == self.decision.instance,
                AuditEvent.service == InstanceType.VENDOR,
                AuditEvent.outcome == AuditOutcome.EXECUTED,
                AuditEvent.id > since.id,
            )
            .order_by(AuditEvent.id.desc())
            .limit(500)
        )
        for event in events:
            args = event.args or {}
            path, body = _part(args, "path"), _part(args, "body")
            if args.get("operation") == "facebook.edit_post" and str(path.get("post_id")) == ident:
                return str(body.get("message") or "")
        return None


def _part(args: JSON, name: str) -> JSON:
    value = args.get(name)
    return cast(JSON, value) if isinstance(value, dict) else {}


def _shown(args: JSON, made: _Made | None) -> JSON:
    """The words and the lines under them, from a call's own arguments."""
    body = dict(_part(args, "body"))
    text = next((str(body[k]) for k in WORDS if body.get(k)), "")
    rows: list[dict[str, str]] = []
    for picture in _objects(body.pop("images", None)):
        rows += [_row(k, picture[k]) for k in ("url", "file") if picture.get(k)]
        rows.append(_row("alt", picture.get("alt") or "(no description)"))
    for card in _objects(body.pop("link_card", None)):
        said = [str(card[k]) for k in ("title", "description", "uri") if card.get(k)]
        rows.append({"label": "Link card", "value": "\n".join(said)})
    for reply in _objects(body.pop("reply", None)):
        rows.append(_row("reply_to_id", _part(reply, "parent").get("uri") or reply))
    for ident in _pieces(body)[:MOST_PIECES]:
        found = made.by_id(ident) if made is not None else None
        if found is None:
            rows.append({"label": "Picture or video", "value": f"ID {ident}, added earlier"})
        else:
            rows += _shown(found[1], None)["rows"]
    held_back = str(body.pop("published", "")).lower() == "false"
    when = body.pop(SCHEDULED, None)
    for key in (*WORDS, "children", "attached_media", "is_carousel_item"):
        body.pop(key, None)
    fields = sorted(body.items(), key=lambda field: (ORDER.get(field[0], len(ORDER)), field[0]))
    rows += [_row(k, v) for k, v in fields if v not in (None, "")]
    if when:
        rows.append(_when(when))
    elif held_back:
        rows.append({"label": "Goes out", "value": UNPUBLISHED})
    return {"text": text, "rows": rows}


def shown(decision: Decision) -> JSON | None:
    """What the card shows of a held social post, or None when it isn't one."""
    if decision.kind is not DecisionKind.APPROVE or decision.service is not InstanceType.VENDOR:
        return None
    args = decision.args or {}
    key, _, name = str(args.get("operation") or "").partition(".")
    if key not in SERVICES or name not in POSTS:
        return None
    session = object_session(decision)
    made = _Made(session, decision) if session is not None else None
    path = _part(args, "path")
    about = [_row("account", args["account"])] if args.get("account") else []
    if name != "publish_post":
        card = _shown(args, made)
        about += [_row(k, v) for k, v in path.items() if v]
        return {**card, "rows": [*card["rows"], *about], "note": None}

    ident = str(_part(args, "body").get("creation_id") or path.get("post_id") or "").strip()
    found = made.by_id(ident) if made is not None else None
    if made is None or found is None:
        return {
            "text": None, "rows": about,
            "note": f"Ringkeeper can't show this post: it was made earlier and isn't in the "
            f"activity log. Check it before you approve ({SERVICES[key]} ID {ident}).",
        }  # fmt: skip
    event, earlier = found
    card = _shown(earlier, made)
    note = None
    if key == "facebook":  # a container never changes once it's made, but a Page's post can
        words = made.edited(ident, event)
        card["text"] = card["text"] if words is None else words
        note = "If someone changed it on Facebook since, their version goes out."
        # Approving publishes it now, whatever it was waiting for.
        card["rows"] = [r for r in card["rows"] if r["label"] != "Goes out"]
    return {**card, "rows": [*card["rows"], *about], "note": note}
