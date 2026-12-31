import argparse
import math
import os
from pathlib import Path
import sqlite3
import sys
import time

from cloud.edge_outbox import DeliveryError
from .node import Device, NodeClient, ProtocolError


def main():
    parser = argparse.ArgumentParser(description="Run the independent two-point simulated edge node.")
    parser.add_argument("--state", type=Path, required=True, help="durable SQLite state for this node")
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between cycles (default 2)")
    parser.add_argument("--once", action="store_true", help="run one complete heartbeat, command and sampling cycle")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 0.1:
        parser.error("interval must be at least 0.1 seconds")
    try:
        cloud = NodeClient(os.environ["CLOUD_URL"], os.environ["CLOUD_NODE_ID"], os.environ["CLOUD_NODE_TOKEN"])
        device = Device(args.state, cloud.origin, cloud.node_id)
    except (KeyError, ValueError, sqlite3.Error, OSError) as error:
        parser.error(str(error))
    print(f"Simulated node {cloud.node_id}: publishing Temperature and Vibration", flush=True)
    try:
        while True:
            try:
                device.cycle(cloud)
            except (ProtocolError, DeliveryError) as error:
                print(f"{error} Pending telemetry: {device.outbox.pending}", file=sys.stderr, flush=True)
                if args.once:
                    return 1
            else:
                if device.outbox.pending:
                    print(f"Pending telemetry: {device.outbox.pending}", flush=True)
            if args.once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        device.close()


if __name__ == "__main__":
    raise SystemExit(main())
