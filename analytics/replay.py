"""Upload synthetic JSONL measurements through the existing node protocol."""

import argparse
import json
import os
from pathlib import Path

from simulator.node import NodeClient, ProtocolError


def replay_dataset(cloud, path):
    count = 0
    try:
        with Path(path).open(encoding="utf-8") as source:
            cloud.post(f"/api/nodes/{cloud.node_id}/heartbeat", {})
            for line_number, line in enumerate(source, start=1):
                try:
                    record = json.loads(line)
                    measurement = record["telemetry"]
                    if not isinstance(measurement, dict) or measurement.get("spec_version") != "1.0":
                        raise ValueError
                except (ValueError, TypeError, KeyError):
                    raise ValueError(f"Invalid dataset entry at line {line_number}.") from None
                cloud.post(f"/api/v1/nodes/{cloud.node_id}/telemetry", measurement, expected=201)
                count += 1
    except (OSError, ValueError, ProtocolError) as exc:
        # If a response was lost, the last upload might already be stored.
        raise RuntimeError(f"Replay stopped after {count} acknowledged rows: {exc}") from exc
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    args = parser.parse_args()
    try:
        client = NodeClient(os.environ["CLOUD_URL"], os.environ["CLOUD_NODE_ID"], os.environ["CLOUD_NODE_TOKEN"])
        count = replay_dataset(client, args.dataset)
    except (KeyError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(f"Uploaded {count} synthetic measurement rows.")


if __name__ == "__main__":
    main()
