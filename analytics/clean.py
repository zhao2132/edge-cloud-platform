"""Clean a bounded raw telemetry archive into an independent, auditable database."""

import argparse
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
from uuid import UUID, uuid4

from analytics.cleaning import PointPolicy, RawEvent, clean_point
from analytics.run_clock import RunClock


# Work is deliberately bounded per run. Large deployments should partition archives.
MAX_EVENTS = 200_000
MAX_SLOTS = 200_000
MAX_POINTS = 128
APPLICATION_ID = 0x45434C4E
SCHEMA_VERSION = 1


class CleaningError(ValueError):
    """Invalid cleaner inputs or inconsistent archive provenance."""


@dataclass(frozen=True)
class PointSummary:
    point_id: str
    stream_id: int
    last_cursor: int
    raw_count: int
    expected_count: int
    clean_count: int
    issue_count: int
    missing_count: int
    reason_counts: dict[str, int]


@dataclass(frozen=True)
class CleaningRun:
    run_id: str
    points: tuple[PointSummary, ...]


def _decimal_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value) or int(value) >= 2**64:
        raise CleaningError("Expected a decimal unsigned 64-bit device or point identifier.")
    return str(int(value))


def _utc(value):
    if not isinstance(value, str):
        raise CleaningError("Profile times must be ISO 8601 strings with a timezone.")
    try:
        value = datetime.fromisoformat(value)
        if value.utcoffset() is None:
            raise ValueError
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise CleaningError("Profile times must be ISO 8601 strings with a timezone.") from None


def _unique_keys(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise CleaningError(f"Duplicate profile property: {key}")
        values[key] = value
    return values


def load_profile(path):
    with Path(path).open(encoding="utf-8") as source:
        document = json.load(source, object_pairs_hook=_unique_keys)
    if not isinstance(document, dict) or set(document) != {"start", "before", "points"}:
        raise CleaningError("Profile requires exactly start, before and points.")
    start, before = _utc(document["start"]), _utc(document["before"])
    if before <= start:
        raise CleaningError("Profile before must follow start.")
    entries = document["points"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_POINTS:
        raise CleaningError(f"Profile requires 1 to {MAX_POINTS} point policies.")
    policies = {}
    slots = 0
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
                "point_id", "unit", "minimum", "maximum", "cadence_seconds"}:
            raise CleaningError("Point policy requires point_id, unit, minimum, maximum and cadence_seconds.")
        point = _decimal_id(entry["point_id"])
        if point in policies:
            raise CleaningError(f"Duplicate point policy: {point}")
        unit, minimum, maximum, cadence = (entry[k] for k in ("unit", "minimum", "maximum", "cadence_seconds"))
        if not isinstance(unit, str) or not unit.strip() or len(unit) > 100:
            raise CleaningError(f"Invalid measurement unit for point {point}.")
        if type(minimum) not in (float, int) or type(maximum) not in (float, int):
            raise CleaningError(f"Point {point} requires finite numeric bounds.")
        try:
            finite = math.isfinite(minimum) and math.isfinite(maximum)
        except OverflowError:
            finite = False
        if not finite or minimum > maximum:
            raise CleaningError(f"Point {point} requires ordered finite numeric bounds.")
        if type(cadence) is not int or not 1 <= cadence <= 86400:
            raise CleaningError(f"Invalid cadence for point {point}.")
        slots += -((start - before) // timedelta(seconds=cadence))
        if slots > MAX_SLOTS:
            raise CleaningError(f"Profile exceeds {MAX_SLOTS} expected slots per run.")
        policies[point] = PointPolicy(unit, minimum, maximum, cadence)
    return start, before, policies


def _prepare_output(db):
    application_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if application_id == APPLICATION_ID and version == SCHEMA_VERSION:
        return
    tables = db.execute("SELECT name FROM sqlite_master WHERE substr(name,1,7) != 'sqlite_'").fetchone()
    if application_id or version or tables:
        raise CleaningError("Output must be a new file or an existing cleaner database.")

    db.execute("""CREATE TABLE cleaning_runs (
        run_id TEXT PRIMARY KEY, archive_path TEXT NOT NULL, origin TEXT NOT NULL,
        node_id TEXT NOT NULL, device_id TEXT NOT NULL,
        start_at TEXT NOT NULL, before_at TEXT NOT NULL, profile_json TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE cleaned_points (
        run_id TEXT NOT NULL REFERENCES cleaning_runs(run_id), point_id TEXT NOT NULL,
        stream_id INTEGER NOT NULL, last_cursor INTEGER NOT NULL,
        raw_count INTEGER NOT NULL, expected_count INTEGER NOT NULL, clean_count INTEGER NOT NULL,
        issue_count INTEGER NOT NULL, missing_count INTEGER NOT NULL, reason_counts_json TEXT NOT NULL,
        PRIMARY KEY(run_id, point_id)
    )""")
    db.execute("""CREATE TABLE clean_samples (
        run_id TEXT NOT NULL, point_id TEXT NOT NULL, event_id INTEGER NOT NULL,
        observed_at TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL,
        PRIMARY KEY(run_id, point_id, event_id),
        UNIQUE(run_id, point_id, observed_at),
        FOREIGN KEY(run_id, point_id) REFERENCES cleaned_points(run_id, point_id)
    )""")
    db.execute("""CREATE TABLE cleaning_issues (
        run_id TEXT NOT NULL, point_id TEXT NOT NULL, event_id INTEGER NOT NULL,
        observed_at TEXT, code TEXT NOT NULL,
        PRIMARY KEY(run_id, point_id, event_id, code),
        FOREIGN KEY(run_id, point_id) REFERENCES cleaned_points(run_id, point_id)
    )""")
    db.execute("""CREATE TABLE missing_gaps (
        run_id TEXT NOT NULL, point_id TEXT NOT NULL, start_at TEXT NOT NULL,
        before_at TEXT NOT NULL, slot_count INTEGER NOT NULL,
        PRIMARY KEY(run_id, point_id, start_at),
        FOREIGN KEY(run_id, point_id) REFERENCES cleaned_points(run_id, point_id)
    )""")
    db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _streams(db, node_id, device_id, policies, origin):
    selected = db.execute("""SELECT origin, point_id, stream_id, last_cursor
        FROM archive_streams WHERE node_id=? AND device_id=? ORDER BY point_id""", (node_id, device_id))
    candidates = {}
    for source, point, stream, cursor in selected:
        if point in policies and (origin is None or source == origin):
            candidates.setdefault(source, {})[point] = (stream, cursor)
    if len(candidates) != 1:
        if len(candidates) > 1:
            raise CleaningError("Node has multiple archive origins. Select one with --origin (exact stored origin).")
        raise CleaningError("No matching archived node/device/point streams.")
    source, streams = next(iter(candidates.items()))
    absent = policies.keys() - streams.keys()
    if absent:
        raise CleaningError("Archive every configured point first. Missing streams: " + ", ".join(sorted(absent)))

    total = 0
    for stream, cursor in streams.values():
        if type(cursor) is not int or cursor < 0:
            raise CleaningError("Invalid archive checkpoint.")
        total += db.execute("SELECT COUNT(*) FROM archive_events WHERE stream_id=? AND event_id<=?",
                            (stream, cursor)).fetchone()[0]
        if total > MAX_EVENTS:
            raise CleaningError(f"Archive exceeds the {MAX_EVENTS}-event run limit; select a smaller archived device.")
    return source, streams


def _write_point(db, run_id, point_id, stream, cursor, result):
    summary = PointSummary(point_id, stream, cursor, result.raw_count, result.expected_count,
                           len(result.samples), len(result.issues), sum(g.count for g in result.missing),
                           result.reason_counts)
    db.execute("INSERT INTO cleaned_points VALUES (?,?,?,?,?,?,?,?,?,?)",
               (run_id, point_id, stream, cursor, summary.raw_count, summary.expected_count,
                summary.clean_count, summary.issue_count, summary.missing_count,
                json.dumps(summary.reason_counts, sort_keys=True)))
    db.executemany("INSERT INTO clean_samples VALUES (?,?,?,?,?,?)",
                   ((run_id, point_id, s.event_id, s.observed_at, float(s.value), s.unit) for s in result.samples))
    db.executemany("INSERT INTO cleaning_issues VALUES (?,?,?,?,?)",
                   ((run_id, point_id, i.event_id, i.observed_at, i.code) for i in result.issues))
    db.executemany("INSERT INTO missing_gaps VALUES (?,?,?,?,?)",
                   ((run_id, point_id, g.start, g.before, g.count) for g in result.missing))
    return summary


def clean_archive(archive, output, node_id, profile, *, device_id="101", origin=None):
    """Create a distinct committed run from an immutable read snapshot of the raw archive."""
    raw_path = Path(archive).resolve(strict=True)
    output_path = Path(output).resolve()
    if not raw_path.is_file():
        raise CleaningError("Raw archive must be an existing file.")
    if output_path == raw_path or (output_path.exists() and output_path.samefile(raw_path)):
        raise CleaningError("Output database must be separate from the raw archive.")
    start, before, policies = load_profile(profile)
    node_id = str(UUID(str(node_id)))
    device_id = _decimal_id(device_id)
    profile_json = json.dumps({"start": start.isoformat(), "before": before.isoformat(),
                               "points": [{"point_id": point, **asdict(policy)}
                                          for point, policy in policies.items()]},
                              ensure_ascii=False, sort_keys=True, allow_nan=False)

    run_id = str(uuid4())
    clock = RunClock.start()
    started_at = clock.started_at
    summaries = []
    with closing(sqlite3.connect(raw_path.as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
        source.execute("PRAGMA query_only = ON")
        source.execute("BEGIN")
        source_origin, streams = _streams(source, node_id, device_id, policies, origin)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(output_path, timeout=10)) as destination:
            destination.execute("PRAGMA foreign_keys = ON")
            with destination:
                destination.execute("BEGIN IMMEDIATE")
                _prepare_output(destination)
                destination.execute("INSERT INTO cleaning_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    (run_id, str(raw_path), source_origin, node_id, device_id,
                                     start.isoformat(), before.isoformat(), profile_json, started_at, started_at))
                for point, policy in policies.items():
                    stream, cursor = streams[point]
                    events = source.execute("""SELECT event_id, observed_at, event_json FROM archive_events
                        WHERE stream_id=? AND event_id<=? ORDER BY event_id""", (stream, cursor))
                    result = clean_point((RawEvent(*row) for row in events), policy,
                                         target=(node_id, device_id, point), start=start, before=before)
                    summaries.append(_write_point(destination, run_id, point, stream, cursor, result))
                destination.execute("UPDATE cleaning_runs SET finished_at=? WHERE run_id=?",
                                    (clock.finished_at(), run_id))
    return CleaningRun(run_id, tuple(summaries))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path, help="existing independent raw archive")
    parser.add_argument("--output", required=True, type=Path, help="separate cleaning database")
    parser.add_argument("--node", required=True, help="archived node UUID")
    parser.add_argument("--device", default="101", help="device ID, default 101")
    parser.add_argument("--origin", help="exact origin stored in the archive; required if ambiguous")
    parser.add_argument("--profile", required=True, type=Path, help="JSON cleaning policy")
    args = parser.parse_args()
    try:
        report = clean_archive(args.archive, args.output, args.node, args.profile,
                               device_id=args.device, origin=args.origin)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Cleaning failed: {exc}\n")
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
