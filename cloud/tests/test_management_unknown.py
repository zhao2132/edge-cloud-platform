"""Browser review must preserve command results, the original acknowledgement and the write queue."""
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import commands_api
from app.browser_accounts import set_account
from app.config import Settings
from app.database import connect, initialize
from app.main import create_app


ORIGIN = "https://management.example"
PASSWORD = "test-only-managed-account"
ADMIN_TOKEN = "command-review-test-" + "x" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
RELEASE = {"confirmed_no_execution_in_progress": True, "note": "Checked stopped edge worker on site"}


def node_paths(client, name):
    node = client.post("/api/nodes", json={"name": name}, headers=ADMIN).raise_for_status().json()
    node_id = node["node_id"]
    return (node_id, "/api/nodes/" + node_id + "/commands", "/api/management/nodes/" + node_id,
            {"Authorization": "Bearer " + node["node_token"]})


@pytest.fixture
def site(tmp_path):
    path = tmp_path / "cloud.sqlite"
    with TestClient(create_app(Settings(admin_token=ADMIN_TOKEN, database_path=path)), base_url=ORIGIN) as client:
        yield client, path, node_paths(client, "station")


def sign_in(client, path, role="admin", name="foreman", node_id=None):
    grants = [] if role == "admin" else [{"node_id": node_id}]
    set_account(path, name, PASSWORD, role, grants)
    session = client.post("/api/management/login", headers={"Origin": ORIGIN},
                          json={"username": name, "password": PASSWORD}).raise_for_status().json()
    return {"Origin": ORIGIN, "X-CSRF-Token": session["csrf_token"]}


def enqueue(client, commands, point):
    command_id = str(uuid4())
    client.post(commands, headers=ADMIN, json={
        "command_id": command_id, "collector_id": "101", "tag_id": point, "value": 31, "ttl_seconds": 600,
    }).raise_for_status()
    return command_id


def claim(client, commands, edge):
    return client.post(commands + "/claim", headers=edge).raise_for_status().json()["command"]


def unknown(client, node, point):
    _, commands, _, edge = node
    command_id = enqueue(client, commands, point)
    assert claim(client, commands, edge)["command_id"] == command_id
    client.post(commands + "/" + command_id + "/result", headers=edge, json={
        "status": "UNKNOWN", "code": "READBACK_UNCONFIRMED", "finished_at": commands_api.utc_now().isoformat(),
    }).raise_for_status()
    return command_id


def test_timeout_review_release_late_receipt_and_idempotency(site, monkeypatch):
    client, path, (node_id, commands, management, edge) = site
    edit = sign_in(client, path)
    now = commands_api.utc_now()
    monkeypatch.setattr(commands_api, "utc_now", lambda: now)
    first = enqueue(client, commands, "1001")
    claim(client, commands, edge)
    queued = enqueue(client, commands, "1001")
    listing = management + "/unknown-commands"
    action = management + "/commands/" + first + "/release"
    assert client.post(action, headers=edit, json=RELEASE).status_code == 409
    now += timedelta(seconds=commands_api.RESULT_TIMEOUT_SECONDS + 1)
    pending = client.get(listing).raise_for_status()
    assert pending.headers["cache-control"] == "no-store"
    row, = pending.json()["items"]
    assert (row["command_id"], row["status"], row["released_by"], row["result"]) == (first, "UNKNOWN", None, None)
    assert claim(client, commands, edge) is None
    assert client.post(action, headers=edit, json={**RELEASE, "confirmed_no_execution_in_progress": False}).status_code == 422
    assert client.post(action, headers=edit, json={**RELEASE, "note": "  "}).status_code == 422
    released = client.post(action, headers=edit, json=RELEASE).raise_for_status().json()
    assert (released["released_by"], released["release_source"], released["release_note"]) == ("foreman", "browser", RELEASE["note"])
    assert released["status"] == "UNKNOWN" and released["result"] is None and released["released_at"]
    assert client.get(listing).json() == {"items": [], "next_cursor": None}
    assert client.get(listing + "?view=released").json()["items"] == [released]
    assert claim(client, commands, edge)["command_id"] == queued
    assert claim(client, commands, edge) is None
    receipt = {"status": "SUCCEEDED", "code": "READBACK_MATCHED", "observed_value": 31, "finished_at": now.isoformat()}
    client.post(commands + "/" + first + "/result", headers=edge, json=receipt).raise_for_status()
    other_admin = sign_in(client, path, name="second-admin")
    same = client.post(action, headers=other_admin, json=RELEASE).raise_for_status().json()
    assert (same["released_by"], same["released_at"], same["status"]) == ("foreman", released["released_at"], "SUCCEEDED")
    assert client.post(action, headers=other_admin, json={**RELEASE, "note": "alternative"}).status_code == 409
    assert client.get(listing + "?view=released").json()["items"] == [same]
    machine = client.get(commands + "/" + first, headers=ADMIN).raise_for_status().json()
    assert "released_by" not in machine and "release_source" not in machine
    assert machine["result"]["observed_value"] == 31
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 2


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_only_admin_browser_session_can_review_or_release(site, role):
    client, path, node = site
    node_id, _, root, _ = node
    listing = root + "/unknown-commands"
    action = root + "/commands/" + unknown(client, node, "1001") + "/release"
    assert client.get(listing, headers=ADMIN).status_code == 401
    edit = sign_in(client, path, role=role, node_id=node_id)
    assert client.get(listing).status_code == 403
    assert client.get(listing + "?view=released").status_code == 403
    assert client.post(action, headers=edit, json=RELEASE).status_code == 403
    edit = sign_in(client, path)
    for headers in ({"Origin": ORIGIN}, {"Origin": "https://other.example", "X-CSRF-Token": edit["X-CSRF-Token"]}):
        assert client.post(action, headers=headers, json=RELEASE).status_code == 403
    assert len(client.get(listing).json()["items"]) == 1


def test_review_cursor_survives_release_and_presence_of_legacy_rows(site):
    client, path, node = site
    _, commands, root, _ = node
    edit = sign_in(client, path)
    ordered = [unknown(client, node, str(p)) for p in (1001, 1002, 1003)]
    other = node_paths(client, "other station")
    unrelated = unknown(client, other, "1001")
    listing = root + "/unknown-commands"
    page = client.get(listing, params={"limit": 2}).raise_for_status().json()
    assert [c["command_id"] for c in page["items"]] == ordered[:2] and page["next_cursor"] == ordered[1]
    machine = client.post(commands + "/" + ordered[1] + "/release", headers=ADMIN, json=RELEASE).raise_for_status().json()
    assert "released_by" not in machine and machine["status"] == "UNKNOWN"
    second = client.get(listing, params={"limit": 2, "after": page["next_cursor"]}).raise_for_status().json()
    assert [c["command_id"] for c in second["items"]] == ordered[2:] and second["next_cursor"] is None
    filtered = client.get(listing, params={"device_id": "0101", "point_id": "1003"}).raise_for_status().json()
    assert filtered == second
    assert client.get(listing, params={"point_id": "1003"}).status_code == 422
    assert client.get(listing, params={"after": unrelated}).status_code == 422
    assert client.post(root + "/commands/" + unrelated + "/release", headers=edit, json=RELEASE).status_code == 404
    row, = client.get(listing + "?view=released").json()["items"]
    assert row["release_source"] == "admin_api" and row["released_by"] is None
    # Simulate a store upgraded from a release that saved time and note only.
    with connect(path) as db:
        db.execute("DROP TABLE command_release_actors")
    initialize(path)
    legacy = client.post(root + "/commands/" + ordered[1] + "/release", headers=edit, json=RELEASE).json()
    assert legacy["release_source"] is None and legacy["released_by"] is None
    assert (legacy["release_note"], legacy["released_at"]) == (machine["release_note"], machine["released_at"])
    action = root + "/commands/" + ordered[0] + "/release"
    client.post(action, headers=edit, json=RELEASE).raise_for_status()
    newest = client.get(listing, params={"view": "released", "limit": 1}).raise_for_status().json()
    assert newest["next_cursor"] == ordered[0]
    older = client.get(listing, params={"view": "released", "limit": 1, "after": newest["next_cursor"]}).json()
    assert older == {"items": [legacy], "next_cursor": None}
