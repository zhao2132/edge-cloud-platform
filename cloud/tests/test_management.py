"""Exercise the browser account → scoped selection → alarm editing workflow over HTTP."""
import pytest
from fastapi.testclient import TestClient

from app.browser_accounts import set_account
from app.config import Settings
from app.main import create_app
from app.management import COOKIE, PREFIX


ORIGIN = "https://factory.example"
LOCAL = "http://127.0.0.1:18000"
PASSWORD = "test-fixture-password"
TOKEN = "management-test-admin-" + "x" * 32
ADMIN = {"Authorization": "Bearer " + TOKEN}
RULE = {"high": 30, "recovery": 26, "unit": "°C"}


@pytest.fixture
def api(tmp_path):
    settings = Settings(admin_token=TOKEN, database_path=tmp_path / "cloud.sqlite")
    with TestClient(create_app(settings), base_url=ORIGIN) as client:
        yield client, settings.database_path


def sign_in(client, username="supervisor", origin=ORIGIN):
    return client.post(PREFIX + "/login", headers={"Origin": origin},
                       json={"username": username, "password": PASSWORD}).raise_for_status()


def register(client, name):
    return client.post("/api/nodes", headers=ADMIN, json={"name": name}).raise_for_status().json()


def report(client, node, point, value, minute):
    return client.post(f"/api/v1/nodes/{node['node_id']}/telemetry",
                       headers={"Authorization": "Bearer " + node["node_token"]},
                       json={"spec_version": "1.0", "device_id": "101", "point_id": point,
                             "name": "probe-" + point, "value": value, "quality": "NORMAL", "unit": "°C",
                             "observed_at": f"2026-11-24T12:{minute:02d}:00Z"}).raise_for_status()


def test_browser_session_and_cross_origin_boundaries(api):
    client, path = api
    set_account(path, "supervisor", PASSWORD, "admin")
    assert client.get(PREFIX + "/me", headers=ADMIN).status_code == 401
    body = {"username": "supervisor", "password": PASSWORD}
    for origin in ("https://outside.example", ORIGIN + ":444", "http://factory.example", "null", None):
        headers = {"Origin": origin} if origin else {}
        assert client.post(PREFIX + "/login", json=body, headers=headers).status_code == 403
    for name in ("supervisor", "missing"):
        reply = client.post(PREFIX + "/login", json={"username": name, "password": "wrong-password"},
                            headers={"Origin": ORIGIN})
        assert reply.status_code == 401 and reply.json() == {"detail": "Incorrect username or password"}

    signed = sign_in(client)
    assert signed.headers["cache-control"] == "no-store"
    cookie = signed.headers["set-cookie"].lower()
    for attribute in ("secure", "httponly", "samesite=strict", "path=" + PREFIX):
        assert attribute in cookie
    payload = signed.json()
    assert set(payload) == {"username", "role", "csrf_token"}
    assert payload["role"] == "admin" and client.get(PREFIX + "/me").json() == payload
    assert client.get("/api/nodes").status_code == 401  # Browser authority stays under its own prefix.
    token = client.cookies[COOKIE]
    for headers in ({"Origin": ORIGIN}, {"X-CSRF-Token": payload["csrf_token"]},
                    {"Origin": "https://outside.example", "X-CSRF-Token": payload["csrf_token"]}):
        assert client.post(PREFIX + "/logout", headers=headers).status_code == 403
    headers = {"Origin": ORIGIN, "X-CSRF-Token": payload["csrf_token"]}
    assert client.post(PREFIX + "/logout", headers=headers).status_code == 204
    assert client.get(PREFIX + "/me", headers={"Cookie": f"{COOKIE}={token}"}).status_code == 401


@pytest.mark.parametrize(("base", "peer", "accepted"), [
    (LOCAL, "127.0.0.1", True), ("http://[::1]:8080", "::1", True),
    ("http://factory.example", "127.0.0.1", False), (LOCAL, "192.0.2.20", False),
])
def test_cleartext_login_only_on_actual_loopback(tmp_path, base, peer, accepted):
    settings = Settings(admin_token=TOKEN, database_path=tmp_path / "local.sqlite")
    with TestClient(create_app(settings), base_url=base, client=(peer, 32323)) as client:
        set_account(settings.database_path, "supervisor", PASSWORD, "admin")
        response = client.post(PREFIX + "/login", headers={"Origin": base},
                               json={"username": "supervisor", "password": PASSWORD})
        if accepted:
            assert response.status_code == 200
            assert "secure" not in response.headers["set-cookie"].lower()
            assert client.get(PREFIX + "/me").status_code == 200
        else:
            assert response.status_code == 403 and "set-cookie" not in response.headers


def test_admin_rule_editor_and_scoped_browser_reads(api):
    client, path = api
    node, hidden = register(client, "line A"), register(client, "line B")
    root = PREFIX + "/nodes/" + node["node_id"]
    target = root + "/alarm-rules/101/"
    report(client, node, "1001", 21, 1)
    report(client, node, "1002", 22, 1)
    # A quiet point must still be selectable after a busier point generated a whole history page.
    for _ in range(100):
        report(client, node, "1002", 22, 1)
    set_account(path, "supervisor", PASSWORD, "admin")
    csrf = sign_in(client).json()["csrf_token"]
    edit = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
    assert {v["name"] for v in client.get(PREFIX + "/nodes").json()} == {"line A", "line B"}
    assert client.put(target + "1001", headers={"Origin": ORIGIN}, json=RULE).status_code == 403
    assert client.put(target + "1001", headers=edit, json={**RULE, "recovery": 30}).status_code == 422
    for point in ("1001", "1002", "1003"):  # 1003 already has a rule, but has not reported.
        assert client.put(target + point, headers=edit, json=RULE).status_code == 200
    assert client.get(root + "/points").json() == [
        {"device_id": "101", "point_id": p, "name": name, "unit": "°C"}
        for p, name in (("1001", "probe-1001"), ("1002", "probe-1002"), ("1003", None))]
    for point in ("1001", "1002"):
        report(client, node, point, 33, 2)
    assert client.put(target + "1001", headers=edit, json={**RULE, "high": 32}).status_code == 409
    old_cookie = client.cookies[COOKIE]
    for role in ("operator", "viewer"):
        set_account(path, role, PASSWORD, role, [dict(node_id=node["node_id"], collector_id="101",
                                                     tag_id="1001", can_write=role == "operator")])
        current_csrf = sign_in(client, role).json()["csrf_token"]
        assert current_csrf != csrf
        assert [v["node_id"] for v in client.get(PREFIX + "/nodes").json()] == [node["node_id"]]
        assert client.get(PREFIX + "/nodes/" + hidden["node_id"] + "/points").status_code == 403
        for resource in ("points", "alarm-rules", "alarms"):
            output = client.get(root + "/" + resource).raise_for_status().json()
            assert [v["point_id"] for v in output] == ["1001"]
        for resource in ("alarm-rules", "alarms"):
            assert client.get(root + "/" + resource, params={"device_id": "101", "point_id": "1002"}).status_code == 403
        assert client.put(target + "1001", headers={"Origin": ORIGIN, "X-CSRF-Token": current_csrf},
                          json=RULE).status_code == 403
    assert client.get(PREFIX + "/me", headers={"Cookie": f"{COOKIE}={old_cookie}"}).status_code == 401
    report(client, node, "1001", 26, 3)
    assert client.get(root + "/alarms?status=ACTIVE").json() == []
    assert client.get(root + "/alarms?status=RESOLVED").json()[0]["resolved_value"] == 26


def test_login_failure_budget_is_bounded(api):
    client, _ = api
    for attempt in range(9):
        result = client.post(PREFIX + "/login", headers={"Origin": ORIGIN},
                             json={"username": "unknown", "password": "wrong"})
        assert result.status_code == (401 if attempt < 8 else 429)
    assert result.headers["retry-after"] == "60"
