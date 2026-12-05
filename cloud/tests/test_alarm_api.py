"""Exercise alarm permissions and the HTTP contract against an isolated cloud."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


TOKEN = "local-alarm-api-test-" + "x" * 32
ADMIN = {"Authorization": "Bearer " + TOKEN}
RULE = {"high": 30.0, "recovery": 28.0, "unit": "°C"}
PUBLIC = ("alarm-rules", "alarms", "alarm-events")


@pytest.fixture
def api(tmp_path):
    with TestClient(create_app(Settings(admin_token=TOKEN, database_path=tmp_path / "alarms.sqlite3"))) as client:
        yield client


def register(api, name="pump"):
    result = api.post("/api/nodes", headers=ADMIN, json={"name": name}).raise_for_status().json()
    return result["node_id"], {"Authorization": "Bearer " + result["node_token"]}


def key(api, node, role="viewer", point="1001"):
    grant = {"node_id": node, "collector_id": "101", "tag_id": point, "can_write": role == "operator"}
    result = api.post("/api/api-keys", headers=ADMIN, json={
        "name": role, "role": role, "grants": [grant],
    }).raise_for_status().json()
    return {"Authorization": "Bearer " + result["api_key"]}, result["key_id"]


def upload(api, node, point, value, minute, *, legacy=False):
    body = {"name": "Temperature", "value": value, "quality": "NORMAL",
            "unit": "°C", "observed_at": f"2026-11-23T12:{minute:02d}:00Z"}
    if legacy:
        url = f"/api/nodes/{node[0]}/telemetry"
        body.update(collector_id="101", tag_id=point)
    else:
        url = f"/api/v1/nodes/{node[0]}/telemetry"
        body.update(spec_version="1.0", device_id="101", point_id=point)
    assert api.post(url, headers=node[1], json=body).status_code == 201


def test_only_admin_configures_and_rule_changes_preserve_open_incident(api):
    node = register(api)
    root = f"/api/v1/nodes/{node[0]}"
    route = root + "/alarm-rules/00101/01001"
    viewer, _ = key(api, node[0])
    operator, _ = key(api, node[0], role="operator")
    for headers, status in (({}, 401), (node[1], 401), (viewer, 403), (operator, 403)):
        assert api.put(route, headers=headers, json=RULE).status_code == status
    saved = api.put(route, headers=ADMIN, json=RULE).raise_for_status().json()
    assert saved == dict(node_id=node[0], device_id="101", point_id="1001", **RULE)
    upload(api, node, "1001", 31.0, 1, legacy=True)
    assert api.put(route, headers=ADMIN, json=RULE).status_code == 200
    assert api.put(route, headers=ADMIN, json={**RULE, "high": 35.0}).status_code == 409
    active = api.get(root + "/alarms?status=ACTIVE", headers=viewer).json()
    assert len(active) == 1 and active[0]["opened_value"] == 31 and active[0]["resolved_at"] is None
    upload(api, node, "1001", 28, 2)
    assert api.put(route, headers=ADMIN, json={**RULE, "high": 35.0}).status_code == 200
    assert api.get(root + "/alarms?status=ACTIVE", headers=viewer).json() == []
    resolved, = api.get(root + "/alarms?status=RESOLVED", headers=viewer).json()
    assert resolved["incident_id"] == active[0]["incident_id"]
    assert resolved["high"] == 30 and resolved["resolved_value"] == 28


def test_scoped_lists_filter_before_limiting_and_respect_revocation(api):
    node, other = register(api), register(api, "other")
    root = f"/api/v1/nodes/{node[0]}"
    viewer, key_id = key(api, node[0])
    for point in ("1001", "1002"):
        api.put(root + "/alarm-rules/101/" + point, headers=ADMIN, json=RULE).raise_for_status()
    upload(api, node, "1002", 39, 1)  # Earliest cursor belongs to a hidden point.
    upload(api, node, "1001", 31, 2)
    upload(api, node, "1001", 28, 3)
    upload(api, node, "1002", 27, 4)
    upload(api, node, "1002", 38, 5)  # Newest incident belongs to a hidden point too.
    for name in PUBLIC:
        page = api.get(root + "/" + name, headers=viewer, params={"limit": 1})
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert [item["point_id"] for item in page.json()] == ["1001"]
        assert api.get(root + "/" + name, headers=viewer, params={"device_id": "101", "point_id": "1002"}).status_code == 403
        assert api.get(f"/api/v1/nodes/{other[0]}/{name}", headers=viewer).status_code == 403
        assert api.get(root + "/" + name, headers=node[1]).status_code == 401
    first, = api.get(root + "/alarm-events?limit=1", headers=viewer).json()
    second, = api.get(root + "/alarm-events", headers=viewer, params={"after": first["transition_id"]}).json()
    assert (first["status"], second["status"]) == ("ACTIVE", "RESOLVED")
    assert first["incident_id"] == second["incident_id"]
    assert int(first["transition_id"]) < int(second["transition_id"])
    assert api.get(root + "/alarm-events", headers=viewer, params={"after": second["transition_id"]}).json() == []
    api.post(f"/api/api-keys/{key_id}/revoke", headers=ADMIN).raise_for_status()
    for name in PUBLIC:
        assert api.get(root + "/" + name, headers=viewer).status_code == 401


def test_reject_invalid_alarm_limits_filters_and_nonexistent_nodes(api):
    node, _ = register(api)
    root = f"/api/v1/nodes/{node}"
    for name in PUBLIC:
        for query in ("limit=0", "limit=101", "device_id=101", "device_id=101&point_id=18446744073709551616"):
            assert api.get(f"{root}/{name}?{query}", headers=ADMIN).status_code == 422
        assert api.get(f"/api/v1/nodes/{uuid4()}/{name}", headers=ADMIN).status_code == 404
    for bad in ("-1", "nan", "9223372036854775808"):
        assert api.get(root + "/alarm-events", headers=ADMIN, params={"after": bad}).status_code == 422
    for change in ({"high": "31"}, {"high": True}, {"recovery": 31}, {"recovery": 30}, {"unit": ""}):
        assert api.put(root + "/alarm-rules/101/1001", headers=ADMIN, json={**RULE, **change}).status_code == 422
    large = {"high": 9007199254740993, "recovery": 9007199254740992, "unit": "counts"}
    assert api.put(root + "/alarm-rules/101/1001", headers=ADMIN, json=large).raise_for_status().json()["high"] == large["high"]
