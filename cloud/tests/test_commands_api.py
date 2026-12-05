"""Command behavior / 验证指令权限、领取竞态、超时及人工解除暂停。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ADMIN_TOKEN = "test-command-admin-" + "a" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
START = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    state = {"now": START}
    monkeypatch.setattr("app.commands_api.utc_now", lambda: state["now"])
    return state


@pytest.fixture
def settings(tmp_path):
    return Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "commands.sqlite3")


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as api:
        yield api


def register(client, name="command-edge"):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": name})
    assert response.status_code == 201, response.text
    node = response.json()
    return node["node_id"], {"Authorization": "Bearer " + node["node_token"]}


@pytest.fixture
def node(client):
    return register(client)


def route(node_id, command_id=None):
    base = f"/api/nodes/{node_id}/commands"
    return base if command_id is None else base + f"/{command_id}"


def payload(**changes):
    body = {
        "command_id": str(uuid4()), "kind": "write_tag", "collector_id": "101",
        "tag_id": "1001", "value": 30.0, "ttl_seconds": 300,
    }
    body.update(changes)
    return body


def create(client, node_id, **changes):
    body = payload(**changes)
    response = client.post(route(node_id), headers=ADMIN, json=body)
    assert response.status_code == 201, response.text
    return body, response.json()


def claim(client, node):
    node_id, auth = node
    response = client.post(route(node_id) + "/claim", headers=auth, json={})
    assert response.status_code == 200, response.text
    return response.json()["command"]


def read(client, node_id, command_id):
    response = client.get(route(node_id, command_id), headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def result_body(**changes):
    body = {
        "status": "SUCCEEDED", "code": "READBACK_MATCHED", "observed_value": 30.0,
        "finished_at": START.isoformat(),
    }
    body.update(changes)
    return body


def report(client, node, command_id, **changes):
    node_id, auth = node
    return client.post(route(node_id, command_id) + "/result", headers=auth, json=result_body(**changes))


def make_unknown(client, node):
    body, _ = create(client, node[0])
    assert claim(client, node)["command_id"] == body["command_id"]
    response = report(client, node, body["command_id"], status="UNKNOWN",
                      code="WRITE_OUTCOME_UNKNOWN", observed_value=None)
    assert response.status_code == 200, response.text
    return body["command_id"]


def test_create_claim_confirm_and_query_command(client, node, clock):
    node_id, _ = node
    body, created = create(client, node_id)
    assert created["status"] == "PENDING"
    assert created["node_id"] == node_id
    assert created["claimed_at"] is None and created["result"] is None
    assert datetime.fromisoformat(created["expires_at"]) == START + timedelta(seconds=300)
    claimed = claim(client, node)
    assert claimed["command_id"] == body["command_id"]
    assert claimed["status"] == "CLAIMED"
    assert datetime.fromisoformat(claimed["result_due_at"]) == START + timedelta(seconds=60)
    assert claim(client, node) is None
    clock["now"] += timedelta(seconds=2)
    response = report(client, node, body["command_id"])
    assert response.status_code == 200, response.text
    finished = response.json()
    assert finished["status"] == "SUCCEEDED"
    assert finished["result"]["code"] == "READBACK_MATCHED"
    assert datetime.fromisoformat(finished["result_received_at"]) == clock["now"]
    assert read(client, node_id, body["command_id"]) == finished
    listed = client.get(route(node_id), headers=ADMIN)
    assert listed.status_code == 200
    assert listed.json() == [finished]
    assert claim(client, node) is None


@pytest.mark.parametrize("auth", [{}, {"Authorization": "Bearer incorrect"}, {"Authorization": "Basic abc"}])
def test_command_admin_operations_reject_missing_or_wrong_credentials(client, node, auth):
    body, _ = create(client, node[0])
    assert client.post(route(node[0]), headers=auth, json=payload()).status_code == 401
    assert client.get(route(node[0]), headers=auth).status_code == 401
    assert client.get(route(node[0], body["command_id"]), headers=auth).status_code == 401
    assert read(client, node[0], body["command_id"])["status"] == "PENDING"
    assert len(client.get(route(node[0]), headers=ADMIN).json()) == 1


def test_nodes_cannot_create_read_admin_views_release_or_impersonate_other_nodes(client, node):
    other = register(client, "other-edge")
    body, _ = create(client, other[0])
    assert client.post(route(node[0]), headers=node[1], json=payload()).status_code == 401
    assert client.get(route(node[0]), headers=node[1]).status_code == 401
    assert client.get(route(other[0], body["command_id"]), headers=node[1]).status_code == 401
    assert client.post(route(other[0]) + "/claim", headers=node[1], json={}).status_code == 401
    assert client.post(route(other[0], body["command_id"]) + "/result",
                       headers=node[1], json=result_body()).status_code == 401
    assert client.post(route(other[0], body["command_id"]) + "/release", headers=node[1], json={
        "confirmed_no_execution_in_progress": True, "note": "not an administrator",
    }).status_code == 401
    assert claim(client, node) is None
    assert read(client, other[0], body["command_id"])["status"] == "PENDING"


def test_admin_credential_cannot_be_used_as_a_node_or_bypass_claim(client, node):
    body, _ = create(client, node[0])
    assert client.post(route(node[0]) + "/claim", headers=ADMIN, json={}).status_code == 401
    assert client.post(route(node[0], body["command_id"]) + "/result",
                       headers=ADMIN, json=result_body()).status_code == 401
    response = report(client, node, body["command_id"])
    assert response.status_code == 409
    assert read(client, node[0], body["command_id"])["result"] is None


def test_command_result_is_scoped_to_the_authenticated_node(client, node):
    other = register(client, "other-edge")
    body, _ = create(client, other[0])
    assert claim(client, other)["command_id"] == body["command_id"]
    assert report(client, node, body["command_id"]).status_code == 404
    assert read(client, other[0], body["command_id"])["status"] == "CLAIMED"


def test_create_is_idempotent_without_extending_original_deadline(client, node, clock):
    body, original = create(client, node[0])
    clock["now"] += timedelta(seconds=10)
    response = client.post(route(node[0]), headers=ADMIN, json=body)
    assert response.status_code == 200, response.text
    assert response.json() == original
    assert len(client.get(route(node[0]), headers=ADMIN).json()) == 1


@pytest.mark.parametrize("first,replay,status", [
    (30, 30.0, 200), (30.0, 30, 200), (True, 1, 409), (0, False, 409),
    ("30", 30, 409), (9007199254740993, 9007199254740992.0, 409),
])
def test_command_replay_compares_typed_values(client, node, first, replay, status):
    body, original = create(client, node[0], value=first)
    response = client.post(route(node[0]), headers=ADMIN, json={**body, "value": replay})
    assert response.status_code == status
    assert client.get(route(node[0]), headers=ADMIN).json() == [original]


@pytest.mark.parametrize("changes", [
    {"value": 31.0}, {"tag_id": "1002"}, {"collector_id": "102"}, {"ttl_seconds": 600},
])
def test_reusing_command_id_with_different_content_is_rejected(client, node, changes):
    body, original = create(client, node[0])
    response = client.post(route(node[0]), headers=ADMIN, json={**body, **changes})
    assert response.status_code == 409
    assert read(client, node[0], body["command_id"]) == original


def test_same_command_id_cannot_be_reassigned_to_another_node(client, node):
    body, _ = create(client, node[0])
    other = register(client, "other-edge")
    response = client.post(route(other[0]), headers=ADMIN, json=body)
    assert response.status_code == 409
    assert client.get(route(other[0]), headers=ADMIN).json() == []


@pytest.mark.parametrize("changes", [
    {"kind": "shell"}, {"command_id": "not-a-uuid"}, {"collector_id": 101},
    {"tag_id": "18446744073709551616"}, {"tag_id": "-1"}, {"value": None},
    {"value": []}, {"value": {}}, {"value": "x" * 1025},
    {"ttl_seconds": True}, {"ttl_seconds": 4}, {"ttl_seconds": 3601},
    {"node_id": str(uuid4())}, {"status": "SUCCEEDED"},
])
def test_invalid_command_does_not_create_queue_entries(client, node, changes):
    response = client.post(route(node[0]), headers=ADMIN, json=payload(**changes))
    assert response.status_code == 422, response.text
    assert client.get(route(node[0]), headers=ADMIN).json() == []
    assert claim(client, node) is None


@pytest.mark.parametrize("command_count", [1, 2])
def test_concurrent_claims_never_deliver_the_same_command_twice(client, node, command_count):
    ids = {create(client, node[0], tag_id=str(1001 + i))[0]["command_id"] for i in range(command_count)}
    ready = Barrier(2)

    def request_claim():
        ready.wait(timeout=10)
        return claim(client, node)

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(request_claim) for _ in range(2)]
        delivered = [future.result(timeout=15) for future in futures]
    received_ids = [item["command_id"] for item in delivered if item is not None]
    assert len(received_ids) == len(set(received_ids)) == command_count
    assert set(received_ids) == ids
    assert claim(client, node) is None


def test_restart_preserves_claim_and_does_not_redispatch(settings):
    with TestClient(create_app(settings)) as first:
        node = register(first)
        body, _ = create(first, node[0])
        assert claim(first, node)["command_id"] == body["command_id"]
    with TestClient(create_app(settings)) as second:
        assert claim(second, node) is None
        assert read(second, node[0], body["command_id"])["status"] == "CLAIMED"
        assert report(second, node, body["command_id"]).status_code == 200


def test_unclaimed_deadline_expires_without_dispatch_or_result_acceptance(client, node, clock):
    body, _ = create(client, node[0], ttl_seconds=5)
    clock["now"] += timedelta(seconds=6)
    assert read(client, node[0], body["command_id"])["status"] == "EXPIRED"
    assert claim(client, node) is None
    assert report(client, node, body["command_id"]).status_code == 409
    assert read(client, node[0], body["command_id"])["result"] is None


def test_claimed_timeout_is_unknown_and_late_reliable_result_unblocks_target(client, node, clock):
    first, _ = create(client, node[0])
    assert claim(client, node)["command_id"] == first["command_id"]
    second, _ = create(client, node[0])
    clock["now"] += timedelta(seconds=61)
    unknown = read(client, node[0], first["command_id"])
    assert unknown["status"] == "UNKNOWN" and unknown["result"] is None
    assert claim(client, node) is None
    response = report(client, node, first["command_id"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "SUCCEEDED"
    assert claim(client, node)["command_id"] == second["command_id"]


def test_claimed_command_blocks_only_its_target_and_known_failure_unblocks_it(client, node):
    first, _ = create(client, node[0])
    assert claim(client, node)["command_id"] == first["command_id"]
    same, _ = create(client, node[0])
    other, _ = create(client, node[0], collector_id="102")
    assert claim(client, node)["command_id"] == other["command_id"]
    assert claim(client, node) is None
    response = report(client, node, first["command_id"], status="FAILED",
                      code="TARGET_NOT_ALLOWED", observed_value=None)
    assert response.status_code == 200
    assert claim(client, node)["command_id"] == same["command_id"]


def test_reported_unknown_is_not_overwritten_and_other_targets_can_continue(client, node):
    unknown_id = make_unknown(client, node)
    blocked, _ = create(client, node[0])
    unrelated, _ = create(client, node[0], tag_id="1002")
    assert claim(client, node)["command_id"] == unrelated["command_id"]
    assert claim(client, node) is None
    assert report(client, node, unknown_id).status_code == 409
    assert read(client, node[0], unknown_id)["status"] == "UNKNOWN"
    assert read(client, node[0], blocked["command_id"])["status"] == "PENDING"


def test_result_retries_are_idempotent_and_conflicting_results_are_rejected(client, node, clock):
    body, _ = create(client, node[0])
    claim(client, node)
    first = report(client, node, body["command_id"])
    assert first.status_code == 200
    clock["now"] += timedelta(seconds=10)
    repeated = report(client, node, body["command_id"])
    assert repeated.status_code == 200 and repeated.json() == first.json()
    conflict = report(client, node, body["command_id"], status="UNKNOWN",
                      code="READBACK_UNCONFIRMED", observed_value=None)
    assert conflict.status_code == 409
    assert read(client, node[0], body["command_id"]) == first.json()


@pytest.mark.parametrize("sent,observed,expected", [
    (30.0, 30, 200), (30, 30.0, 200), (True, 1, 409), (1, True, 409),
    ("30", 30, 409), (30, "30", 409), (30.0, 31.0, 409),
])
def test_success_requires_matching_readback_without_boolean_or_string_coercion(client, node, sent, observed, expected):
    body, _ = create(client, node[0], value=sent)
    claim(client, node)
    response = report(client, node, body["command_id"], observed_value=observed)
    assert response.status_code == expected, response.text
    current = read(client, node[0], body["command_id"])
    assert current["status"] == ("SUCCEEDED" if expected == 200 else "CLAIMED")


@pytest.mark.parametrize("changes", [
    {"status": "SUCCEEDED", "code": "WRITE_REJECTED"},
    {"status": "FAILED", "code": "READBACK_MATCHED"},
    {"status": "UNKNOWN", "code": "TARGET_NOT_ALLOWED"},
    {"observed_value": None}, {"observed_value": []},
    {"finished_at": "2026-11-12T12:00:01"}, {"node_id": str(uuid4())},
])
def test_invalid_result_does_not_mutate_claimed_command(client, node, changes):
    body, _ = create(client, node[0])
    claimed = claim(client, node)
    response = report(client, node, body["command_id"], **changes)
    assert response.status_code == 422, response.text
    assert read(client, node[0], body["command_id"]) == claimed


@pytest.mark.parametrize("confirmation,note", [
    (False, "not confirmed"), ("true", "not a boolean"), (1, "not a boolean"),
    (True, "   "), (True, "x" * 101),
])
def test_manual_release_requires_explicit_confirmation_and_explanation(client, node, confirmation, note):
    command_id = make_unknown(client, node)
    create(client, node[0])
    response = client.post(route(node[0], command_id) + "/release", headers=ADMIN, json={
        "confirmed_no_execution_in_progress": confirmation, "note": note,
    })
    assert response.status_code == 422, response.text
    current = read(client, node[0], command_id)
    assert current["released_at"] is None
    assert claim(client, node) is None


def test_manual_release_preserves_unknown_fact_and_audit_note_and_is_idempotent(client, node, clock):
    command_id = make_unknown(client, node)
    original = read(client, node[0], command_id)
    next_body, _ = create(client, node[0])
    body = {"confirmed_no_execution_in_progress": True, "note": "Operator confirmed the old worker is stopped."}
    endpoint = route(node[0], command_id) + "/release"
    response = client.post(endpoint, headers=ADMIN, json=body)
    assert response.status_code == 200, response.text
    released = response.json()
    assert released["status"] == "UNKNOWN"
    assert released["result"] == original["result"]
    assert released["release_note"] == body["note"] and released["released_at"] is not None
    clock["now"] += timedelta(seconds=1)
    repeat = client.post(endpoint, headers=ADMIN, json=body)
    assert repeat.status_code == 200 and repeat.json() == released
    changed = client.post(endpoint, headers=ADMIN, json={**body, "note": "different explanation"})
    assert changed.status_code == 409
    assert read(client, node[0], command_id) == released
    assert claim(client, node)["command_id"] == next_body["command_id"]


@pytest.mark.parametrize("status", ["PENDING", "CLAIMED", "SUCCEEDED", "FAILED", "EXPIRED"])
def test_manual_release_rejects_every_non_unknown_status(client, node, clock, status):
    body, _ = create(client, node[0], ttl_seconds=5 if status == "EXPIRED" else 300)
    if status in {"CLAIMED", "SUCCEEDED", "FAILED"}:
        claim(client, node)
    if status == "SUCCEEDED":
        assert report(client, node, body["command_id"]).status_code == 200
    elif status == "FAILED":
        assert report(client, node, body["command_id"], status="FAILED", code="WRITE_REJECTED",
                      observed_value=None).status_code == 200
    elif status == "EXPIRED":
        clock["now"] += timedelta(seconds=6)
    response = client.post(route(node[0], body["command_id"]) + "/release", headers=ADMIN, json={
        "confirmed_no_execution_in_progress": True, "note": "This command is not unknown.",
    })
    assert response.status_code == 409
    current = read(client, node[0], body["command_id"])
    assert current["status"] == status and current["released_at"] is None


def test_command_queries_have_bounded_limits_and_unknown_ids_return_not_found(client, node):
    for index in range(3):
        create(client, node[0], tag_id=str(1001 + index))
    limited = client.get(route(node[0]) + "?limit=2", headers=ADMIN)
    assert limited.status_code == 200 and len(limited.json()) == 2
    for value in (0, 101, "invalid"):
        assert client.get(route(node[0]) + f"?limit={value}", headers=ADMIN).status_code == 422
    missing = str(uuid4())
    assert client.get(route(node[0], missing), headers=ADMIN).status_code == 404
    assert report(client, node, missing).status_code == 404


def point_state_url(node_id, device_id="101", point_id="1001"):
    return f"/api/v1/nodes/{node_id}/devices/{device_id}/points/{point_id}/command-state"


@pytest.mark.parametrize(("role", "can_write"), [("viewer", False), ("operator", False), ("operator", True)])
def test_point_command_state_matches_point_grants_and_readback(client, node, role, can_write):
    node_id, node_headers = node
    key = client.post("/api/api-keys", headers=ADMIN, json={
        "name": "consumer", "role": role,
        "grants": [{"node_id": node_id, "collector_id": "101", "tag_id": "1001", "can_write": can_write}],
    }).raise_for_status().json()
    consumer = {"Authorization": "Bearer " + key["api_key"]}
    body, _ = create(client, node_id)
    claim(client, node)
    finished = report(client, node, body["command_id"]).raise_for_status().json()
    create(client, node_id, tag_id="1002")
    url = point_state_url(node_id, "0101", "001001")
    result = client.get(url, headers=consumer)
    assert result.json() == {"can_write": can_write, "blocked_by": None, "commands": [finished]}
    assert result.headers["cache-control"] == "no-store"
    assert client.get(url, headers=node_headers).status_code == 401
    assert client.get(point_state_url(node_id, point_id="1002"), headers=consumer).status_code == 403
    assert client.get(point_state_url(uuid4()), headers=consumer).status_code == 403
    assert client.get(point_state_url(node_id, point_id=str(2**64)), headers=ADMIN).status_code == 422


def test_point_state_refreshes_timeout_and_finds_unknown_outside_recent_history(client, node, clock):
    node_id, _ = node
    original, _ = create(client, node_id)
    assert claim(client, node)["command_id"] == original["command_id"]
    recent = [create(client, node_id)[0]["command_id"] for _ in range(11)]
    clock["now"] += timedelta(seconds=61)
    url = point_state_url(node_id)
    state = client.get(url, headers=ADMIN).raise_for_status().json()
    assert state["can_write"] is True
    assert state["blocked_by"] == original["command_id"]
    assert [cmd["command_id"] for cmd in state["commands"]] == recent[::-1][:10]
    response = client.post(route(node_id, original["command_id"]) + "/release", headers=ADMIN, json={
        "confirmed_no_execution_in_progress": True, "note": "Test simulator stopped.",
    })
    assert response.status_code == 200
    assert client.get(url, headers=ADMIN).json()["blocked_by"] is None
