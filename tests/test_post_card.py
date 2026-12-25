"""What a social post's approval card shows: its words, pictures, links and time, and, for a
publish that only names an ID, the post prepared earlier. Made-up clients and services."""

import uuid
from typing import Any

import pytest

from ringkeeper.calls import Caller, ToolCall
from ringkeeper.db import session_scope
from ringkeeper.models import AuditOutcome, Decision, InstanceType
from ringkeeper.services import audit, decisions, post_card
from tests.helpers import make_project

POST = "17889455560051444"


@pytest.fixture(autouse=True)
def project(database_url: str) -> None:
    with session_scope() as session:
        make_project(session, "acme-web")
        make_project(session, "brightside-web")


def _call(operation: str, project: str = "acme-web", instance: str = "acme-social",
          **parts: Any) -> ToolCall:  # fmt: skip
    return ToolCall(
        Caller(project, "s", "t"), InstanceType.VENDOR, "call_operation", instance,
        {"operation": operation, **parts},
    )  # fmt: skip


def _ran(call: ToolCall, result: Any) -> None:
    with session_scope() as session:
        audit.record(session, call, AuditOutcome.EXECUTED, result=result)


def _card(call: ToolCall) -> dict[str, Any] | None:
    with session_scope() as session:
        held: Decision = decisions.hold(session, call, call.instance or "")
        ident = held.id
    with session_scope() as session:
        found = session.get(Decision, uuid.UUID(str(ident)))
        assert found is not None
        return post_card.shown(found)


def _rows(card: dict[str, Any] | None) -> list[tuple[str, str]]:
    assert card is not None
    return [(r["label"], r["value"]) for r in card["rows"]]


def test_a_bluesky_post_with_pictures_a_reply_and_a_link_card() -> None:
    card = _card(_call("bluesky.create_post", body={
        "text": "Open late on Friday", "langs": ["en", "fr"],
        "images": [{"url": "https://acme.example/a.jpg", "alt": "Our door"},
                   {"file": "attachments/menu.jpg"}],
        "reply": {"parent": {"uri": "at://acme/1"}, "root": {"uri": "at://acme/0"}},
    }))  # fmt: skip
    assert card is not None
    assert (card["text"], card["note"]) == ("Open late on Friday", None)
    assert _rows(card) == [
        ("Picture", "https://acme.example/a.jpg"), ("Described as", "Our door"),
        ("Picture", "attachments/menu.jpg"), ("Described as", "(no description)"),
        ("Reply to", "at://acme/1"), ("Language", "en, fr"),
    ]  # fmt: skip
    linked = _card(_call("bluesky.create_post", body={
        "text": "New page", "link_card": {"uri": "https://acme.example", "title": "Acme"},
    }))  # fmt: skip
    assert _rows(linked) == [("Link card", "Acme\nhttps://acme.example")]


def test_a_scheduled_page_post_shows_its_photos_and_time() -> None:
    _ran(_call("facebook.upload_photo", body={"url": "https://acme.example/b.jpg"}), {"id": "71"})
    card = _card(_call("facebook.create_post", account="111", body={
        "message": "Sale", "link": "https://acme.example/sale", "published": False,
        "scheduled_publish_time": 1798200000, "attached_media": [{"media_fbid": "71"}],
    }))  # fmt: skip
    assert card is not None
    assert _rows(card) == [
        ("Picture", "https://acme.example/b.jpg"), ("Link", "https://acme.example/sale"),
        ("Goes out", "1798200000"), ("Account", "111"),
    ]  # fmt: skip
    assert card["rows"][2]["at"] == "2026-12-25T12:00:00+00:00"
    quiet = _card(_call("facebook.create_post", body={"message": "Sale", "published": False}))
    assert _rows(quiet) == [("Goes out", post_card.UNPUBLISHED)]


def test_a_field_without_a_name_here_still_shows() -> None:
    card = _card(_call("facebook.create_post", body={"message": "Hi", "new_thing": {"a": 1}}))
    assert _rows(card) == [("New thing", '{"a": 1}')]


@pytest.mark.parametrize("service", ["instagram", "threads"])
def test_publishing_shows_what_was_prepared(service: str) -> None:
    words = "caption" if service == "instagram" else "text"
    # Not in the card's order, which mustn't depend on the call's (or on the database's).
    body = {"alt_text": "A menu", "image_url": "https://acme.example/m.jpg", words: "Our new menu"}
    _ran(_call(f"{service}.prepare_post", body=body), {"id": POST})
    card = _card(_call(f"{service}.publish_post", body={"creation_id": POST}))
    assert card is not None
    assert (card["text"], card["note"]) == ("Our new menu", None)
    assert _rows(card) == [
        ("Picture", "https://acme.example/m.jpg"), ("Described as", "A menu"),
    ]  # fmt: skip


def test_a_carousel_shows_each_picture() -> None:
    for ident, name in (("81", "one"), ("82", "two")):
        body = {"image_url": f"https://acme.example/{name}.jpg", "is_carousel_item": True}
        _ran(_call("instagram.prepare_post", body=body), {"id": ident})
    _ran(_call("instagram.prepare_post", body={
        "media_type": "CAROUSEL", "children": "81,82,83", "caption": "Three rooms",
    }), {"id": POST})  # fmt: skip
    card = _card(_call("instagram.publish_post", body={"creation_id": POST}))
    assert _rows(card) == [
        ("Picture", "https://acme.example/one.jpg"), ("Picture", "https://acme.example/two.jpg"),
        ("Picture or video", "ID 83, added earlier"), ("Kind", "CAROUSEL"),
    ]  # fmt: skip


def test_publishing_never_shows_another_posts_words() -> None:
    """Only the exact ID, made in this project on this connection, by a call that ran."""
    prepared: dict[str, Any] = {"body": {"caption": "Someone else's words"}}
    name = "instagram.prepare_post"
    _ran(_call(name, **prepared), {"id": POST + "9"})  # a longer ID that holds this one
    _ran(_call(name, **prepared), {"id": "5", "about": POST})  # it's in the answer, not its ID
    _ran(_call(name, instance="acme-other", **prepared), {"id": POST})
    _ran(_call(name, project="brightside-web", **prepared), {"id": POST})
    with session_scope() as session:
        audit.record(session, _call(name, **prepared), AuditOutcome.FAILED, result={"id": POST})
    card = _card(_call("instagram.publish_post", body={"creation_id": POST}))
    assert card is not None
    assert card["text"] is None
    assert POST in card["note"]
    assert "can't show this post" in card["note"]


def test_a_pages_unpublished_post_shows_its_latest_words() -> None:
    made = _call("facebook.create_post", body={"message": "First words", "published": False})
    _ran(made, {"id": "111_5"})
    publish = _call("facebook.publish_post", path={"post_id": "111_5"})
    card = _card(publish)
    assert card is not None
    assert (card["text"], card["rows"]) == ("First words", [])  # published now: no "Goes out"
    assert "changed it on Facebook" in card["note"]
    _ran(_call("facebook.edit_post", path={"post_id": "111_6"}, body={"message": "Other"}), {})
    _ran(_call("facebook.edit_post", path={"post_id": "111_5"}, body={"message": "Newer"}), {})
    card = _card(publish)
    assert card is not None
    assert card["text"] == "Newer"


def test_a_reply_shows_and_other_changes_dont() -> None:
    reply = _call("facebook.reply_to_comment", path={"comment_id": "9"}, body={"message": "Thanks"})
    card = _card(reply)
    assert card is not None
    assert (card["text"], _rows(card)) == ("Thanks", [("Reply to", "9")])
    assert _card(_call("facebook.delete_post", path={"post_id": "9"})) is None
    assert _card(_call("airtable.create_record", body={"text": "Hi"})) is None
