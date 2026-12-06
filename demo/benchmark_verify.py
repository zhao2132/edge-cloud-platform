"""Verify what a concurrent upload run committed and what a consumer can read."""

from collections import Counter
from contextlib import closing
from datetime import datetime
import http.client
import json
from pathlib import Path
import sqlite3
import time

from edge_node_cloud import CloudClient, CloudError

from demo.benchmark_load import DEVICE_ID, NAME, POINT_ID, UNIT, latency_summary, sample_body, validate_workload
from demo.run import request


def _expected_nodes(nodes, samples_per_node):
    validate_workload(len(nodes), samples_per_node, 10)
    node_ids = {node_id for node_id, _ in nodes}
    if len(node_ids) != len(nodes):
        raise ValueError("Duplicate benchmark node identities.")
    return node_ids


def _sequence_valid(value, count):
    return type(value) is int and 0 <= value < count


def _metadata_matches(sequence, name, unit, quality, observed_at):
    if (name, unit, quality) != (NAME, UNIT, "NORMAL") or not isinstance(observed_at, str):
        return False
    expected = datetime.fromisoformat(sample_body(sequence)["observed_at"])
    try:
        actual = datetime.fromisoformat(observed_at)
    except (ValueError, OverflowError):
        return False
    return actual.utcoffset() is not None and actual == expected


def _event_id_valid(event_id):
    return (isinstance(event_id, str) and 0 < len(event_id) <= 19
            and event_id.isascii() and event_id.isdecimal() and not event_id.startswith("0")
            and int(event_id) < 2**63)


def _file_bytes(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def verify_storage(database, nodes, samples_per_node, acks):
    """Inspect the isolated database read-only after all measurement requests.

    Missing samples, duplicate sequences and response/commit mismatches are
    different failure modes. An HTTP timeout may leave a committed row.
    """
    node_ids = _expected_nodes(nodes, samples_per_node)
    attempted = len(node_ids) * samples_per_node
    path = Path(database).resolve(strict=True)
    valid_records = {}
    sequences = set()
    stored = invalid = unexpected = duplicate = 0
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        sqlite_ok = db.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        for event_id, node_id, collector, point, name, value_json, quality, observed, unit in db.execute(
                """SELECT record_id,node_id,collector_id,tag_id,name,value_json,quality,observed_at,unit
                   FROM telemetry ORDER BY record_id"""):
            stored += 1
            if node_id not in node_ids or (collector, point) != (DEVICE_ID, POINT_ID):
                unexpected += 1
                continue
            try:
                sequence = json.loads(value_json)
            except (ValueError, TypeError, RecursionError):
                invalid += 1
                continue
            if not _sequence_valid(sequence, samples_per_node) or not _metadata_matches(
                    sequence, name, unit, quality, observed):
                invalid += 1
                continue
            record = (node_id, sequence)
            duplicate += record in sequences
            sequences.add(record)
            valid_records[str(event_id)] = record
        database_bytes = _file_bytes(path)
        wal_bytes = _file_bytes(Path(str(path) + "-wal"))

    matched_ids = set()
    matched_sequences = set()
    ack_mismatches = 0
    for node_id, sequence, event_id in acks:
        record = (node_id, sequence)
        if (not _sequence_valid(sequence, samples_per_node) or not _event_id_valid(event_id)
                or valid_records.get(event_id) != record
                or event_id in matched_ids or record in matched_sequences):
            ack_mismatches += 1
            continue
        matched_ids.add(event_id)
        matched_sequences.add(record)

    unique = len(sequences)
    missing = attempted - unique
    unacknowledged = len(valid_records) - len(matched_ids)
    passed = (sqlite_ok and stored == attempted == len(acks)
              and not any((missing, duplicate, invalid, unexpected, ack_mismatches, unacknowledged)))
    return {
        "attempted": attempted, "stored": stored, "acknowledged": len(acks),
        "unique": unique, "missing": missing, "duplicate": duplicate, "invalid": invalid,
        "unexpected": unexpected, "ack_mismatches": ack_mismatches,
        "unacknowledged_commits": unacknowledged,
        "database_bytes": database_bytes, "wal_bytes": wal_bytes,
        "sqlite_quick_check_ok": sqlite_ok, "passed": passed,
    }


def _history_error(exc):
    if exc.code == "HTTP_ERROR" and type(exc.status) is int and 100 <= exc.status <= 599:
        return f"HTTP_{exc.status}"
    if exc.code in ("TIMEOUT", "TRANSPORT_ERROR", "INVALID_RESPONSE"):
        return exc.code
    return "HISTORY_ERROR"


def verify_history(port, admin_token, nodes, samples_per_node, *, page_size=50, acks=None):
    """Fetch every node's bounded snapshot through the scoped Python SDK.

    A single read-only viewer credential covers just the benchmark points.
    Registration and key setup are excluded from the history timings. Each
    measured page is one API request (including any unsuccessful request).
    """
    node_ids = _expected_nodes(nodes, samples_per_node)
    if type(page_size) is not int or not 1 <= page_size <= 1000:
        raise ValueError("Page size must be from 1 to 1000.")
    expected = len(node_ids) * samples_per_node
    errors = Counter()
    sequences = set()
    event_ids = set()
    returned_acks = set()
    retrieved = invalid = duplicate = event_id_duplicates = pages_succeeded = 0
    timings = []
    try:
        key = request(port, "/api/api-keys", admin_token, {
            "name": "Benchmark history reader", "role": "viewer",
            "grants": [{"node_id": node_id, "collector_id": DEVICE_ID, "tag_id": POINT_ID}
                       for node_id, _ in nodes],
        })["api_key"]
        client = CloudClient(f"http://127.0.0.1:{port}", key)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, http.client.HTTPException):
        errors["KEY_SETUP_FAILED"] += 1
        elapsed = 0.0
    else:
        start = time.perf_counter()
        max_pages = (samples_per_node + page_size - 1) // page_size + 1
        for node_id, _ in nodes:
            after, through = "0", None
            for _ in range(max_pages):
                request_start = time.perf_counter()
                try:
                    page = client.get_history_page(node_id, device_id=DEVICE_ID, point_id=POINT_ID,
                                                   after=after, through=through, limit=page_size)
                except CloudError as exc:
                    errors[_history_error(exc)] += 1
                    break
                finally:
                    timings.append(time.perf_counter() - request_start)
                pages_succeeded += 1
                through = page["through"]
                after = page["next_cursor"]
                for event in page["events"]:
                    retrieved += 1
                    event_id = event["event_id"]
                    event_id_duplicates += event_id in event_ids
                    event_ids.add(event_id)
                    sequence = event.get("value")
                    if (event.get("node_id") != node_id
                            or (event.get("device_id"), event.get("point_id")) != (DEVICE_ID, POINT_ID)
                            or not _event_id_valid(event_id)
                            or not _sequence_valid(sequence, samples_per_node)
                            or not _metadata_matches(sequence, event.get("name"), event.get("unit"),
                                                     event.get("quality"), event.get("observed_at"))):
                        invalid += 1
                        continue
                    record = (node_id, sequence)
                    duplicate += record in sequences
                    sequences.add(record)
                    returned_acks.add((node_id, sequence, event_id))
                if not page["has_more"]:
                    break
            else:
                # Bound even a faulty service returning endlessly growing cursors.
                errors["PAGE_LIMIT"] += 1
        elapsed = time.perf_counter() - start

    unique = len(sequences)
    missing = expected - unique
    ack_mismatches = 0
    if acks is not None:
        expected_acks = set(map(tuple, acks))
        ack_mismatches = len(returned_acks.symmetric_difference(expected_acks)) + len(acks) - len(expected_acks)
    passed = (retrieved == expected and not errors
              and not any((missing, duplicate, invalid, event_id_duplicates, ack_mismatches)))
    return {
        "expected": expected, "retrieved": retrieved, "unique": unique,
        "missing": missing, "duplicate": duplicate, "invalid": invalid,
        "event_id_duplicates": event_id_duplicates, "ack_mismatches": ack_mismatches,
        "pages_attempted": len(timings), "pages_succeeded": pages_succeeded,
        "errors": dict(sorted(errors.items())), "elapsed_seconds": elapsed,
        "page_latency_ms": latency_summary(timings), "passed": passed,
    }
