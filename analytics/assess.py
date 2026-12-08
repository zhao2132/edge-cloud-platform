"""Assess synchronized device health windows from a completed, independent trend run."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import timedelta
import json
import math
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from analytics.analyze import (
    APPLICATION_ID as TREND_APPLICATION_ID,
    SCHEMA_VERSION as TREND_SCHEMA_VERSION,
    MAX_WINDOWS,
    STATUSES as TREND_STATUSES,
)
from analytics.clean import MAX_POINTS, _decimal_id, _unique_keys, _utc
from analytics.cleaning import finite_number
from analytics.health import HealthPointEvidence, HealthPolicy, assess_window
from analytics.run_clock import RunClock
from analytics.trend import PointTrendPolicy, WindowPolicy


APPLICATION_ID = 0x4543484C
SCHEMA_VERSION = 1
STATUSES = ("HEALTHY", "WATCH", "WARNING", "HIGH_RISK", "INSUFFICIENT_DATA")


class AssessmentError(ValueError):
    """Invalid assessment inputs or inconsistent trend source provenance."""


@dataclass(frozen=True)
class HealthWindowSummary:
    window_start: str
    window_before: str
    score: float | None
    status: str
    reason: str
    alert_count: int
    watch_count: int


@dataclass(frozen=True)
class HealthRun:
    run_id: str
    trend_run_id: str
    cleaning_run_id: str
    window_count: int
    status_counts: dict[str, int]
    latest: HealthWindowSummary
    first_warning_before: str | None
    first_high_risk_before: str | None


def load_profile(path):
    """Load the strictly bounded, explicit assessment profile."""
    with Path(path).open(encoding="utf-8") as source:
        document = json.load(source, object_pairs_hook=_unique_keys)
    if not isinstance(document, dict) or set(document) != {
            "weights", "watch_penalty", "high_risk_alert_count"}:
        raise AssessmentError("Profile requires weights, watch_penalty and high_risk_alert_count.")
    weights = document["weights"]
    if not isinstance(weights, dict) or not 1 <= len(weights) <= MAX_POINTS:
        raise AssessmentError(f"Profile requires weights for 1 to {MAX_POINTS} points.")
    normalized = {}
    for point_id, weight in weights.items():
        point_id = _decimal_id(point_id)
        if point_id in normalized:
            raise AssessmentError(f"Duplicate point weight: {point_id}")
        normalized[point_id] = weight
    return HealthPolicy(normalized, document["watch_penalty"], document["high_risk_alert_count"])


def _profile_json(policy):
    return json.dumps({
        "weights": dict(policy.weights), "watch_penalty": policy.watch_penalty,
        "high_risk_alert_count": policy.high_risk_alert_count,
    }, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _select_trend_run(source, trend_run_id):
    if (source.execute("PRAGMA application_id").fetchone()[0] != TREND_APPLICATION_ID
            or source.execute("PRAGMA user_version").fetchone()[0] != TREND_SCHEMA_VERSION):
        raise AssessmentError("Source must be a supported independent trend analysis database.")
    if trend_run_id is not None:
        trend_run_id = str(UUID(str(trend_run_id)))
        selected = source.execute("SELECT * FROM analysis_runs WHERE run_id=?", (trend_run_id,)).fetchone()
        if selected is None:
            raise AssessmentError("Requested trend run does not exist.")
        return selected
    runs = source.execute("SELECT * FROM analysis_runs ORDER BY finished_at, run_id LIMIT 2").fetchall()
    if not runs:
        raise AssessmentError("Source contains no completed trend run.")
    if len(runs) > 1:
        raise AssessmentError("Source contains multiple trend runs. Select one explicitly with --run.")
    return runs[0]


def _source_policy(run):
    """Recover the complete expected window grid, even if every row at a time is absent."""
    fields = ("baseline_start", "baseline_before", "evaluation_start", "evaluation_before")
    try:
        document = json.loads(run["profile_json"], object_pairs_hook=_unique_keys)
        if not isinstance(document, dict) or set(document) != set(fields) | {
                "window_seconds", "step_seconds", "min_coverage_ratio", "points"}:
            raise ValueError
        window = WindowPolicy(*(_utc(document[field]) for field in fields), document["window_seconds"],
                              document["step_seconds"], document["min_coverage_ratio"])
        if any(_utc(run[field]) != getattr(window, field) for field in fields):
            raise ValueError
        points = document["points"]
        if not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS:
            raise ValueError
        policies = {}
        for point in points:
            if not isinstance(point, dict):
                raise ValueError
            point_id = _decimal_id(point["point_id"])
            if point_id != point["point_id"] or point_id in policies:
                raise ValueError
            policies[point_id] = PointTrendPolicy(**{key: value for key, value in point.items()
                                                      if key != "point_id"})
        if any(str(UUID(run[field])) != run[field] for field in ("run_id", "cleaning_run_id", "node_id")):
            raise ValueError
        if _decimal_id(run["device_id"]) != run["device_id"] or not all(
                isinstance(run[field], str) and run[field] for field in ("origin", "cleaning_path", "archive_path")):
            raise ValueError
        if _utc(run["finished_at"]) < _utc(run["started_at"]):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError, OverflowError) as exc:
        raise AssessmentError("Invalid trend run profile or identity metadata.") from exc
    duration = timedelta(seconds=window.window_seconds)
    step = timedelta(seconds=window.step_seconds)
    count = 1 + (window.evaluation_before - window.evaluation_start - duration) // step
    if not 1 <= count or count * len(policies) > MAX_WINDOWS:
        raise AssessmentError(f"Trend run exceeds the {MAX_WINDOWS}-window run limit.")
    return window, policies, count


def _coverage_matches(coverage, count, expected):
    return (type(count) is int and type(expected) is int and 0 <= count <= expected and expected > 0
            and finite_number(coverage) and 0 <= coverage <= 1
            and math.isclose(coverage, count / expected, rel_tol=1e-12, abs_tol=1e-12))


def _source_points(source, run, policy, window, policies, count):
    selected = {}
    for point_id in sorted(policy.weights):
        row = source.execute("SELECT * FROM trend_points WHERE run_id=? AND point_id=?",
                             (run["run_id"], point_id)).fetchone()
        point_policy = policies.get(point_id)
        if row is None or point_policy is None:
            raise AssessmentError(f"Required point is not defined in the selected trend run: {point_id}")
        cadence = timedelta(seconds=point_policy.cadence_seconds)
        duration = timedelta(seconds=window.window_seconds)
        step = timedelta(seconds=window.step_seconds)
        baseline = window.baseline_before - window.baseline_start
        if (baseline % cadence or duration % cadence or step % cadence
                or (window.evaluation_start - window.baseline_start) % cadence
                or min(baseline // cadence, duration // cadence) < 2):
            raise AssessmentError(f"Trend window and baseline must align to the cadence of point {point_id}.")
        if (row["unit"] != point_policy.unit or row["cadence_seconds"] != point_policy.cadence_seconds
                or type(row["source_stream_id"]) is not int or row["source_stream_id"] <= 0
                or type(row["last_cursor"]) is not int or row["last_cursor"] < 0
                or row["window_count"] != count or row["baseline_expected_count"] != baseline // cadence
                or not _coverage_matches(row["baseline_coverage"], row["baseline_count"],
                                         row["baseline_expected_count"])
                or (row["baseline_mean"] is not None and not finite_number(row["baseline_mean"]))):
            raise AssessmentError(f"Inconsistent trend point metadata for point {point_id}.")
        selected[point_id] = row
    return selected


def _window_index(row, window, count):
    start, before = _utc(row["window_start"]), _utc(row["window_before"])
    duration = timedelta(seconds=window.window_seconds)
    step = timedelta(seconds=window.step_seconds)
    offset = start - window.evaluation_start
    index, remainder = divmod(offset, step)
    if not 0 <= index < count or remainder or before - start != duration:
        raise AssessmentError("Trend result does not match the selected run's window grid.")
    return index


def _source_evidence(source, run, selected, window, count):
    """Index required sensor evidence by window without combining distinct runs or devices."""
    result = {}
    for point_id, point in selected.items():
        rows = source.execute("SELECT * FROM trend_results WHERE run_id=? AND point_id=?",
                              (run["run_id"], point_id))
        expected = window.window_seconds // point["cadence_seconds"]
        by_index = {}
        for row in rows:
            index = _window_index(row, window, count)
            if index in by_index:
                # Different ISO strings can refer to the same absolute instant.
                raise AssessmentError(f"Duplicate trend window for point {point_id}.")
            if (row["expected_count"] != expected
                    or not _coverage_matches(row["coverage"], row["observed_count"], row["expected_count"])
                    or type(row["streak"]) is not int or not 0 <= row["streak"] <= index + 1
                    or row["status"] not in TREND_STATUSES
                    or not isinstance(row["reason"], str) or not row["reason"]
                    or any(row[field] is not None and not finite_number(row[field])
                           for field in ("mean", "slope_per_hour", "deviation"))):
                raise AssessmentError(f"Invalid trend evidence for point {point_id}.")
            status, reason = row["status"], row["reason"]
            if status != "INSUFFICIENT_DATA":
                # Loss of baseline, coverage or metrics can never contribute a healthy score.
                # Keep the original source status/reason in the output for diagnosis.
                if (point["baseline_count"] < 2 or point["baseline_coverage"] < window.min_coverage_ratio
                        or point["baseline_mean"] is None):
                    status, reason = "INSUFFICIENT_DATA", "source_baseline_below_threshold"
                elif row["observed_count"] < 2 or row["coverage"] < window.min_coverage_ratio:
                    status, reason = "INSUFFICIENT_DATA", "source_window_below_threshold"
                elif any(row[field] is None for field in ("mean", "slope_per_hour", "deviation")):
                    status, reason = "INSUFFICIENT_DATA", "source_metrics_missing"
            evidence = HealthPointEvidence(point_id, status, row["coverage"], row["mean"],
                                           row["slope_per_hour"], row["deviation"], reason)
            by_index[index] = (row, evidence)
        result[point_id] = by_index
    return result


def _prepare_output(db):
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if app == APPLICATION_ID and version == SCHEMA_VERSION:
        return
    tables = db.execute("SELECT name FROM sqlite_master WHERE substr(name,1,7) != 'sqlite_'").fetchone()
    if app or version or tables:
        raise AssessmentError("Output must be a new file or an existing health assessment database.")
    db.execute("""CREATE TABLE health_runs (
        run_id TEXT PRIMARY KEY, trend_path TEXT NOT NULL, trend_run_id TEXT NOT NULL,
        cleaning_path TEXT NOT NULL, cleaning_run_id TEXT NOT NULL, archive_path TEXT NOT NULL,
        origin TEXT NOT NULL, node_id TEXT NOT NULL, device_id TEXT NOT NULL,
        source_profile_json TEXT NOT NULL, profile_json TEXT NOT NULL,
        evaluation_start TEXT NOT NULL, evaluation_before TEXT NOT NULL,
        window_seconds INTEGER NOT NULL, step_seconds INTEGER NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE health_points (
        run_id TEXT NOT NULL REFERENCES health_runs(run_id), point_id TEXT NOT NULL,
        unit TEXT NOT NULL, cadence_seconds INTEGER NOT NULL, weight REAL NOT NULL,
        source_stream_id INTEGER NOT NULL, last_cursor INTEGER NOT NULL,
        baseline_count INTEGER NOT NULL, baseline_expected_count INTEGER NOT NULL,
        baseline_coverage REAL NOT NULL, baseline_mean REAL,
        PRIMARY KEY(run_id,point_id)
    )""")
    db.execute("""CREATE TABLE health_windows (
        run_id TEXT NOT NULL REFERENCES health_runs(run_id), window_start TEXT NOT NULL,
        window_before TEXT NOT NULL, score REAL CHECK(score BETWEEN 0 AND 100),
        status TEXT NOT NULL CHECK(status IN ('HEALTHY','WATCH','WARNING','HIGH_RISK','INSUFFICIENT_DATA')),
        reason TEXT NOT NULL, alert_count INTEGER NOT NULL, watch_count INTEGER NOT NULL,
        CHECK((status = 'INSUFFICIENT_DATA') = (score IS NULL)), PRIMARY KEY(run_id,window_before)
    )""")
    db.execute("""CREATE TABLE health_evidence (
        run_id TEXT NOT NULL, window_before TEXT NOT NULL, point_id TEXT NOT NULL,
        present INTEGER NOT NULL CHECK(present IN (0,1)),
        observed_count INTEGER, expected_count INTEGER, coverage REAL, mean REAL,
        slope_per_hour REAL, deviation REAL, streak INTEGER,
        trend_status TEXT, trend_reason TEXT, status TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(run_id,window_before,point_id),
        FOREIGN KEY(run_id,window_before) REFERENCES health_windows(run_id,window_before),
        FOREIGN KEY(run_id,point_id) REFERENCES health_points(run_id,point_id)
    )""")
    db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _write_window(db, run_id, start, before, selected, rows, policy):
    assessment = assess_window({point_id: value[1] for point_id, value in rows.items()}, policy)
    summary = HealthWindowSummary(start, before, assessment.score, assessment.status, assessment.reason,
                                  assessment.alert_count, assessment.watch_count)
    db.execute("INSERT INTO health_windows VALUES (?,?,?,?,?,?,?,?)", (run_id, *asdict(summary).values()))
    for point_id in selected:
        if point_id not in rows:
            # Explicitly record the missing input; do not create measured values.
            attributes = (0, *([None] * 9), "INSUFFICIENT_DATA", "missing_trend_window")
        else:
            row, evidence = rows[point_id]
            attributes = (1, *(row[field] for field in ("observed_count", "expected_count", "coverage", "mean",
                                                        "slope_per_hour", "deviation", "streak", "status", "reason")),
                          evidence.status, evidence.reason)
        db.execute("INSERT INTO health_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (run_id, before, point_id, *attributes))
    return summary


def assess_archive(trend_db, output, profile, *, trend_run_id=None):
    """Persist one independent, atomic assessment of a read-only trend snapshot."""
    source_path = Path(trend_db).resolve(strict=True)
    output_path = Path(output).resolve()
    if not source_path.is_file():
        raise AssessmentError("Trend source must be an existing database file.")
    if output_path == source_path or (output_path.exists() and output_path.samefile(source_path)):
        raise AssessmentError("Output database must be separate from the trend source.")
    policy = load_profile(profile)
    profile_json = _profile_json(policy)
    run_id = str(uuid4())
    clock = RunClock.start()
    started_at = clock.started_at
    status_counts = Counter()
    first_warning = first_high_risk = None

    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
        source.execute("PRAGMA query_only = ON")
        source.row_factory = sqlite3.Row
        source.execute("BEGIN")
        trend_run = _select_trend_run(source, trend_run_id)
        window, points, count = _source_policy(trend_run)
        selected = _source_points(source, trend_run, policy, window, points, count)
        evidence = _source_evidence(source, trend_run, selected, window, count)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(output_path, timeout=10)) as destination:
            destination.execute("PRAGMA foreign_keys = ON")
            with destination:
                destination.execute("BEGIN IMMEDIATE")
                _prepare_output(destination)
                destination.execute("INSERT INTO health_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    run_id, str(source_path), trend_run["run_id"], trend_run["cleaning_path"],
                    trend_run["cleaning_run_id"], trend_run["archive_path"], trend_run["origin"],
                    trend_run["node_id"], trend_run["device_id"], trend_run["profile_json"], profile_json,
                    window.evaluation_start.isoformat(), window.evaluation_before.isoformat(),
                    window.window_seconds, window.step_seconds, started_at, started_at,
                ))
                destination.executemany("INSERT INTO health_points VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                    (run_id, point_id, point["unit"], point["cadence_seconds"], policy.weights[point_id],
                     point["source_stream_id"], point["last_cursor"], point["baseline_count"],
                     point["baseline_expected_count"], point["baseline_coverage"], point["baseline_mean"])
                    for point_id, point in selected.items()
                ))
                for index in range(count):
                    start = window.evaluation_start + timedelta(seconds=index * window.step_seconds)
                    before = start + timedelta(seconds=window.window_seconds)
                    rows = {point_id: values[index] for point_id, values in evidence.items() if index in values}
                    latest = _write_window(destination, run_id, start.isoformat(timespec="microseconds"),
                                           before.isoformat(timespec="microseconds"), selected, rows, policy)
                    status_counts[latest.status] += 1
                    if latest.status in ("WARNING", "HIGH_RISK") and first_warning is None:
                        first_warning = latest.window_before
                    if latest.status == "HIGH_RISK" and first_high_risk is None:
                        first_high_risk = latest.window_before
                destination.execute("UPDATE health_runs SET finished_at=? WHERE run_id=?",
                                    (clock.finished_at(), run_id))
    return HealthRun(run_id, trend_run["run_id"], trend_run["cleaning_run_id"], count,
                     {status: status_counts[status] for status in STATUSES}, latest, first_warning, first_high_risk)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trend-db", required=True, type=Path, help="existing independent trend database")
    parser.add_argument("--output", required=True, type=Path, help="separate health assessment database")
    parser.add_argument("--profile", required=True, type=Path, help="JSON health assessment policy")
    parser.add_argument("--run", help="trend run UUID; may be omitted when source contains only one run")
    args = parser.parse_args()
    try:
        report = assess_archive(args.trend_db, args.output, args.profile, trend_run_id=args.run)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Health assessment failed: {exc}\n")
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
