"""Bridge behavior / 验证真实契约转换、权限隔离和云端入库。"""

import io
import json
import os
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from uuid import uuid4

import pytest
pytest.importorskip("bluebird_sdk", reason="Optional BlueBird SDK is supplied separately")

from bluebird_sdk import BlueBirdError
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app
from bridge.config import BridgeConfig, BridgeError, TagTarget, load_credentials
from bridge.mapping import to_telemetry
from bridge.provision import provision
from bridge.runner import poll_once
from bridge.transport import cloud_request, edge_client

ADMIN_TOKEN = "test-admin-" + "a" * 32
NODE_TOKEN = "test-node-" + "n" * 32
EDGE_SECRET = "test-edge-secret-" + "s" * 32
MAX_ID = "18446744073709551615"
TARGET = TagTarget(collector_id=MAX_ID, tag_id="1001")


def envelope(**changes):
    data = {
        "collectorId": int(MAX_ID), "tagId": 1001, "name": "temperature",
        "value": 26.5, "timeStamp": "2026-11-11T12:00:00+08:00",
        "state": "NORMAL", "quality": "NORMAL", "tagType": "Real",
        "valueType": "Double", "errorMessage": "",
    }
    data.update(changes)
    return {"success": True, "code": 200, "data": data, "message": None}


def config_values(tmp_path, **changes):
    result = {
        "bluebird_url": "http://127.0.0.1:9166",
        "bluebird_credentials_file": str(tmp_path / "credentials.json"),
        "cloud_url": "http://127.0.0.1:8000", "cloud_node_id": str(uuid4()),
        "cloud_node_token": NODE_TOKEN,
        "outbox_path": str(tmp_path / "telemetry.sqlite3"),
        "targets": [{"collector_id": MAX_ID, "tag_id": "1001"}],
    }
    result.update(changes)
    return result


@pytest.fixture
def config(tmp_path):
    return BridgeConfig.model_validate(config_values(tmp_path))


class EdgeStub:
    def __init__(self, replies):
        self.replies = replies

    def get_tag_value(self, collector_id, tag_id):
        assert type(collector_id) is int and type(tag_id) is int
        response = self.replies[tag_id]
        if isinstance(response, Exception):
            raise response
        return response


def acknowledgement(config, body, **changes):
    result = {
        **body, "node_id": str(config.cloud_node_id), "event_id": "1", "type": "telemetry",
        "received_at": "2026-11-11T04:00:01Z",
    }
    result.update(changes)
    return result


@pytest.mark.parametrize("pascal", [False, True])
def test_current_bluebird_contract_and_pascal_case_are_supported(pascal):
    payload = envelope()
    if pascal:
        payload["data"] = {key[0].upper() + key[1:]: value for key, value in payload["data"].items()}
        payload = {key[0].upper() + key[1:]: value for key, value in payload.items()}
    record = to_telemetry(payload, TARGET)
    assert record.collector_id == MAX_ID
    assert record.tag_id == "1001"
    assert record.value == 26.5
    assert record.observed_at == datetime(2026, 11, 11, 4, tzinfo=timezone.utc)
    assert record.quality == "NORMAL"


@pytest.mark.parametrize("identifier", [int(MAX_ID), MAX_ID])
def test_uint64_identifiers_never_pass_through_floating_point(identifier):
    assert to_telemetry(envelope(collectorId=identifier), TARGET).collector_id == MAX_ID


@pytest.mark.parametrize("value", [True, False, 42, 26.5, "26.5"])
def test_scalar_type_is_preserved(value):
    record = to_telemetry(envelope(value=value), TARGET)
    assert type(record.value) is type(value)
    assert record.value == value


@pytest.mark.parametrize("changes", [
    {"collectorId": float(MAX_ID)}, {"collectorId": True}, {"collectorId": 2**64},
    {"collectorId": -1}, {"collectorId": "99"}, {"tagId": "1002"},
    {"value": None}, {"value": []}, {"value": {}}, {"value": float("nan")},
    {"value": float("inf")}, {"value": "x" * 1025}, {"name": " "},
    {"quality": "unknown", "state": "unknown"}, {"quality": "ERROR", "state": "NORMAL"},
    {"timeStamp": "not-a-timestamp"},
])
def test_invalid_or_wrong_target_data_is_rejected(changes):
    with pytest.raises(BridgeError):
        to_telemetry(envelope(**changes), TARGET)


@pytest.mark.parametrize("quality", ["NORMAL", "ERROR", "LOST"])
def test_sensor_quality_is_preserved_and_legacy_state_can_supply_it(quality):
    payload = envelope(state=quality)
    del payload["data"]["quality"]
    assert to_telemetry(payload, TARGET).quality == quality


@pytest.mark.parametrize("payload", [
    [], {}, {"success": False, "code": 200, "data": {}},
    {"success": True, "code": 500, "data": {}},
    {"success": 1, "code": 200, "data": {}},
    {"success": True, "code": 200, "data": []},
])
def test_http_success_alone_does_not_make_a_valid_sample(payload):
    with pytest.raises(BridgeError):
        to_telemetry(payload, TARGET)


def test_conflicting_case_duplicate_fields_are_rejected():
    payload = envelope()
    payload["data"]["Value"] = 999
    with pytest.raises(BridgeError):
        to_telemetry(payload, TARGET)


def test_naive_time_requires_explicit_source_timezone():
    payload = envelope(timeStamp="2026-11-11T12:00:00")
    with pytest.raises(BridgeError, match="source_timezone"):
        to_telemetry(payload, TARGET)
    result = to_telemetry(payload, TARGET, "Asia/Shanghai")
    assert result.observed_at == datetime(2026, 11, 11, 4, tzinfo=timezone.utc)


@pytest.mark.parametrize("timestamp", ["2026-11-01T01:30:00", "2026-03-08T02:30:00"])
def test_ambiguous_and_nonexistent_dst_local_times_are_rejected(timestamp):
    with pytest.raises(BridgeError, match="local time"):
        to_telemetry(envelope(timeStamp=timestamp), TARGET, "America/Chicago")


@pytest.mark.parametrize("offset,hour", [("-05:00", 6), ("-06:00", 7)])
def test_explicit_offset_resolves_dst_ambiguity(offset, hour):
    record = to_telemetry(envelope(timeStamp="2026-11-01T01:30:00" + offset), TARGET, "Asia/Shanghai")
    assert record.observed_at == datetime(2026, 11, 1, hour, 30, tzinfo=timezone.utc)


def test_uninitialized_dotnet_timestamp_is_not_treated_as_a_measurement():
    with pytest.raises(BridgeError, match="Uninitialized"):
        to_telemetry(envelope(timeStamp="0001-01-01T00:00:00"), TARGET, "UTC")


@pytest.mark.parametrize("changes", [
    {"cloud_url": "file:///tmp/cloud"}, {"bluebird_url": "http://user:secret@localhost"},
    {"cloud_url": "http://localhost?token=secret"}, {"cloud_url": "http://localhost:bad"},
    {"cloud_node_token": "short"}, {"targets": []}, {"poll_seconds": 0},
    {"timeout_seconds": float("nan")}, {"source_timezone": "Missing/Timezone"},
    {"targets": [{"collector_id": "1", "tag_id": "2"}, {"collector_id": "01", "tag_id": "02"}]},
])
def test_invalid_configuration_is_rejected(tmp_path, changes):
    with pytest.raises(ValidationError):
        BridgeConfig.model_validate(config_values(tmp_path, **changes))


def test_config_file_paths_are_relative_to_config_not_current_directory(tmp_path):
    values = config_values(tmp_path, bluebird_credentials_file="credentials.json", outbox_path="local/queue.sqlite3")
    path = tmp_path / "bridge.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    loaded = BridgeConfig.load(path)
    assert loaded.bluebird_credentials_file == tmp_path / "credentials.json"
    assert loaded.outbox_path == tmp_path / "local/queue.sqlite3"
    assert NODE_TOKEN not in repr(loaded)
    assert NODE_TOKEN not in loaded.model_dump_json()


@pytest.mark.parametrize("pascal", [False, True])
def test_credential_file_supports_existing_serializer_casing(tmp_path, pascal):
    path = tmp_path / "credentials.json"
    keys = ("InstanceId", "SecretKey") if pascal else ("instanceId", "secretKey")
    path.write_text(json.dumps({keys[0]: "test-instance", keys[1]: EDGE_SECRET}), encoding="utf-8")
    assert load_credentials(path) == ("test-instance", EDGE_SECRET)


def test_invalid_credential_diagnostic_does_not_echo_secret(tmp_path):
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"secretKey": EDGE_SECRET}), encoding="utf-8")
    with pytest.raises(BridgeError) as raised:
        load_credentials(path)
    assert EDGE_SECRET not in str(raised.value)


def test_reused_sdk_requests_only_read_scope_and_keeps_secret_local(config):
    config.bluebird_credentials_file.write_text(
        json.dumps({"InstanceId": "test-instance", "SecretKey": EDGE_SECRET}), encoding="utf-8",
    )
    client = edge_client(config)
    authorization = client.create_authorization_header()
    token = json.loads(authorization.removeprefix("BlueBird "))
    assert token["scopes"] == ["read"]
    assert token["version"] == 2
    assert EDGE_SECRET not in authorization
    assert NODE_TOKEN not in authorization


def test_business_failure_never_reaches_cloud(config):
    source = EdgeStub({1001: {"success": False, "code": 200, "message": EDGE_SECRET}})

    def should_not_send(*args, **kwargs):
        pytest.fail("A failed BlueBird response must not be uploaded.")

    result = poll_once(config, source, send=should_not_send)
    assert result.uploaded == 0 and len(result.errors) == 1
    assert EDGE_SECRET not in result.errors[0]


def test_one_failed_tag_does_not_hide_successful_tags_or_expose_raw_error(config):
    config.targets.append(TagTarget(collector_id=MAX_ID, tag_id="1002"))
    source = EdgeStub({1001: BlueBirdError(EDGE_SECRET, status=503), 1002: envelope(tagId=1002)})
    captured = []

    def send(url, token, path, body, **kwargs):
        captured.append((token, path, body))
        return acknowledgement(config, body)

    result = poll_once(config, source, send=send)
    assert result.uploaded == 1 and len(result.errors) == 1
    assert EDGE_SECRET not in result.errors[0]
    assert captured[0][0] == NODE_TOKEN
    assert captured[0][1] == f"/api/v1/nodes/{config.cloud_node_id}/telemetry"
    assert captured[0][2]["point_id"] == "1002"
    assert "node_id" not in captured[0][2]
    assert EDGE_SECRET not in json.dumps(captured)


@pytest.mark.parametrize("changes", [{"node_id": str(uuid4())}, {"value": 999}, {"observed_at": "2026-11-12T04:00:00Z"}])
def test_wrong_cloud_acknowledgement_is_not_counted_as_success(config, changes):
    def send(url, token, path, body, **kwargs):
        return acknowledgement(config, body, **changes)

    result = poll_once(config, EdgeStub({1001: envelope()}), send=send)
    assert result.uploaded == 0 and len(result.errors) == 1


def test_cloud_http_failure_does_not_expose_response_body_or_token():
    def fail(request, timeout):
        raise HTTPError(request.full_url, 401, "denied", {}, io.BytesIO(EDGE_SECRET.encode()))

    with pytest.raises(BridgeError, match="401") as raised:
        cloud_request("http://cloud.test", NODE_TOKEN, "/api/nodes", {}, opener=fail)
    assert EDGE_SECRET not in str(raised.value)
    assert NODE_TOKEN not in str(raised.value)


def test_bridge_resumes_saved_snapshot_when_source_is_unavailable(config):
    attempted = []

    def lose_response(url, token, route, body, **kwargs):
        attempted.append(body)
        raise BridgeError("Upload interrupted")

    first = poll_once(config, EdgeStub({1001: envelope()}), send=lose_response)
    assert first.uploaded == 0 and first.pending == 1 and first.errors
    assert NODE_TOKEN.encode() not in config.outbox_path.read_bytes()

    def recover(url, token, route, body, **kwargs):
        assert body == attempted[0]
        return acknowledgement(config, body)

    result = poll_once(config, EdgeStub({1001: OSError("no source")}), send=recover)
    assert result.uploaded == 1 and result.pending == 0 and len(result.errors) == 1
    assert "BlueBird" in result.errors[0]


def test_network_failure_uses_sanitized_diagnostic():
    def fail(request, timeout):
        raise URLError(EDGE_SECRET)

    with pytest.raises(BridgeError) as raised:
        cloud_request("http://cloud.test", NODE_TOKEN, "/api/nodes", {}, opener=fail)
    assert EDGE_SECRET not in str(raised.value)


def test_adapter_and_cloud_store_real_contract_with_node_scoped_credentials(tmp_path):
    settings = Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "cloud.sqlite3")
    admin = {"Authorization": "Bearer " + ADMIN_TOKEN}
    with TestClient(create_app(settings)) as api:
        registered = api.post("/api/nodes", headers=admin, json={"name": "bridge-integration"})
        assert registered.status_code == 201
        node = registered.json()
        config = BridgeConfig.model_validate(config_values(
            tmp_path, cloud_node_id=node["node_id"], cloud_node_token=node["node_token"],
        ))

        def send(url, token, path, body, **kwargs):
            assert token == node["node_token"] and token != ADMIN_TOKEN
            assert EDGE_SECRET not in json.dumps(body)
            response = api.post(path, headers={"Authorization": "Bearer " + token}, json=body)
            assert response.status_code == 201, response.text
            return response.json()

        # Separate polls have distinct IDs even if the source snapshot hasn't changed.
        for _ in range(2):
            result = poll_once(config, EdgeStub({1001: envelope()}), send=send)
            assert result.uploaded == 1 and result.errors == []
        route = f"/api/nodes/{node['node_id']}/telemetry"
        records = api.get(route, headers=admin).json()
        assert len(records) == 2
        assert all(record["collector_id"] == MAX_ID and record["value"] == 26.5 for record in records)
        assert records[0]["record_id"] != records[1]["record_id"]
        assert api.get("/api/nodes", headers=admin).json()[0]["is_online"] is True
        assert api.get(route, headers={"Authorization": "Bearer " + node["node_token"]}).status_code == 401


def test_provision_never_registers_or_overwrites_when_local_config_exists(config, tmp_path):
    output = tmp_path / "bridge.json"
    original = '{"preserve":"existing configuration"}'
    output.write_text(original, encoding="utf-8")

    def should_not_send(*args, **kwargs):
        pytest.fail("An existing bridge config must prevent registration.")

    with pytest.raises(BridgeError, match="already exists"):
        provision(config, "my-edge", ADMIN_TOKEN, output, send=should_not_send)
    assert output.read_text(encoding="utf-8") == original


def test_provision_saves_only_node_credentials_and_uses_private_permissions(config, tmp_path):
    output = tmp_path / "bridge.json"
    new_id = uuid4()
    new_token = "new-test-node-token-" + "z" * 32

    def register(url, token, path, body, **kwargs):
        assert token == ADMIN_TOKEN and path == "/api/nodes"
        assert body == {"name": "my-edge"}
        return {
            "node_id": str(new_id), "node_token": new_token, "name": "my-edge",
            "created_at": "2026-11-11T04:00:00Z", "last_seen_at": None, "is_online": False,
        }

    provision(config, "my-edge", ADMIN_TOKEN, output, send=register)
    stored_text = output.read_text(encoding="utf-8")
    assert ADMIN_TOKEN not in stored_text and EDGE_SECRET not in stored_text
    loaded = BridgeConfig.load(output)
    assert loaded.cloud_node_id == new_id
    assert loaded.cloud_node_token.get_secret_value() == new_token
    if os.name == "posix":
        assert output.stat().st_mode & 0o777 == 0o600


def test_failed_provision_removes_only_new_file_so_retry_is_possible(config, tmp_path):
    output = tmp_path / "bridge.json"
    neighboring = tmp_path / "unrelated.json"
    neighboring.write_text("preserve", encoding="utf-8")
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise BridgeError("Cloud unavailable")

    for _ in range(2):
        with pytest.raises(BridgeError, match="unavailable"):
            provision(config, "my-edge", ADMIN_TOKEN, output, send=fail)
        assert not output.exists()
    assert len(calls) == 2
    assert neighboring.read_text(encoding="utf-8") == "preserve"
