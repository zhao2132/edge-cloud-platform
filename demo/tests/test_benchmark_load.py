from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Barrier, Lock, Thread
from uuid import uuid4

import pytest

from demo.benchmark_load import latency_summary, run_load, sample_body, validate_workload


@contextmanager
def _listener(nodes, outcomes=None, synchronize=False):
    """A small protocol-v1 stand-in: check auth, identity, payload and connections."""
    calls = []
    guard = Lock()
    targets = dict(nodes)
    rendezvous = Barrier(len(nodes)) if synchronize else None

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            node_id = self.path.split("/")[-2]
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == f"/api/v1/nodes/{node_id}/telemetry"
            assert self.headers["Authorization"] == "Bearer " + targets[node_id]
            assert body == sample_body(body["value"])
            sequence = body["value"]
            with guard:
                calls.append((node_id, sequence, self.client_address))
                event_id = str(len(calls))
            if rendezvous is not None and sequence == 0:
                rendezvous.wait(timeout=3)
            status = 201
            result = dict(body, type="telemetry", node_id=node_id, event_id=event_id)
            if outcomes is not None:
                status, result = outcomes(sequence, status, result)
            raw = json.dumps(result).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Type", "application/json")
            if status != 201 or len(raw) > 65_536:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_two_concurrent_nodes_send_distinct_sequential_samples():
    nodes = [(str(uuid4()), "test-token-a"), (str(uuid4()), "test-token-b")]
    with _listener(nodes, synchronize=True) as (port, calls):
        result = run_load(port, nodes, 3)
    assert result["attempted"] == result["acknowledged"] == 6
    assert result["errors"] == {}
    assert result["elapsed_seconds"] > 0
    assert result["latency_ms"] == result["success_latency_ms"]
    assert 0 < result["latency_ms"]["p50"] <= result["latency_ms"]["p99"] <= result["latency_ms"]["max"]
    for node_id, _ in nodes:
        observed = [(seq, peer) for node, seq, peer in calls if node == node_id]
        assert [seq for seq, _ in observed] == [0, 1, 2]
        assert len({peer for _, peer in observed}) == 1  # persistent connections
    assert [(node, seq) for node, seq, _ in result["acknowledgements"]] == [
        (node_id, seq) for node_id, _ in nodes for seq in range(3)]
    assert len({event_id for _, _, event_id in result["acknowledgements"]}) == 6


def test_failed_acknowledgements_are_counted_without_replaying_samples():
    nodes = [(str(uuid4()), "private-test-credential")]

    def outcomes(sequence, status, result):
        if sequence == 0:
            return 503, {"detail": "private-test-credential"}
        if sequence == 1:
            return status, dict(result, value=True)
        if sequence == 2:
            return status, dict(result, event_id="007")
        if sequence == 3:
            return status, dict(result, name="x" * 70_000)
        return status, dict(result, event_id="20")

    with _listener(nodes, outcomes) as (port, calls):
        result = run_load(port, nodes, 6)
    assert [seq for _, seq, _ in calls] == list(range(6))
    assert result["attempted"] == 6
    assert result["acknowledged"] == 1
    assert result["errors"] == {"HTTP_503": 1, "INVALID_RESPONSE": 2,
                                "RESPONSE_TOO_LARGE": 1, "DUPLICATE_EVENT_ID": 1}
    assert result["acknowledgements"] == [(nodes[0][0], 4, "20")]
    assert "private-test-credential" not in repr(result)


def test_latency_nearest_rank_and_empty_subset():
    assert latency_summary([]) == dict.fromkeys(("p50", "p95", "p99", "max", "mean"))
    assert latency_summary([.001, .004, .002, .003]) == {
        "p50": 2, "p95": 4, "p99": 4, "max": 4, "mean": 2.5}


@pytest.mark.parametrize("nodes,samples,timeout", [
    (0, 1, 10), (129, 1, 10), (True, 1, 10), (1, 0, 10), (1, 10001, 10),
    (21, 10000, 10), (1, 1, 0), (1, 1, 61), (1, 1, float("nan")), (1, 1, True),
])
def test_workload_limits(nodes, samples, timeout):
    with pytest.raises(ValueError):
        validate_workload(nodes, samples, timeout)


def test_duplicate_node_and_invalid_credential_rejected():
    node = str(uuid4())
    with pytest.raises(ValueError, match="distinct"):
        run_load(12345, [(node, "a"), (node, "b")], 1)
    with pytest.raises(ValueError, match="credential") as error:
        run_load(12345, [(node, "hidden token")], 1)
    assert "hidden token" not in str(error.value)
