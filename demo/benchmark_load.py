"""Concurrent, authenticated protocol-v1 telemetry load against a local cloud."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import http.client
import json
import math
from threading import Barrier
from time import perf_counter
from uuid import UUID


MAX_NODES = 128
MAX_SAMPLES_PER_NODE = 10_000
MAX_TOTAL_SAMPLES = 200_000
MAX_RESPONSE_BYTES = 65_536
DEVICE_ID = "101"
POINT_ID = "1001"
NAME = "Benchmark"
UNIT = "count"
BASE_OBSERVATION = datetime(2026, 1, 1, tzinfo=timezone.utc)


def validate_workload(node_count, samples_per_node, timeout):
    """Bound the workload before creating nodes or allocating worker threads."""
    if type(node_count) is not int or not 1 <= node_count <= MAX_NODES:
        raise ValueError(f"Node count must be in [1, {MAX_NODES}].")
    if type(samples_per_node) is not int or not 1 <= samples_per_node <= MAX_SAMPLES_PER_NODE:
        raise ValueError(f"Samples per node must be in [1, {MAX_SAMPLES_PER_NODE}].")
    if node_count * samples_per_node > MAX_TOTAL_SAMPLES:
        raise ValueError(f"Total samples must not exceed {MAX_TOTAL_SAMPLES}.")
    if (type(timeout) not in (float, int) or not 0 < timeout <= 60
            or not math.isfinite(timeout)):
        raise ValueError("Request timeout must be finite, positive and at most 60 seconds.")


def latency_summary(seconds):
    """Milliseconds, nearest-rank quantiles; all fields null for an empty sample."""
    values = sorted(value * 1000 for value in seconds)
    if not values:
        return dict.fromkeys(("p50", "p95", "p99", "max", "mean"))
    return {
        **{name: values[math.ceil(len(values) * quantile) - 1]
           for name, quantile in (("p50", .5), ("p95", .95), ("p99", .99))},
        "max": values[-1], "mean": math.fsum(values) / len(values),
    }


def sample_body(sequence):
    """Each simulated node's sequence number doubles as its measurement value."""
    return {
        "spec_version": "1.0", "device_id": DEVICE_ID, "point_id": POINT_ID,
        "name": NAME, "unit": UNIT, "quality": "NORMAL", "value": sequence,
        "observed_at": (BASE_OBSERVATION + timedelta(seconds=sequence)).isoformat(),
    }


def _valid_ack(event, node_id, sequence):
    if not isinstance(event, dict):
        return False
    event_id = event.get("event_id")
    return (event.get("node_id") == node_id and event.get("type") == "telemetry"
            and event.get("spec_version") == "1.0" and event.get("device_id") == DEVICE_ID
            and event.get("point_id") == POINT_ID and event.get("quality") == "NORMAL"
            and event.get("name") == NAME and event.get("unit") == UNIT
            and type(event.get("value")) is int and event["value"] == sequence
            and isinstance(event_id, str) and 1 <= len(event_id) <= 19
            and event_id.isascii() and event_id.isdecimal()
            and str(int(event_id)) == event_id and 0 < int(event_id) <= 2**63 - 1)


def _upload(connection, route, headers, node_id, sequence):
    """Attempt one sample once, irrespective of transport or acknowledgement failures."""
    try:
        payload = json.dumps(sample_body(sequence), allow_nan=False).encode("utf-8")
        connection.request("POST", route, payload, headers)
        with connection.getresponse() as response:
            if response.status != 201:
                return None, f"HTTP_{response.status}"
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return None, "RESPONSE_TOO_LARGE"
            if response.length not in (None, 0):
                return None, "TRANSPORT_ERROR"
        event = json.loads(raw)
        if not _valid_ack(event, node_id, sequence):
            return None, "INVALID_RESPONSE"
        return event["event_id"], None
    except TimeoutError:
        return None, "TRANSPORT_TIMEOUT"
    except (OSError, http.client.HTTPException):
        return None, "TRANSPORT_ERROR"
    except (ValueError, RecursionError):
        return None, "INVALID_RESPONSE"


def _worker(port, node_id, token, samples_per_node, timeout, start):
    latencies, success_latencies, acknowledgements = [], [], []
    errors = Counter()
    seen = set()
    route = f"/api/v1/nodes/{node_id}/telemetry"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        start.wait(timeout=30)
        for sequence in range(samples_per_node):
            before = perf_counter()
            event_id, error = _upload(connection, route, headers, node_id, sequence)
            duration = perf_counter() - before
            latencies.append(duration)
            if event_id in seen:
                error = "DUPLICATE_EVENT_ID"
            if error is not None:
                errors[error] += 1
                # A later distinct sample can reconnect; do not resend this sample.
                connection.close()
                continue
            seen.add(event_id)
            success_latencies.append(duration)
            acknowledgements.append((node_id, sequence, event_id))
    finally:
        connection.close()
    return latencies, success_latencies, acknowledgements, errors


def run_load(port, nodes, samples_per_node, *, timeout=10.0):
    """Send one request at a time per node while all nodes run concurrently.

    Timing begins as workers are released together and excludes registration.
    Request latencies cover serialization, network, response and ack validation.
    All attempts contribute to latency_ms; success_latency_ms covers only valid
    acknowledgements. Callers should not include the internal acknowledgements
    list in the public benchmark report.
    """
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Port must be in [1, 65535].")
    if not isinstance(nodes, (list, tuple)):
        raise ValueError("Supply a sequence of node identities and credentials.")
    validate_workload(len(nodes), samples_per_node, timeout)
    validated = []
    seen_nodes = set()
    for node in nodes:
        if not isinstance(node, (list, tuple)) or len(node) != 2:
            raise ValueError("Each virtual node requires an ID and credential.")
        node_id, token = node
        try:
            node_id = str(UUID(str(node_id)))
        except (ValueError, AttributeError, TypeError):
            raise ValueError("Invalid virtual node identifier.") from None
        if node_id in seen_nodes:
            raise ValueError("Virtual node IDs must be distinct.")
        if not isinstance(token, str) or not token or not all(33 <= ord(c) <= 126 for c in token):
            raise ValueError("Invalid virtual node credential.")
        validated.append((node_id, token))
        seen_nodes.add(node_id)

    started = []
    barrier = Barrier(len(validated) + 1, action=lambda: started.append(perf_counter()))
    with ThreadPoolExecutor(max_workers=len(validated)) as pool:
        try:
            workers = [pool.submit(_worker, port, node_id, token, samples_per_node, timeout, barrier)
                       for node_id, token in validated]
            barrier.wait(timeout=30)
            results = [worker.result() for worker in workers]
            elapsed = perf_counter() - started[0]
        finally:
            barrier.abort()
    latencies, success_latencies, acknowledgements = [], [], []
    errors = Counter()
    for durations, successes, accepted, worker_errors in results:
        latencies.extend(durations)
        success_latencies.extend(successes)
        acknowledgements.extend(accepted)
        errors.update(worker_errors)

    return {
        "attempted": len(latencies), "acknowledged": len(acknowledgements),
        "errors": dict(sorted(errors.items())), "elapsed_seconds": elapsed,
        "latency_ms": latency_summary(latencies), "success_latency_ms": latency_summary(success_latencies),
        "acknowledgements": acknowledgements,
    }
