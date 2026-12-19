"""What Ringkeeper Connect sends with Send to Ringkeeper (services.connect_handover): opened
with the key only this Ringkeeper has, and brought in as clients, projects and connections."""

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select

from ringkeeper.adapters import mailbox
from ringkeeper.config import get_settings
from ringkeeper.db import session_scope
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import Client, Env, Instance, InstanceType, Project, ProjectInstance
from ringkeeper.services import claude_desktop, connect_handover
from ringkeeper.vault import get_vault
from tests.helpers import make_project

FIXTURE = Path(__file__).parent / "fixtures" / "from_connect"
pytestmark = pytest.mark.usefixtures("database_url")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def seal(payload: dict[str, Any], public: bytes) -> str:
    """What Connect's sealForRingkeeper does (packages/gateway/src/store/handover.ts)."""
    mine = X25519PrivateKey.generate()
    shared = mine.exchange(X25519PublicKey.from_public_bytes(public))
    salt, iv = os.urandom(16), os.urandom(12)
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=connect_handover.CONTEXT
    ).derive(shared)
    sealed = AESGCM(key).encrypt(iv, json.dumps(payload).encode(), connect_handover.CONTEXT)
    epk = mine.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return json.dumps({
        "kind": connect_handover.KIND, "version": 1, "createdAt": payload.get("createdAt"),
        "epk": b64(epk), "salt": b64(salt), "iv": b64(iv), "tag": b64(sealed[-16:]),
        "data": b64(sealed[:-16]),
    })  # fmt: skip


def send(payload: dict[str, Any], name: str = "from-connect-20261122T120000.json") -> Path:
    """Publish this Ringkeeper's key, then leave a payload sealed with it, as Connect does."""
    settings = get_settings()
    public = connect_handover.publish(settings, settings.data_dir).read_text().strip()
    path = connect_handover.folder(settings.data_dir) / name
    path.write_text(seal(payload, base64.urlsafe_b64decode(public + "=")), encoding="utf-8")
    return path


def payload(**more: Any) -> dict[str, Any]:
    python = sys.executable
    return {
        "kind": "ringkeeper-connect-clients", "version": 1, "createdAt": "2026-11-22T12:00:00Z",
        "clients": [
            {
                "name": "Acme Bakery",
                "connections": [
                    {"id": "notes", "name": "Notes", "kind": "local", "command": python,
                     "args": ["-V"], "fields": {"NOTES_KEY": {"secret": "fake-notes-key-1"},
                                                "NOTES_REGION": {"value": "eu"}}},
                    {"id": "tickets", "name": "Tickets", "kind": "remote",
                     "url": "https://tickets.example/mcp",
                     "fields": {"X-Api-Key": {"secret": "fake-ticket-key-2"}}},
                    {"id": "crm", "name": "CRM", "kind": "remote", "auth": "oauth",
                     "url": "https://crm.example/mcp", "fields": {}},
                    {"id": "old", "name": "Old", "kind": "local", "command": python, "off": True},
                ],
            },
            {"name": "Gone Co", "archived": True, "connections": []},
        ],
        "everyClient": [{"id": "fetch", "name": "Fetch", "kind": "local", "command": python,
                         "args": ["-V"], "fields": {}}],
        "ownApps": [],
        **more,
    }  # fmt: skip


def test_the_key_is_published_once_and_kept() -> None:
    settings = get_settings()
    first = connect_handover.publish(settings, settings.data_dir).read_text()
    again = connect_handover.publish(settings, settings.data_dir).read_text()
    assert first == again
    assert len(base64.urlsafe_b64decode(first.strip() + "=")) == 32
    assert get_vault(settings).resolve(connect_handover.KEY_REF).reveal()


def test_what_connect_itself_sealed_opens_here(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sealed by Connect's own code (handover.ts) for a key made with it: the two agree.
    settings = get_settings()
    key = (FIXTURE / "private-key.txt").read_text().strip()
    get_vault(settings).store(connect_handover.KEY_REF, key)
    monkeypatch.setattr(claude_desktop, "missing_command", lambda _command: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    sent = connect_handover.open_sent(settings, FIXTURE / "from-connect-20261122T100000.json")
    assert [c["name"] for c in sent["clients"]] == ["Acme Bakery", "Old Client"]
    with session_scope() as session:
        shown = connect_handover.summary(session, sent)
    [acme] = shown["clients"]  # the archived one stays behind
    assert acme["new_project"] == "acme-bakery"
    connections = {c["name"]: c for c in acme["connections"]}
    assert connections["Notes"]["secrets"] == 1
    assert connections["Tickets"]["transport"] == "url"
    assert "sign in to it again here" in connections["CRM"]["problem"]
    assert [t["name"] for t in shown["every_client"]] == ["Fetch"]
    assert "fake-notes-key" not in json.dumps(shown)


def test_everything_comes_in_with_its_keys_in_the_vault() -> None:
    path = send(payload())
    settings = get_settings()
    with session_scope() as session:
        made = connect_handover.bring_in(
            session, settings, connect_handover.open_sent(settings, path)
        )
    assert sorted(made["connections"]) == ["fetch", "notes", "tickets"]
    assert made["clients"] == ["Acme Bakery"]
    assert made["projects"] == ["acme-bakery"]
    assert made["left"] == [
        "Acme Bakery: CRM (its sign-in was made in Ringkeeper Connect: sign in to it again "
        "here, from Connectors > Browse connectors)"
    ]
    with session_scope() as session:
        rows = {i.name: i for i in session.scalars(select(Instance))}
        project = session.scalars(select(Project).where(Project.name == "acme-bakery")).one()
        assert project.title == "Acme Bakery"
        notes = rows["notes"]
        assert (notes.owner, notes.env) == (project.owner, Env.PROD)  # a client's: held
        assert rows["fetch"].shared  # for every client
        assert rows["fetch"].env is Env.DEV
        linked = {b.instance.name for b in session.scalars(select(ProjectInstance))}
        assert {"notes", "tickets"} <= linked  # and Fetch, a shared tool for every project
        spec = json.loads(get_vault(settings).resolve(notes.secret_ref or "").reveal())
        assert spec["env"] == {"NOTES_KEY": "fake-notes-key-1", "NOTES_REGION": "eu"}
        tickets = json.loads(get_vault(settings).resolve(rows["tickets"].secret_ref or "").reveal())
        assert tickets["headers"] == {"X-Api-Key": "fake-ticket-key-2"}


def test_sending_again_brings_in_only_what_s_new() -> None:
    settings = get_settings()
    with session_scope() as session:
        connect_handover.bring_in(
            session, settings, connect_handover.open_sent(settings, send(payload()))
        )
    again = connect_handover.open_sent(settings, send(payload(), "from-connect-2.json"))
    with session_scope() as session, pytest.raises(RuleViolationError, match="nothing new"):
        connect_handover.bring_in(session, settings, again)


def test_a_client_that_s_here_keeps_its_projects() -> None:
    with session_scope() as session:
        make_project(session, "bakery-site", owner="Acme Bakery")
    settings = get_settings()
    with session_scope() as session:
        made = connect_handover.bring_in(
            session, settings, connect_handover.open_sent(settings, send(payload()))
        )
    assert made["clients"] == []
    assert made["projects"] == []
    with session_scope() as session:
        linked = {
            (b.project.name, b.instance.name) for b in session.scalars(select(ProjectInstance))
        }
    assert ("bakery-site", "notes") in linked


def test_what_was_changed_or_locked_for_another_ringkeeper_is_refused() -> None:
    path = send(payload())
    sealed = json.loads(path.read_text())
    sealed["data"] = sealed["data"][:-4] + (
        "AAAA" if not sealed["data"].endswith("AAAA") else "BBBB"
    )
    path.write_text(json.dumps(sealed))
    settings = get_settings()
    with pytest.raises(connect_handover.HandoverError, match="locked for another Ringkeeper"):
        connect_handover.open_sent(settings, path)
    other = X25519PrivateKey.generate().public_key()
    elsewhere = connect_handover.folder(settings.data_dir) / "from-connect-other.json"
    raw = other.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    elsewhere.write_text(seal(payload(), raw))
    with pytest.raises(connect_handover.HandoverError, match="locked for another Ringkeeper"):
        connect_handover.open_sent(settings, elsewhere)
    (connect_handover.folder(settings.data_dir) / "from-connect-junk.json").write_text("{}")
    with pytest.raises(connect_handover.HandoverError, match="isn't something"):
        connect_handover.open_sent(
            settings, connect_handover.folder(settings.data_dir) / "from-connect-junk.json"
        )


def email_imap(id: str, **fields: str) -> dict[str, Any]:
    """Connect's own Email (IMAP) tool, as Connect sends it: a program only Connect has."""
    values = {
        "IMAP_HOST": "mail.privateemail.com", "IMAP_PORT": "993", "IMAP_SSL": "on",
        "EMAIL_ADDRESS": "alex@acmebakery.example", "EMAIL_NAME": "Alex", "DRAFTS_FOLDER": "",
        **fields,
    }  # fmt: skip
    sent: dict[str, Any] = {k: {"value": v} for k, v in values.items()}
    sent["EMAIL_APP_PASSWORD"] = {"secret": "fake-app-password-3"}
    return {"id": id, "name": "Email (IMAP)", "kind": "local", "command": "ringkeeper-tools",
            "args": ["email-imap"], "fields": sent}  # fmt: skip


def test_connect_s_email_comes_over_as_a_drafts_only_mailbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ringkeeper import netpolicy  # noqa: PLC0415

    def anywhere(_host: str) -> None:
        return None

    monkeypatch.setattr(netpolicy, "check_host", anywhere)
    sent = payload()
    sent["clients"][0]["connections"] += [
        email_imap("email"),
        email_imap("other", IMAP_HOST="imap.bakery-mail.example", IMAP_PORT="1993"),
        email_imap("plain", IMAP_SSL="off", IMAP_PORT="143"),
    ]
    settings = get_settings()
    opened = connect_handover.open_sent(settings, send(sent))
    with session_scope() as session:
        shown = connect_handover.summary(session, opened)
        made = connect_handover.bring_in(session, settings, opened)
    [acme] = shown["clients"]
    kinds = {c["name"] + c["transport"] for c in acme["connections"]}
    assert "Email (IMAP)mailbox" in kinds
    assert made["left"] == [
        "Acme Bakery: CRM (its sign-in was made in Ringkeeper Connect: sign in to it again "
        "here, from Connectors > Browse connectors)"
    ]
    with session_scope() as session:
        rows = {
            i.name: i
            for i in session.scalars(select(Instance).where(Instance.type == InstanceType.MAILBOX))
        }
        assert len(rows) == 3  # the STARTTLS one too
        for row in rows.values():
            assert row.config[mailbox.DRAFTS_ONLY] is True  # it can't send in Connect
            assert row.env is Env.PROD
        secrets = [
            json.loads(get_vault(settings).resolve(r.secret_ref or "").reveal())
            for r in rows.values()
        ]
    private = next(s for s in secrets if s["preset"] == "privateemail")
    assert private["address"] == "alex@acmebakery.example"
    assert private["password"] == "fake-app-password-3"
    assert mailbox.settings(json.dumps(private))["imap_host"] == "mail.privateemail.com"
    assert (private["name"], private["drafts_folder"]) == ("Alex", "")
    custom = next(s for s in secrets if s.get("imap_host") == "imap.bakery-mail.example")
    assert (custom["imap_port"], custom["imap_security"]) == (1993, "ssl")
    assert mailbox.settings(json.dumps(custom))["smtp"] is None  # reads and saves drafts only
    plain = next(s for s in secrets if s.get("imap_security") == "starttls")
    assert (plain["imap_host"], plain["imap_port"]) == ("mail.privateemail.com", 143)
    # Sending again brings in nothing new: the mailboxes are known.
    again = connect_handover.open_sent(settings, send(sent, "from-connect-2.json"))
    with session_scope() as session, pytest.raises(RuleViolationError, match="nothing new"):
        connect_handover.bring_in(session, settings, again)


def test_a_client_connect_makes_ai_apps_switch_to_first_comes_over_that_way() -> None:
    sent = payload()
    sent["clients"][0]["switchFirst"] = True
    sent["clients"][0]["guard"] = "look_only"
    sent["clients"].append({"name": "Globex Corp", "connections": [
        {"id": "notes", "name": "Notes", "kind": "local", "command": sys.executable,
         "args": ["-V"], "fields": {}}]})  # fmt: skip
    settings = get_settings()
    with session_scope() as session:
        connect_handover.bring_in(
            session, settings, connect_handover.open_sent(settings, send(sent))
        )
    with session_scope() as session:
        flags = {c.name: c.use_without_switching for c in session.scalars(select(Client))}
    assert flags == {"Acme Bakery": False, "Globex Corp": True}
    with session_scope() as session:
        looking = {c.name: c.look_only for c in session.scalars(select(Client))}
    assert looking == {"Acme Bakery": True, "Globex Corp": False}


def test_your_own_apps_chosen_actions_and_connect_s_own_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ringkeeper.services import developer_apps, google_oauth  # noqa: PLC0415

    sent = payload()
    notes = sent["clients"][0]["connections"][0]
    notes["actions"] = ["read_notes", "list_notes"]
    sent["clients"][0]["connections"].append(
        {"id": "google", "name": "Google", "kind": "local", "command": "ringkeeper-tools",
         "args": ["google"], "fields": {}}
    )  # fmt: skip
    sent["clients"][0]["connections"].append(  # Google's own Gmail server, in Connect
        {"id": "gmail", "name": "Gmail", "kind": "remote", "auth": "oauth",
         "url": "https://gmailmcp.googleapis.com/mcp/v1", "oauthApp": "google:agency",
         "fields": {}}
    )  # fmt: skip
    sent["ownApps"] = [
        {"id": "google:agency", "vendor": "google", "name": "Agency Google",
         "clientId": "123-abc.apps.googleusercontent.com", "secret": "fake-google-secret-1",
         "agent": True},
        {"id": "hubspot:agency", "vendor": "hubspot", "name": "Agency HubSpot",
         "clientId": "1a2b3c4d-0000-0000-0000-000000000001", "secret": "fake-hubspot-secret-2"},
        {"id": "meta:agency", "vendor": "meta", "name": "Agency Meta",
         "clientId": "1234567890123456", "secret": "fake-meta-secret-3",
         "threadsAppId": "6543210987654321", "threadsSecret": "fake-threads-secret-4"},
        {"id": "asana:x", "vendor": "asana", "name": "No secret", "clientId": "999"},
    ]  # fmt: skip
    settings = get_settings()
    opened = connect_handover.open_sent(settings, send(sent))
    with session_scope() as session:
        shown = connect_handover.summary(session, opened)
        made = connect_handover.bring_in(session, settings, opened)
    assert [a["name"] for a in shown["own_apps"]] == [
        "Agency Google", "Agency HubSpot", "Agency Meta", "No secret",
    ]  # fmt: skip
    assert made["apps"] == [
        "Agency Google (google)",
        "Agency HubSpot (hubspot)",
        "Agency Meta (meta)",
    ]
    assert any("Agency HubSpot: add Ringkeeper's return address" in n for n in made["left"])
    assert any("Google (Ringkeeper has its own: add a Google account" in n for n in made["left"])
    # Google's own servers aren't a plain web connection here: they're a Google account.
    assert any("Gmail (Ringkeeper has its own: add the Google account" in n for n in made["left"])
    assert [a.client_id for a in google_oauth.list_apps(settings)] == [
        "123-abc.apps.googleusercontent.com"
    ]
    # Made for AI tools in Connect: here too, so its accounts go on Google's own servers.
    [google_app] = google_oauth.list_apps(settings)
    assert google_app.made_for_ai
    assert google_app.has_agent
    assert [a.name for a in developer_apps.list_apps(settings, "threads")] == [
        "Agency Meta (Threads)"
    ]
    assert developer_apps.list_apps(settings, "hubspot")[0].client_secret == "fake-hubspot-secret-2"
    with session_scope() as session:
        link = next(
            b for b in session.scalars(select(ProjectInstance)) if b.instance.name == "notes"
        )
        assert link.allowed_tools == ["read_notes", "list_notes"]
    # Sending the same apps again doesn't add them twice.
    again = connect_handover.open_sent(settings, send(sent, "from-connect-2.json"))
    with session_scope() as session, pytest.raises(RuleViolationError, match="nothing new"):
        connect_handover.bring_in(session, settings, again)


def test_never_lists_come_over_and_the_rest_is_said() -> None:
    sent = payload()
    notes, _tickets, crm = sent["clients"][0]["connections"][:3]
    notes["never"] = ["notes__delete_*", "DROP_ALL", "*"]  # Connect's prefix, and one unusable
    crm["never"] = ["send_*"]  # it can't come over yet: its never list is said with it
    sent["everyClient"][0]["never"] = ["fetch_private"]
    settings = get_settings()
    opened = connect_handover.open_sent(settings, send(sent))
    with session_scope() as session:
        shown = connect_handover.summary(session, opened)
        made = connect_handover.bring_in(session, settings, opened)
    assert shown["clients"][0]["connections"][0]["never"] == ["delete_*", "DROP_ALL"]
    assert shown["every_client"][0]["never"] == ["fetch_private"]
    with session_scope() as session:
        never = {i.title: list(i.never) for i in session.scalars(select(Instance))}
    assert never["Notes"] == ["delete_*", "DROP_ALL"]
    assert never["Fetch"] == ["fetch_private"]
    assert never["Tickets"] == []
    assert any("CRM" in n and "put send_* under its Details" in n for n in made["left"])
