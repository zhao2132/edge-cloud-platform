"""Emit authorized alarm transitions as JSON Lines, in durable cursor order."""
import argparse
import json
import os
import sys
import time

from edge_node_cloud import CloudClient, CloudError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", required=True, help="authorized cloud node UUID")
    parser.add_argument("--after", default="0", help="resume after the last processed transition_id")
    parser.add_argument("--follow", action="store_true", help="continue polling for new transitions")
    args = parser.parse_args()
    cursor = args.after
    try:
        client = CloudClient(os.environ["CLOUD_URL"], os.environ["CLOUD_CONSUMER_KEY"])
        while True:
            page = client.list_alarm_events(args.node, after=cursor)
            for event in page:
                print(json.dumps(event, ensure_ascii=False, allow_nan=False), flush=True)
                cursor = event["transition_id"]
            if len(page) == 100:
                continue
            if not args.follow:
                return 0
            time.sleep(2)
    except KeyboardInterrupt:
        return 0
    except (KeyError, ValueError, CloudError) as error:
        print(f"Alarm feed: {error}. Last cursor: {cursor}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
