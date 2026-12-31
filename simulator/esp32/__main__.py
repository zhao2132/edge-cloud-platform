"""Run the simulated ESP32-C3 gateway under Linux or WSL with PYTHONPATH=cloud."""

import argparse
import math
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time

from bridge.config import BridgeError
from cloud.edge_outbox import DeliveryError
from simulator.node import NodeClient, ProtocolError
from .board import BoardError, open_board
from .gateway import cycle, gateway_state


def stop(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--host-test", action="store_true", help="run firmware under CPython for protocol tests only")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 0.1:
        parser.error("interval must be finite and at least 0.1 seconds")
    signal.signal(signal.SIGTERM, stop)
    try:
        cloud = NodeClient(os.environ["CLOUD_URL"], os.environ["CLOUD_NODE_ID"], os.environ["CLOUD_NODE_TOKEN"])
        with gateway_state(args.state, cloud) as (journal, outbox), open_board(qemu=not args.host_test) as board:
            print("Cooling station online:", "CPython protocol test" if args.host_test else "ESP32-C3 QEMU", flush=True)
            while True:
                try:
                    cycle(cloud, board, journal, outbox)
                except (ProtocolError, DeliveryError, BridgeError) as error:
                    print(f"{error} Pending telemetry: {outbox.pending}", file=sys.stderr, flush=True)
                time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    except (KeyError, ValueError, OSError, sqlite3.Error, BoardError, BridgeError) as error:
        print(f"Cooling gateway stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
