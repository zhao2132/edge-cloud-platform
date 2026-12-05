"""Bounded telemetry export for an independently checkpointed consumer."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import connect
from app.main import create_app


ADMIN_TOKEN = "history-test-administrator-" + "x" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def history_api(tmp_path):
    settings = Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "history.sqlite")
    with TestClient(create_app(settings)) as client:
        yield client, settings.database_path


def register(client, name):
    return client.post("/api/nodes", headers=ADMIN, json={"name": name}).raise_for_status().json()


def auth(token):
    return {"Authorization": "Bearer " + token}


def viewer(client, grants):
    response = client.post("/api/api-keys", headers=ADMIN,
                           json={"name": "Analytics", "role": "viewer", "grants": grants})
    return response.raise_for_status().json()


def upload(client, node, *, point="1001", value=26.5, observed="2026-12-01T10:00:00Z", legacy=False):
    body = {"spec_version": "1.0", "device_id": "101", "point_id": point, "name": "probe", "unit": "°C",
            "value": value, "quality": "NORMAL", "observed_at": observed}
    path = f"/api/v1/nodes/{node['node_id']}/telemetry"
    if legacy:
        body.pop("spec_version")
        body["collector_id"] = body.pop("device_id")
        body["tag_id"] = body.pop("point_id")
        body.pop("unit")
        path = f"/api/nodes/{node['node_id']}/telemetry"
    response = client.post(path, headers=auth(node["node_token"]), json=body).raise_for_status().json()
    return str(response["record_id"]) if legacy else response["event_id"]


def history(node):
    return f"/api/v1/nodes/{node['node_id']}/telemetry/history"


def ids(page):
    return [event["event_id"] for event in page["events"]]


def test_scoped_snapshot_is_stable_while_new_data_arrives(history_api):
    client, _ = history_api
    node, other = register(client, "Pump"), register(client, "Unrelated")
    scope = [{"node_id": node["node_id"], "collector_id": "101", "tag_id": point} for point in ("1001", "1002")]
    key = viewer(client, scope)
    headers = auth(key["api_key"])
    first_id = upload(client, node)
    upload(client, node, point="1003", value="hidden-point")
    upload(client, other, value="hidden-node")
    second_id = upload(client, node, point="1002")
    third_id = upload(client, node, point="1001")
    upload(client, node, point="1003")
    response = client.get(history(node), headers=headers, params={"limit": 1})
    response.raise_for_status()
    assert response.headers["cache-control"] == "no-store"
    page = response.json()
    assert (ids(page), page["through"], page["next_cursor"], page["has_more"]) == (
        [first_id], third_id, first_id, True)

    new_id = upload(client, node, point="1002")
    middle = client.get(history(node), headers=headers, params={
        "after": page["next_cursor"], "through": page["through"], "limit": 1,
    }).raise_for_status().json()
    assert (ids(middle), middle["next_cursor"], middle["has_more"]) == ([second_id], second_id, True)
    last = client.get(history(node), headers=headers, params={
        "after": middle["next_cursor"], "through": middle["through"], "limit": 1,
    }).raise_for_status().json()
    assert (ids(last), last["next_cursor"], last["through"], last["has_more"]) == (
        [third_id], third_id, third_id, False)
    following = client.get(history(node), headers=headers, params={"after": last["next_cursor"]}).raise_for_status().json()
    assert (ids(following), following["next_cursor"], following["through"], following["has_more"]) == (
        [new_id], new_id, new_id, False)
    assert client.get(history(other), headers=headers).status_code == 403
    assert client.get(history(node), headers=headers,
                      params={"device_id": "101", "point_id": "1003"}).status_code == 403
    assert client.get(history(node), headers=auth(node["node_token"])).status_code == 401
    client.post(f"/api/api-keys/{key['key_id']}/revoke", headers=ADMIN).raise_for_status()
    assert client.get(history(node), headers=headers).status_code == 401


def test_time_window_inclusive_exclusive_and_legacy_rows(history_api):
    client, _ = history_api
    node = register(client, "Pump")
    upload(client, node, observed="2026-12-01T09:59:59.999999Z")
    first_id = upload(client, node, observed="2026-12-01T18:00:00+08:00", legacy=True)
    second_id = upload(client, node, observed="2026-12-01T10:00:00.000001Z")
    third_id = upload(client, node, observed="2026-12-01T10:00:00Z")  # out of observed order
    upload(client, node, point="1002")
    final_id = upload(client, node, observed="2026-12-01T10:00:00.000002Z")
    query = {"device_id": "0101", "point_id": "01001", "observed_from": "2026-12-01T10:00:00Z",
             "observed_before": "2026-12-01T18:00:00.000002+08:00", "limit": 2}
    page = client.get(history(node), headers=ADMIN, params=query).raise_for_status().json()
    assert ids(page) == [first_id, second_id] and page["events"][0]["unit"] is None
    assert page["through"] == final_id and page["has_more"] and page["next_cursor"] == second_id
    tail = client.get(history(node), headers=ADMIN, params={
        **query, "after": page["next_cursor"], "through": page["through"],
    }).raise_for_status().json()
    assert (ids(tail), tail["next_cursor"], tail["has_more"]) == ([third_id], final_id, False)
    empty = client.get(history(node), headers=ADMIN, params={
        "device_id": "101", "point_id": "1001", "observed_from": "2027-01-01T00:00:00Z",
    }).raise_for_status().json()
    assert empty == {"events": [], "next_cursor": final_id, "through": final_id, "has_more": False}
    # A delayed observation that falls inside the window still has a new ingestion ID.
    delayed = upload(client, node, observed="2026-12-01T10:00:00Z")
    following = client.get(history(node), headers=ADMIN, params={**query, "after": final_id}).raise_for_status().json()
    assert ids(following) == [delayed]


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 1001}, {"after": "-1"}, {"after": "1.5"}, {"after": "9223372036854775808"},
    {"through": "x"}, {"through": "9223372036854775808"}, {"through": "1"}, {"after": "1"},
    {"device_id": "101"}, {"device_id": "18446744073709551616", "point_id": "1001"},
    {"observed_from": "2026-12-01T10:00:00"}, {"observed_before": "invalid"},
    {"observed_from": "2026-12-01T10:00:00Z", "observed_before": "2026-12-01T10:00:00Z"},
])
def test_history_rejects_invalid_requests_without_jumping_cursor(history_api, params):
    client, _ = history_api
    node = register(client, "Empty")
    assert client.get(history(node), headers=ADMIN).json() == {
        "events": [], "next_cursor": "0", "through": "0", "has_more": False,
    }
    assert client.get(history(node), headers=ADMIN, params=params).status_code == 422


def test_large_record_ids_remain_strings_and_boundary_is_scoped(history_api):
    client, path = history_api
    node = register(client, "Imported pump")
    with connect(path) as db:
        db.execute("""INSERT INTO telemetry(record_id,node_id,collector_id,tag_id,name,value_json,
            quality,observed_at,received_at,unit) VALUES (?,?,?,?,?,?,?,?,?,?)""", (
            9007199254740993, node["node_id"], "101", "1001", "temperature", "26.5", "NORMAL",
            "2026-12-01T10:00:00+00:00", "2026-12-01T10:00:01+00:00", "°C"))
    page = client.get(history(node), headers=ADMIN, params={"after": "9007199254740992"}).raise_for_status().json()
    assert (ids(page), page["next_cursor"], page["through"]) == (
        ["9007199254740993"], "9007199254740993", "9007199254740993")
    key = viewer(client, [{"node_id": node["node_id"], "collector_id": "101", "tag_id": "1002"}])
    assert client.get(history(node), headers=auth(key["api_key"]),
                      params={"through": page["through"]}).status_code == 422
    assert client.get(f"/api/v1/nodes/{uuid4()}/telemetry/history", headers=ADMIN).status_code == 404
