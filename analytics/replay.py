"""Upload synthetic JSONL measurements through the existing node protocol."""

import argparse
from contextlib import closing, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from simulator.node import NodeClient, ProtocolError
from cloud.edge_outbox import matches_receipt


def _resume(db, cloud, source):
    # Bind one cursor to one immutable input and destination. Persist the next
    # UUID before sending so a lost response never creates a second event.
    digest = hashlib.file_digest(source, "sha256").hexdigest()
    source.seek(0)
    identity = (cloud.origin, cloud.node_id, digest)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS replay_progress (
            id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT NOT NULL, node TEXT NOT NULL,
            digest TEXT NOT NULL, confirmed INTEGER NOT NULL, next_sample TEXT NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO replay_progress VALUES (1,?,?,?,0,?)", (*identity, str(uuid4())))
        row = db.execute("SELECT origin,node,digest,confirmed,next_sample FROM replay_progress WHERE id=1").fetchone()
        if row[:3] != identity:
            raise ValueError("Checkpoint belongs to another dataset, cloud or node.")
        return row[3:]


def replay_dataset(cloud, path, *, checkpoint=None):
    count = 0
    try:
        if checkpoint is not None:
            checkpoint = Path(checkpoint)
            if checkpoint.resolve() == Path(path).resolve():
                raise ValueError("Use a separate replay checkpoint.")
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
        with Path(path).open("rb") as source, (
            closing(sqlite3.connect(checkpoint)) if checkpoint else nullcontext()
        ) as db:
            if db is not None:
                count, sample_id = _resume(db, cloud, source)
            cloud.post(f"/api/nodes/{cloud.node_id}/heartbeat", {})
            for line_number, line in enumerate(source, start=1):
                if line_number <= count:
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                    measurement = record["telemetry"]
                    if not isinstance(measurement, dict) or measurement.get("spec_version") != "1.0":
                        raise ValueError
                except (ValueError, TypeError, KeyError):
                    raise ValueError(f"Invalid dataset entry at line {line_number}.") from None
                if db is not None and measurement.get("sample_id") is None:
                    measurement["sample_id"] = sample_id
                ack = cloud.post(f"/api/v1/nodes/{cloud.node_id}/telemetry", measurement, expected=201)
                if db is not None:
                    if not matches_receipt(cloud.node_id, measurement, ack):
                        raise ProtocolError("Mismatched replay acknowledgement")
                    following = str(uuid4())
                    with db:
                        saved = db.execute("""UPDATE replay_progress SET confirmed=?,next_sample=?
                            WHERE id=1 AND confirmed=? AND next_sample=?""",
                            (line_number, following, count, sample_id))
                        if saved.rowcount != 1:
                            raise ValueError("Another replay advanced this checkpoint.")
                    sample_id = following
                count += 1
    except (OSError, ValueError, ProtocolError, sqlite3.Error) as exc:
        # If a response was lost, the last upload might already be stored.
        raise RuntimeError(f"Replay stopped after {count} acknowledged rows: {exc}") from exc
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--checkpoint", type=Path, help="SQLite progress file for resumable replay of one dataset")
    args = parser.parse_args()
    try:
        client = NodeClient(os.environ["CLOUD_URL"], os.environ["CLOUD_NODE_ID"], os.environ["CLOUD_NODE_TOKEN"])
        count = replay_dataset(client, args.dataset, checkpoint=args.checkpoint)
    except (KeyError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(f"Confirmed {count} synthetic measurement rows.")


if __name__ == "__main__":
    main()
