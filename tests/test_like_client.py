"""New client like this: the same switches and tools to add, each tool's settings copied once it's
added with the new client's own key, and never a key, a sign-in or a client's data."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from ringkeeper.models import Instance, InstanceType
from ringkeeper.services import clients, like_client
from tests import test_web_api
from tests.helpers import make_instance

setup_code, admin, owner = test_web_api.setup_code, test_web_api.admin, test_web_api.owner


def _connection(owner: TestClient, name: str, client: str, **fields: object) -> None:
    body = {"name": name, "type": "n8n", "env": "dev", "owner": client, "secret": "k",
            "base_url": f"https://{name}.example.com", **fields}  # fmt: skip
    made = owner.post("/connections", json=body)
    assert made.status_code == 201, made.text


def test_a_new_client_like_another_gets_its_switches_and_a_list_of_tools(
    owner: TestClient, session: Session
) -> None:
    owner.post("/clients", json={"name": "Acme Roofing"})
    owner.put("/clients/acme-roofing/look-only", json={"on": True})
    owner.put("/clients/acme-roofing/use-without-switching", json={"allowed": False})
    _connection(owner, "acme-n8n", "Acme Roofing")
    _connection(owner, "acme-n8n-two", "Acme Roofing")  # the same tool twice: listed once
    _connection(
        owner,
        "acme-github",
        "Acme Roofing",
        type="github",
        base_url=None,
        secret="github_pat_made_up_for_tests",
    )

    made = owner.post("/clients/acme-roofing/like-this", json={"name": "Brightside Bakery"})
    assert made.status_code == 200, made.text
    new = made.json()
    assert (new["slug"], new["look_only"], new["use_without_switching"]) == (
        "brightside-bakery", True, False)  # fmt: skip
    assert new["connections"] == 0  # no key is copied, so no connection is

    listed = owner.get("/clients/brightside-bakery/to-add").json()
    assert listed["like"] == "Acme Roofing"
    assert [(t["start"], t["added"]) for t in listed["tools"]] == [
        ("github", False), ("n8n", False)]  # fmt: skip

    # Added with the new client's own key: ticked off.
    _connection(owner, "bakery-n8n", "Brightside Bakery")
    tools = owner.get("/clients/brightside-bakery/to-add").json()["tools"]
    assert [(t["start"], t["added"]) for t in tools] == [("github", False), ("n8n", True)]

    # Put away: no list, and later tools get no settings copied.
    assert owner.delete("/clients/brightside-bakery/to-add").status_code == 200
    assert owner.get("/clients/brightside-bakery/to-add").json() is None
    # A client not made like another has no list.
    assert owner.get("/clients/acme-roofing/to-add").json() is None


def test_a_name_thats_taken_is_refused(owner: TestClient) -> None:
    owner.post("/clients", json={"name": "Acme Roofing"})
    owner.post("/clients", json={"name": "Brightside Bakery"})
    taken = owner.post("/clients/acme-roofing/like-this", json={"name": "brightside bakery"})
    assert taken.status_code == 409, taken.text
    assert "already a client named" in taken.json()["detail"]
    kept = owner.post("/clients/acme-roofing/like-this", json={"name": "You"})
    assert kept.status_code == 422, kept.text
    missing = owner.post("/clients/nobody/like-this", json={"name": "Cedar Dental"})
    assert missing.status_code == 404, missing.text


def test_each_tools_rules_are_copied_when_its_added_but_never_its_key_or_data(
    session: Session,
) -> None:
    clients.ensure(session, "Acme Roofing")
    rules = {
        "tool_rules": {"delete_workflow": "off", "list_workflows": "read"},
        "write_rules": {"send": "approve"},
        "drafts_only": True,
        "hold_drafts": True,
        "email": "owner@acme.example",  # a client's data: never copied
        "remote": "notion",
    }
    make_instance(session, "acme-notion", type=InstanceType.MCP, owner="acme-roofing",
                  config=rules, secret_ref="aws-sm://ringkeeper/acme-notion")  # fmt: skip
    like_client.create(session, "acme-roofing", "Brightside Bakery")

    mine = {"remote": "notion", "write_rules": {"send": "read"}}
    added = make_instance(session, "bakery-notion", type=InstanceType.MCP,
                          owner="brightside-bakery", config=mine)  # fmt: skip
    assert added.config["tool_rules"] == {"delete_workflow": "off", "list_workflows": "read"}
    assert added.config["drafts_only"] is True
    assert added.config["hold_drafts"] is True
    assert added.config["write_rules"] == {"send": "read"}  # its own choice is kept
    assert "email" not in added.config
    assert added.secret_ref == "aws-sm://ringkeeper/bakery-notion"

    # Another tool, or a client not made like another: nothing is copied.
    other = make_instance(session, "bakery-other", type=InstanceType.MCP,
                          owner="brightside-bakery", config={"remote": "airtable"})  # fmt: skip
    assert other.config == {"remote": "airtable"}
    plain = make_instance(session, "acme-notion-2", type=InstanceType.MCP, owner="acme-roofing",
                          config={"remote": "notion"})  # fmt: skip
    assert plain.config == {"remote": "notion"}


def test_the_catalog_entry_that_adds_a_tool_like_it(session: Session) -> None:
    def start(type: InstanceType, config: dict[str, object]) -> str:
        return like_client.start_key(Instance(type=type, config=config))

    assert start(InstanceType.MCP, {"remote": "notion"}) == "notion"
    assert start(InstanceType.VENDOR, {"vendor": "google_ads"}) == "google_ads"
    assert start(InstanceType.AIRTABLE, {}) == "airtable"
    assert start(InstanceType.MAILBOX, {"drafts_only": True}) == "mailbox"
