"""Persist authorized telemetry in an independent consumer database."""

import argparse
from contextlib import closing
from dataclasses import dataclass
from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from uuid import UUID
import warnings

from edge_node_cloud import CloudClient, CloudError


class ArchiveError(RuntimeError):
    pass


@dataclass(frozen=True)
class ArchiveResult:
    inserted: int
    pages: int
    cursor: str


def decimal_id(value, maximum):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value) or int(value) > maximum:
        raise ArchiveError("Invalid decimal identifier.")
    return int(value)


def cursor_id(value):
    return decimal_id(value, 2**63 - 1)


def open_archive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    try:
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS archive_streams (
                stream_id INTEGER PRIMARY KEY,
                origin TEXT NOT NULL, node_id TEXT NOT NULL, device_id TEXT NOT NULL, point_id TEXT NOT NULL,
                last_cursor INTEGER NOT NULL DEFAULT 0,
                UNIQUE(origin, node_id, device_id, point_id)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS archive_events (
                stream_id INTEGER NOT NULL REFERENCES archive_streams(stream_id),
                event_id INTEGER NOT NULL,
                observed_at TEXT NOT NULL,
                event_json TEXT NOT NULL,
                PRIMARY KEY(stream_id, event_id)
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS archive_observed
                ON archive_events(stream_id, observed_at, event_id)""")
    except BaseException:
        db.close()
        raise
    return db


def checked_page(page, target, after, through):
    """Reject a malformed or inconsistent reply before advancing the checkpoint."""
    try:
        upper = cursor_id(page["through"])
        following = cursor_id(page["next_cursor"])
        more = page["has_more"]
        events = page["events"]
        if (type(more) is not bool or not isinstance(events, list)
                or not after <= following <= upper or (through is not None and upper != through)):
            raise ArchiveError("Inconsistent history page bounds.")
        rows = []
        previous = after
        for event in events:
            event_id = cursor_id(event["event_id"])
            if (not previous < event_id <= following or
                    (event["node_id"], event["device_id"], event["point_id"]) != target or
                    not isinstance(event["observed_at"], str)):
                raise ArchiveError("History page contains an invalid event or target.")
            rows.append((event_id, event["observed_at"], json.dumps(event, allow_nan=False, ensure_ascii=False)))
            previous = event_id
        if more and (not rows or following != rows[-1][0] or following >= upper):
            raise ArchiveError("History page does not advance.")
        if not more and following != upper:
            raise ArchiveError("Final page does not reach its snapshot bound.")
        return rows, following, upper, more
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ArchiveError("Malformed history page.") from exc


def archive_point(client, origin, database, node_id, device_id, point_id, *, limit=100):
    """Advance one explicit point's durable checkpoint through a finite snapshot."""
    node_id = str(UUID(node_id))
    device_id = str(decimal_id(device_id, 2**64 - 1))
    point_id = str(decimal_id(point_id, 2**64 - 1))
    target = (node_id, device_id, point_id)
    parts = urlsplit(origin)
    hostname = parts.hostname
    host = f"[{hostname}]" if hostname and ":" in hostname else hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    origin = f"{parts.scheme}://{host}:{port}"
    inserted = pages = 0
    through = None
    with closing(open_archive(Path(database))) as db:
        with db:
            db.execute("INSERT OR IGNORE INTO archive_streams(origin,node_id,device_id,point_id) VALUES (?,?,?,?)",
                       (origin, *target))
            stream, after = db.execute("""SELECT stream_id,last_cursor FROM archive_streams
                WHERE origin=? AND node_id=? AND device_id=? AND point_id=?""",
                (origin, *target)).fetchone()
        while True:
            page = client.get_history_page(node_id, device_id=device_id, point_id=point_id,
                                           limit=limit, after=str(after),
                                           through=str(through) if through is not None else None)
            rows, following, through, more = checked_page(page, target, after, through)
            with db:
                db.execute("BEGIN IMMEDIATE")
                saved = db.execute("SELECT last_cursor FROM archive_streams WHERE stream_id=?", (stream,)).fetchone()
                if saved is None or saved[0] != after:
                    raise ArchiveError("Another consumer advanced this stream. Run again from the saved checkpoint.")
                db.executemany("""INSERT INTO archive_events(stream_id,event_id,observed_at,event_json)
                    VALUES (?,?,?,?)""", ((stream, *row) for row in rows))
                db.execute("UPDATE archive_streams SET last_cursor=? WHERE stream_id=?", (following, stream))
            inserted += len(rows)
            pages += 1
            after = following
            if not more:
                return ArchiveResult(inserted, pages, str(after))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="cloud origin")
    parser.add_argument("--node", required=True, help="node UUID")
    parser.add_argument("--device", required=True)
    parser.add_argument("--point", required=True)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            key = os.environ.get("CLOUD_API_KEY") or getpass("Consumer API key: ")
        result = archive_point(CloudClient(args.url, key), args.url, args.database, args.node,
                               args.device, args.point, limit=args.limit)
    except (CloudError, ArchiveError, ValueError, OSError, sqlite3.Error, GetPassWarning) as exc:
        parser.error(str(exc))
    print(f"Archived {result.inserted} new events in {result.pages} pages; checkpoint {result.cursor}")


if __name__ == "__main__":
    main()
