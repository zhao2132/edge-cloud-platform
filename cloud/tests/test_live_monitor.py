"""Discovery and chart ordering must survive noisy neighbours and offline replay."""
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.command_models import CommandResult
from app.config import Settings
from app.main import create_app


ADMIN = {"Authorization": "Bearer " + "q" * 40}
SAMPLE = dict(spec_version="1.0", device_id="101", point_id="1", name="pressure",
              value=24, unit="kPa", quality="NORMAL", observed_at="2026-12-31T08:00:00.000002Z")


@pytest.fixture
def monitor(tmp_path):
    with TestClient(create_app(Settings("q" * 40, tmp_path / "monitor.db")),
                    raise_server_exceptions=False) as api:
        node = api.post("/api/nodes", headers=ADMIN, json={"name": "station"}).raise_for_status().json()
        path = "/api/v1/nodes/" + node["node_id"]
        auth = {"Authorization": "Bearer " + node["node_token"]}
        key = api.post("/api/api-keys", headers=ADMIN, json={
            "name": "read", "role": "viewer",
            "grants": [{"node_id": node["node_id"], "collector_id": "101", "tag_id": tag}
                       for tag in ("1", "2", "3")],
        }).raise_for_status().json()
        yield api, path, auth, {"Authorization": "Bearer " + key["api_key"]}


def test_catalog_includes_idle_and_configured_points_without_expanding_access(monitor):
    api, path, auth, viewer = monitor
    api.post(path + "/telemetry", headers=auth, json=SAMPLE).raise_for_status()
    for n in range(101):
        api.post(path + "/telemetry", headers=auth, json=dict(
            SAMPLE, point_id="2", name="speed", unit="rpm", value=n)).raise_for_status()
    for tag in ("3", "4"):
        api.put(path + "/alarm-rules/101/" + tag, headers=ADMIN,
                json={"high": 99, "recovery": 95, "unit": "°C"}).raise_for_status()
    api.post(path + "/telemetry", headers=auth, json=dict(SAMPLE, point_id="4")).raise_for_status()
    recent = api.get(path + "/telemetry?limit=100", headers=viewer).json()
    assert {r["point_id"] for r in recent} == {"2"}
    catalog = api.get(path + "/points", headers=viewer)
    assert catalog.status_code == 200 and catalog.headers["cache-control"] == "no-store"
    assert catalog.json() == [
        {"device_id": "101", "point_id": "1", "name": "pressure", "unit": "kPa"},
        {"device_id": "101", "point_id": "2", "name": "speed", "unit": "rpm"},
        {"device_id": "101", "point_id": "3", "name": None, "unit": "°C"},
    ]
    assert len(api.get(path + "/points", headers=ADMIN).json()) == 4
    assert api.get(path + "/points", headers=auth).status_code == 401


def test_latest_observation_survives_replay_and_preserves_history_cursor(monitor):
    api, path, auth, viewer = monitor
    route = path + "/telemetry"
    for index in range(104):
        # Two contemporaneous corrections followed by a large older backlog.
        entry = dict(SAMPLE, value=index)
        if index > 1:
            entry["observed_at"] = "2026-12-31T09:00:00.000001+01:00"
        api.post(route, headers=auth, json=entry).raise_for_status()
    params = dict(device_id="101", point_id="1", limit=3)
    assert [r["value"] for r in api.get(route, params=params, headers=viewer).json()] == [103, 102, 101]
    params["order_by"] = "observed_at"
    latest = api.get(route, params=params, headers=viewer).raise_for_status().json()
    assert [r["value"] for r in latest] == [1, 0, 103]
    page = api.get(route + "/history?limit=2", headers=viewer).json()
    assert page["next_cursor"] == "2" and page["through"] == "104"
    assert api.get(route, params={"order_by": "observed_at"}, headers=viewer).status_code == 422
    assert api.get(route, params=dict(params, point_id="4"), headers=viewer).status_code == 403
    assert api.get(route, params=dict(params, order_by="wrong"), headers=viewer).status_code == 422


@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_unrepresentable_utc_is_a_validation_error(monitor, stamp):
    api, path, auth, _ = monitor
    result = api.post(path + "/telemetry", headers=auth, json=dict(SAMPLE, observed_at=stamp))
    assert result.status_code == 422
    legacy = dict(SAMPLE, observed_at=stamp, collector_id="101", tag_id="1")
    for key in ("spec_version", "device_id", "point_id"):
        legacy.pop(key)
    assert api.post(path.replace("/v1/", "/") + "/telemetry", headers=auth, json=legacy).status_code == 422
    assert api.post("/api/api-keys", headers=ADMIN, json={
        "name": "test", "role": "viewer", "expires_at": stamp,
        "grants": [{"node_id": path.split("/")[-1]}],
    }).status_code == 422
    with pytest.raises(ValidationError):
        CommandResult(status="FAILED", code="WRITE_REJECTED", finished_at=stamp)
    assert api.get(path + "/telemetry", headers=ADMIN).json() == []
