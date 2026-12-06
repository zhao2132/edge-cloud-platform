"""Run an isolated end-to-end telemetry ingestion and history benchmark."""

import argparse
from datetime import datetime, timezone
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import secrets
import sqlite3
import sys
import tempfile


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "sdk/python/src"))

from demo.benchmark_load import MAX_NODES, MAX_SAMPLES_PER_NODE, MAX_TOTAL_SAMPLES, run_load
from demo.benchmark_verify import verify_history, verify_storage
from demo.run import cloud, request


def validate_config(node_counts, samples_per_node, page_size):
    if (not node_counts or len(node_counts) != len(set(node_counts))
            or any(type(count) is not int or not 1 <= count <= MAX_NODES for count in node_counts)):
        raise ValueError("Use distinct node counts between 1 and 128.")
    if type(samples_per_node) is not int or not 1 <= samples_per_node <= MAX_SAMPLES_PER_NODE:
        raise ValueError("Use 1 to 10,000 samples per node.")
    if sum(node_counts) * samples_per_node > MAX_TOTAL_SAMPLES:
        raise ValueError("Use at most 200,000 samples across all scenarios per run.")
    if type(page_size) is not int or not 1 <= page_size <= 1000:
        raise ValueError("History page size must be between 1 and 1000.")


def run_scenario(node_count, samples_per_node, page_size):
    """Start a fresh cloud with a generated credential and no existing data."""
    with tempfile.TemporaryDirectory(prefix="edge-cloud-benchmark-") as scratch:
        # The same demo startup is used elsewhere in this project. It binds to
        # loopback and passes explicit settings rather than using the user's env.
        directory = Path(scratch)
        admin = secrets.token_urlsafe(40)
        with cloud(directory, 0, admin) as port:
            nodes = []
            for index in range(node_count):
                node = request(port, "/api/nodes", admin, {"name": f"Benchmark node {index + 1}"})
                nodes.append((node["node_id"], node["node_token"]))
            load = run_load(port, nodes, samples_per_node)
            # Do not include node credentials or per-record acknowledgement IDs
            # in a portable benchmark report.
            acks = load.pop("acknowledgements")
            history = verify_history(port, admin, nodes, samples_per_node, page_size=page_size, acks=acks)
        # Check the final durable contents once all server work has shut down.
        storage = verify_storage(directory / "cloud.sqlite3", nodes, samples_per_node, acks)
    expected = node_count * samples_per_node
    elapsed = load["elapsed_seconds"]
    passed = (load["attempted"] == load["acknowledged"] == expected and not load["errors"]
              and storage["passed"] and history["passed"])
    return {
        "nodes": node_count,
        "samples_per_node": samples_per_node,
        "expected": expected,
        "passed": passed,
        "ingestion": {**load, "attempts_per_second": load["attempted"] / elapsed,
                      "acknowledged_per_second": load["acknowledged"] / elapsed},
        "storage": storage,
        "history": history,
    }


def run_suite(node_counts, samples_per_node, page_size):
    validate_config(node_counts, samples_per_node, page_size)
    started = datetime.now(timezone.utc).isoformat()
    scenarios = []
    for count in node_counts:
        print(f"Running {count} node(s), {samples_per_node} samples per node...", file=sys.stderr, flush=True)
        result = run_scenario(count, samples_per_node, page_size)
        scenarios.append(result)
        ingestion = result["ingestion"]
        print(f"  {'PASS' if result['passed'] else 'FAIL'}: {ingestion['acknowledged']}/{result['expected']} "
              f"acknowledged, {ingestion['acknowledged_per_second']:.1f} samples/s",
              file=sys.stderr, flush=True)
    return {
        "report_version": 1,
        "started_at": started,
        "environment": {
            "os": platform.system(),
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "logical_cpus": os.cpu_count(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "fastapi": version("fastapi"),
            "uvicorn": version("uvicorn"),
        },
        "configuration": {
            "node_counts": list(node_counts),
            "samples_per_node": samples_per_node,
            "history_page_size": page_size,
            "transport": "loopback HTTP/1.1",
            "server": "one uvicorn server thread in the benchmark process, SQLite WAL",
            "ingestion_writer": "bounded FIFO group commit",
            "client": "one concurrent worker and persistent connection per virtual node",
            "automatic_retries": False,
        },
        "passed": all(result["passed"] for result in scenarios),
        "scenarios": scenarios,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nodes", type=int, nargs="+", default=[1, 8, 32],
                        help="distinct simultaneous node counts, one fresh cloud per count")
    parser.add_argument("--samples-per-node", type=int, default=150)
    parser.add_argument("--page-size", type=int, default=50)
    parser.add_argument("--output", type=Path, help="optional JSON report file; must not already exist")
    args = parser.parse_args()
    try:
        validate_config(args.nodes, args.samples_per_node, args.page_size)
        if args.output is not None and args.output.exists():
            parser.error("The output file already exists. Choose a new file.")
        report = run_suite(args.nodes, args.samples_per_node, args.page_size)
        encoded = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as target:
                target.write(encoded)
            print(f"Report: {args.output}", file=sys.stderr)
        print(encoded, end="")
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Benchmark failed: {exc}\n")
    if not report["passed"]:
        parser.exit(2, "Benchmark integrity checks failed. Review the report.\n")


if __name__ == "__main__":
    main()
