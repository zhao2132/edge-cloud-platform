"""Analyze reproducible trend windows over an independent cleaned telemetry database."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from analytics.clean import (
    APPLICATION_ID as CLEAN_APPLICATION_ID,
    SCHEMA_VERSION as CLEAN_SCHEMA_VERSION,
    MAX_EVENTS,
    MAX_POINTS,
    _decimal_id,
    _unique_keys,
    _utc,
)
from analytics.cleaning import CleanSample, finite_number
from analytics.run_clock import RunClock
from analytics.trend import MAX_WINDOW_SLOTS, PointTrendPolicy, WindowPolicy, analyze_point


APPLICATION_ID = 0x45435452
SCHEMA_VERSION = 1
MAX_WINDOWS = 200_000
STATUSES = ("NORMAL", "WATCH", "TREND_ALERT", "INSUFFICIENT_DATA")


class AnalysisError(ValueError):
    """Invalid trend inputs or inconsistent source provenance."""


@dataclass(frozen=True)
class TrendPointSummary:
    point_id: str
    unit: str
    cadence_seconds: int
    source_stream_id: int
    last_cursor: int
    baseline_count: int
    baseline_expected_count: int
    baseline_coverage: float
    baseline_mean: float | None
    window_count: int
    status_counts: dict[str, int]
    first_alert_before: str | None


@dataclass(frozen=True)
class AnalysisRun:
    run_id: str
    cleaning_run_id: str
    points: tuple[TrendPointSummary, ...]


def load_profile(path):
    """Parse a strict trend profile using the core policy validators."""
    with Path(path).open(encoding="utf-8") as source:
        document = json.load(source, object_pairs_hook=_unique_keys)
    time_fields = ("baseline_start", "baseline_before", "evaluation_start", "evaluation_before")
    if not isinstance(document, dict) or set(document) != set(time_fields) | {
            "window_seconds", "step_seconds", "min_coverage_ratio", "points"}:
        raise AnalysisError("Profile requires the baseline/evaluation bounds, window, step, coverage and points.")
    window = WindowPolicy(
        *(_utc(document[field]) for field in time_fields),
        document["window_seconds"], document["step_seconds"], document["min_coverage_ratio"],
    )
    entries = document["points"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_POINTS:
        raise AnalysisError(f"Profile requires 1 to {MAX_POINTS} point policies.")
    policies = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
                "point_id", "unit", "cadence_seconds", "direction", "min_slope_per_hour",
                "min_deviation", "consecutive_windows"}:
            raise AnalysisError("Point policy requires point_id, unit, cadence, direction and trend thresholds.")
        point_id = _decimal_id(entry["point_id"])
        if point_id in policies:
            raise AnalysisError(f"Duplicate point policy: {point_id}")
        policies[point_id] = PointTrendPolicy(
            unit=entry["unit"], cadence_seconds=entry["cadence_seconds"], direction=entry["direction"],
            min_slope_per_hour=entry["min_slope_per_hour"], min_deviation=entry["min_deviation"],
            consecutive_windows=entry["consecutive_windows"],
        )

    duration = timedelta(seconds=window.window_seconds)
    interval = timedelta(seconds=window.step_seconds)
    windows = 1 + (window.evaluation_before - window.evaluation_start - duration) // interval
    if windows <= 0:
        raise AnalysisError("Evaluation interval must contain at least one complete trend window.")
    if windows * len(policies) > MAX_WINDOWS:
        raise AnalysisError(f"Profile exceeds the {MAX_WINDOWS}-window run limit.")
    slots = sum(window.window_seconds // policy.cadence_seconds for policy in policies.values())
    if windows * slots > MAX_WINDOW_SLOTS:
        raise AnalysisError("Profile exceeds the bounded analysis workload.")
    return window, policies


def _profile_json(window, policies):
    document = asdict(window)
    for field in ("baseline_start", "baseline_before", "evaluation_start", "evaluation_before"):
        document[field] = document[field].isoformat()
    document["points"] = [{"point_id": point_id, **asdict(policy)} for point_id, policy in policies.items()]
    return json.dumps(document, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _prepare_output(db):
    application_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if application_id == APPLICATION_ID and version == SCHEMA_VERSION:
        return
    tables = db.execute("SELECT name FROM sqlite_master WHERE substr(name,1,7) != 'sqlite_'").fetchone()
    if application_id or version or tables:
        raise AnalysisError("Output must be a new file or an existing trend analysis database.")
    db.execute("""CREATE TABLE analysis_runs (
        run_id TEXT PRIMARY KEY, cleaning_path TEXT NOT NULL, cleaning_run_id TEXT NOT NULL,
        archive_path TEXT NOT NULL, origin TEXT NOT NULL, node_id TEXT NOT NULL, device_id TEXT NOT NULL,
        baseline_start TEXT NOT NULL, baseline_before TEXT NOT NULL,
        evaluation_start TEXT NOT NULL, evaluation_before TEXT NOT NULL, profile_json TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE trend_points (
        run_id TEXT NOT NULL REFERENCES analysis_runs(run_id), point_id TEXT NOT NULL,
        unit TEXT NOT NULL, cadence_seconds INTEGER NOT NULL,
        source_stream_id INTEGER NOT NULL, last_cursor INTEGER NOT NULL,
        baseline_count INTEGER NOT NULL, baseline_expected_count INTEGER NOT NULL,
        baseline_coverage REAL NOT NULL, baseline_mean REAL,
        window_count INTEGER NOT NULL, status_counts_json TEXT NOT NULL, first_alert_before TEXT,
        PRIMARY KEY(run_id, point_id)
    )""")
    db.execute("""CREATE TABLE trend_results (
        run_id TEXT NOT NULL, point_id TEXT NOT NULL,
        window_start TEXT NOT NULL, window_before TEXT NOT NULL,
        observed_count INTEGER NOT NULL, expected_count INTEGER NOT NULL, coverage REAL NOT NULL,
        mean REAL, slope_per_hour REAL, deviation REAL, streak INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('NORMAL','WATCH','TREND_ALERT','INSUFFICIENT_DATA')),
        reason TEXT NOT NULL,
        PRIMARY KEY(run_id, point_id, window_before),
        FOREIGN KEY(run_id, point_id) REFERENCES trend_points(run_id, point_id)
    )""")
    db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _select_cleaning_run(source, cleaning_run_id):
    if (source.execute("PRAGMA application_id").fetchone()[0] != CLEAN_APPLICATION_ID
            or source.execute("PRAGMA user_version").fetchone()[0] != CLEAN_SCHEMA_VERSION):
        raise AnalysisError("Source must be a supported independent cleaner database.")
    if cleaning_run_id is not None:
        cleaning_run_id = str(UUID(str(cleaning_run_id)))
        selected = source.execute("SELECT * FROM cleaning_runs WHERE run_id=?", (cleaning_run_id,)).fetchone()
        if selected is None:
            raise AnalysisError("Requested cleaning run does not exist.")
        return selected
    runs = source.execute("SELECT * FROM cleaning_runs ORDER BY finished_at, run_id LIMIT 2").fetchall()
    if not runs:
        raise AnalysisError("Source contains no completed cleaning run.")
    if len(runs) > 1:
        raise AnalysisError("Source contains multiple cleaning runs. Select one explicitly with --run.")
    return runs[0]


def _source_points(source, run, policies, window):
    clean_start, clean_before = _utc(run["start_at"]), _utc(run["before_at"])
    if window.baseline_start < clean_start or window.evaluation_before > clean_before:
        raise AnalysisError("Baseline and evaluation intervals must lie within the cleaning run's interval.")
    try:
        profile = json.loads(run["profile_json"], object_pairs_hook=_unique_keys)
        original = {entry["point_id"]: entry for entry in profile["points"]}
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError("Invalid cleaning run profile metadata.") from exc
    selected = {}
    total = 0
    for point_id, policy in policies.items():
        original_policy = original.get(point_id)
        row = source.execute("""SELECT stream_id,last_cursor,clean_count FROM cleaned_points
            WHERE run_id=? AND point_id=?""", (run["run_id"], point_id)).fetchone()
        if original_policy is None or row is None:
            raise AnalysisError(f"No cleaned point in the selected run: {point_id}")
        if original_policy["unit"] != policy.unit or original_policy["cadence_seconds"] != policy.cadence_seconds:
            raise AnalysisError(f"Trend unit/cadence differs from the cleaning policy for point {point_id}.")
        cadence = timedelta(seconds=policy.cadence_seconds)
        if ((window.baseline_start - clean_start) % cadence
                or (window.evaluation_start - clean_start) % cadence):
            raise AnalysisError(f"Trend intervals must align to the cleaning cadence for point {point_id}.")
        count = source.execute("""SELECT COUNT(*) FROM clean_samples WHERE run_id=? AND point_id=?""",
                               (run["run_id"], point_id)).fetchone()[0]
        if (count != row["clean_count"] or type(row["last_cursor"]) is not int or row["last_cursor"] < 0
                or type(row["stream_id"]) is not int or row["stream_id"] <= 0):
            raise AnalysisError(f"Inconsistent source metadata for point {point_id}.")
        total += count
        if total > MAX_EVENTS:
            raise AnalysisError(f"Source exceeds the {MAX_EVENTS}-sample run limit.")
        selected[point_id] = row
    return selected


def _samples(source, run, point_id, policy, last_cursor):
    rows = source.execute("""SELECT event_id,observed_at,value,unit FROM clean_samples
        WHERE run_id=? AND point_id=? ORDER BY observed_at""", (run["run_id"], point_id))
    start, before = _utc(run["start_at"]), _utc(run["before_at"])
    cadence = timedelta(seconds=policy.cadence_seconds)
    for row in rows:
        if type(row["event_id"]) is not int or not 0 < row["event_id"] <= last_cursor:
            raise AnalysisError(f"Clean sample is outside the source checkpoint for point {point_id}.")
        observed = _utc(row["observed_at"])
        if (not start <= observed < before or (observed - start) % cadence
                or not finite_number(row["value"]) or row["unit"] != policy.unit):
            raise AnalysisError(f"Invalid clean sample provenance for point {point_id}.")
        yield CleanSample(*row)


def _write_point(db, run_id, point_id, policy, source_point, result):
    counts = Counter(window.status for window in result.windows)
    status_counts = {status: counts[status] for status in STATUSES}
    if set(counts) - set(STATUSES):
        raise AnalysisError("Unexpected trend status.")
    first_alert = next((window.before for window in result.windows if window.status == "TREND_ALERT"), None)
    summary = TrendPointSummary(
        point_id, policy.unit, policy.cadence_seconds, source_point["stream_id"], source_point["last_cursor"],
        result.baseline_count, result.baseline_expected_count, result.baseline_coverage, result.baseline_mean,
        len(result.windows), status_counts, first_alert,
    )
    db.execute("INSERT INTO trend_points VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        run_id, point_id, policy.unit, policy.cadence_seconds, summary.source_stream_id, summary.last_cursor,
        summary.baseline_count, summary.baseline_expected_count, summary.baseline_coverage, summary.baseline_mean,
        summary.window_count, json.dumps(status_counts, sort_keys=True), first_alert,
    ))
    db.executemany("INSERT INTO trend_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        (run_id, point_id, w.start, w.before, w.observed_count, w.expected_count, w.coverage, w.mean,
         w.slope_per_hour, w.deviation, w.streak, w.status, w.reason) for w in result.windows
    ))
    return summary


def analyze_archive(clean_db, output, profile, *, cleaning_run_id=None):
    """Create one atomic analysis run from a read-only snapshot of a selected cleaning run."""
    source_path = Path(clean_db).resolve(strict=True)
    output_path = Path(output).resolve()
    if not source_path.is_file():
        raise AnalysisError("Cleaned source must be an existing database file.")
    if output_path == source_path or (output_path.exists() and output_path.samefile(source_path)):
        raise AnalysisError("Output database must be separate from the cleaned source.")
    window, policies = load_profile(profile)
    policy_json = _profile_json(window, policies)
    run_id = str(uuid4())
    clock = RunClock.start()
    started_at = clock.started_at
    summaries = []

    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
        source.execute("PRAGMA query_only = ON")
        source.row_factory = sqlite3.Row
        source.execute("BEGIN")
        clean_run = _select_cleaning_run(source, cleaning_run_id)
        selected = _source_points(source, clean_run, policies, window)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(output_path, timeout=10)) as destination:
            destination.execute("PRAGMA foreign_keys = ON")
            with destination:
                destination.execute("BEGIN IMMEDIATE")
                _prepare_output(destination)
                destination.execute("INSERT INTO analysis_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    run_id, str(source_path), clean_run["run_id"], clean_run["archive_path"],
                    clean_run["origin"], clean_run["node_id"], clean_run["device_id"],
                    window.baseline_start.isoformat(), window.baseline_before.isoformat(),
                    window.evaluation_start.isoformat(), window.evaluation_before.isoformat(),
                    policy_json, started_at, started_at,
                ))
                for point_id, point_policy in policies.items():
                    source_point = selected[point_id]
                    samples = _samples(source, clean_run, point_id, point_policy, source_point["last_cursor"])
                    result = analyze_point(samples, point_policy, window)
                    summaries.append(_write_point(destination, run_id, point_id, point_policy, source_point, result))
                destination.execute("UPDATE analysis_runs SET finished_at=? WHERE run_id=?",
                                    (clock.finished_at(), run_id))
    return AnalysisRun(run_id, clean_run["run_id"], tuple(summaries))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clean-db", required=True, type=Path, help="existing independent cleaned database")
    parser.add_argument("--output", required=True, type=Path, help="separate trend analysis database")
    parser.add_argument("--profile", required=True, type=Path, help="JSON trend policy")
    parser.add_argument("--run", help="cleaning run UUID; may be omitted when source contains only one run")
    args = parser.parse_args()
    try:
        report = analyze_archive(args.clean_db, args.output, args.profile, cleaning_run_id=args.run)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Trend analysis failed: {exc}\n")
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
