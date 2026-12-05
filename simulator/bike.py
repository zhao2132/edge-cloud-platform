"""Read-only simulated bicycle gateway using the project's v1 edge protocol."""

import argparse
import math
import os
import sys
import time

from .node import NodeClient, ProtocolError, now, timestamp


def publish(cloud, cycle):
    cloud.post(f"/api/nodes/{cloud.node_id}/heartbeat", {})
    # Charge one point per sample while docked, then discharge during the ride.
    phase = cycle % 16
    docked = phase < 8
    battery = 72 + min(phase, 16 - phase)
    observed = timestamp(now())
    route = f"/api/v1/nodes/{cloud.node_id}/telemetry"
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
        cloud.post(route, reading, expected=201)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between samples")
    parser.add_argument("--once", action="store_true", help="send one heartbeat and both readings")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 0.1:
        parser.error("interval must be finite and at least 0.1 seconds")
    try:
        cloud = NodeClient(os.environ["CLOUD_URL"], os.environ["CLOUD_NODE_ID"], os.environ["CLOUD_NODE_TOKEN"])
    except (KeyError, ValueError) as error:
        parser.error(str(error))
    print(f"Simulated bicycle gateway {cloud.node_id}: publishing battery_level and docked", flush=True)
    cycle = 0
    try:
        while True:
            try:
                publish(cloud, cycle)
            except ProtocolError as error:
                print(error, file=sys.stderr, flush=True)
                if args.once:
                    return 1
            if args.once:
                return 0
            cycle += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
