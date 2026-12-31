"""Bicycle telemetry and versioned unlock prompts using the project's v1 edge protocol."""

import argparse
from contextlib import closing
import math
import os
from pathlib import Path
import sqlite3
import sys
import time

from cloud.edge_outbox import DeliveryError, TelemetryOutbox
from .bike_prompt import BikePrompt
from .node import NodeClient, ProtocolError, now, publish, timestamp


def readings(cycle):
    # Charge one point per sample while docked, then discharge during the ride.
    phase = cycle % 16
    docked = phase < 8
    battery = 72 + min(phase, 16 - phase)
    observed = timestamp(now())
    samples = []
    for point_id, name, value, unit in (
        ("1001", "battery_level", battery, "%"),
        ("1002", "docked", docked, None),
    ):
        reading = {
            "spec_version": "1.0", "device_id": "101", "point_id": point_id,
            "name": name, "quality": "NORMAL", "observed_at": observed, "value": value,
        }
        if unit is not None:
            reading["unit"] = unit
        samples.append(reading)
    return samples


def cycle_once(cloud, outbox, cycle, prompt):
    try:
        cloud.post(f"/api/nodes/{cloud.node_id}/heartbeat", {})
    except ProtocolError:
        outbox.enqueue(readings(cycle))
        raise
    # History backpressure can reject telemetry while file receipts are healthy.
    try:
        publish(cloud, outbox, readings(cycle))
    finally:
        prompt.sync(cloud)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="durable SQLite state for this gateway")
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between samples")
    parser.add_argument("--once", action="store_true", help="send one heartbeat and both readings")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 0.1:
        parser.error("interval must be finite and at least 0.1 seconds")
    try:
        cloud = NodeClient(os.environ["CLOUD_URL"], os.environ["CLOUD_NODE_ID"], os.environ["CLOUD_NODE_TOKEN"])
        path = args.state or Path.home() / ".edge-cloud" / f"bike-{cloud.node_id}.sqlite3"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            outbox = TelemetryOutbox(db, cloud.origin, cloud.node_id, "bike")
            return run(cloud, outbox, BikePrompt(db, cloud.node_id), args)
    except (KeyError, ValueError, sqlite3.Error, OSError) as error:
        parser.error(str(error))


def run(cloud, outbox, prompt, args):
    print(f"Simulated bicycle gateway {cloud.node_id}: publishing battery_level and docked", flush=True)
    cycle = 0
    try:
        while True:
            if cycle % 16 == 8:
                try:
                    prompt.unlock()
                except ProtocolError as error:
                    print(error, file=sys.stderr, flush=True)
            try:
                cycle_once(cloud, outbox, cycle, prompt)
            except (ProtocolError, DeliveryError) as error:
                print(f"{error} Pending telemetry: {outbox.pending}", file=sys.stderr, flush=True)
                if args.once:
                    return 1
            else:
                if outbox.pending:
                    print(f"Pending telemetry: {outbox.pending}", flush=True)
            if args.once:
                return 0
            cycle += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
