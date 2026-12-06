"""Read a single equipment-health assessment and its optional cleaning diagnostics."""

from contextlib import closing, contextmanager
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from uuid import UUID

from analytics import assess, clean
from analytics.cleaning import finite_number
from analytics.health import POINT_STATUSES


# The health writer bounds an analysis run; these limits also bound a single
# interactive chart and its JSON response in the browser.
MAX_CHART_WINDOWS = 10_000
MAX_EVIDENCE_ROWS = 50_000
GAP_PREVIEW_LIMIT = 100


@contextmanager
def _snapshot(path, application_id, version, name):
    uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("BEGIN")
        if (db.execute("PRAGMA application_id").fetchone()[0] != application_id
                or db.execute("PRAGMA user_version").fetchone()[0] != version):
            raise ValueError(f"Expected a supported {name} database.")
        yield db


def _select_run(db, run_id):
    if run_id is None:
        rows = db.execute("SELECT run_id FROM health_runs LIMIT 2").fetchall()
        if not rows:
            raise ValueError("No health assessments in the selected database.")
        if len(rows) > 1:
            raise ValueError("Multiple health assessments found. Select one with --run.")
        run_id = rows[0]["run_id"]
    run_id = str(UUID(str(run_id)))
    row = db.execute("""SELECT run_id, trend_run_id, cleaning_run_id, origin, node_id, device_id,
                               evaluation_start, evaluation_before, window_seconds, step_seconds
                        FROM health_runs WHERE run_id=?""", (run_id,)).fetchone()
    if row is None:
        raise ValueError("Selected health assessment does not exist.")
    return row


def _evidence(row, expected):
    item = dict(row)
    present = item["present"]
    metrics = ("mean", "slope_per_hour", "deviation")
    fields = ("observed_count", "expected_count", "coverage", *metrics)
    if (present not in (0, 1) or item["status"] not in POINT_STATUSES
            or not isinstance(item["reason"], str) or not item["reason"].strip()):
        raise ValueError("Invalid point evidence.")
    if not present:
        if item["status"] != "INSUFFICIENT_DATA" or any(item[field] is not None for field in fields):
            raise ValueError("Missing point evidence must have no measured values.")
    elif (item["expected_count"] != expected
          or not assess._coverage_matches(item["coverage"], item["observed_count"], item["expected_count"])
          or any(item[field] is not None and not finite_number(item[field]) for field in metrics)
          or (item["status"] != "INSUFFICIENT_DATA" and (
              item["observed_count"] < 2 or any(item[field] is None for field in metrics)))):
        raise ValueError("Invalid point evidence measurements or coverage.")
    item["present"] = bool(present)
    return item


def _validate_window(window):
    statuses = [item["status"] for item in window["evidence"]]
    status = window["status"]
    score = window["score"]
    alerts, watch = statuses.count("TREND_ALERT"), statuses.count("WATCH")
    insufficient = "INSUFFICIENT_DATA" in statuses
    if insufficient:
        possible = ("INSUFFICIENT_DATA",)
    elif alerts:
        possible = ("WARNING", "HIGH_RISK")
    elif watch:
        possible = ("WATCH",)
    else:
        possible = ("HEALTHY",)
    if (window["alert_count"] != alerts or window["watch_count"] != watch
            or status not in possible
            or not isinstance(window["reason"], str) or not window["reason"].strip()
            or (score is None) != insufficient
            or (score is not None and (not finite_number(score) or not 0 <= score <= 100))):
        raise ValueError("Health summary does not match its point evidence.")


def _windows(db, run, points):
    start = clean._utc(run["evaluation_start"])
    seconds, stride = run["window_seconds"], run["step_seconds"]
    if any(type(value) is not int or value <= 0 for value in (seconds, stride)):
        raise ValueError("Invalid assessment time grid.")
    try:
        duration, step = timedelta(seconds=seconds), timedelta(seconds=stride)
    except OverflowError as exc:
        raise ValueError("Invalid assessment time grid.") from exc
    expected_counts = {}
    for point in points:
        cadence = point["cadence_seconds"]
        if type(cadence) is not int or cadence <= 0 or seconds % cadence:
            raise ValueError("Invalid assessment point cadence.")
        expected_counts[point["point_id"]] = seconds // cadence
    count = 1 + (clean._utc(run["evaluation_before"]) - start - duration) // step
    if count < 1:
        raise ValueError("Assessment has no complete observation windows.")
    if count > MAX_CHART_WINDOWS or count * len(expected_counts) > MAX_EVIDENCE_ROWS:
        raise ValueError("Assessment exceeds the dashboard snapshot limit. Select a shorter analysis interval.")

    windows = {}
    for index, row in enumerate(db.execute("""SELECT window_start AS start, window_before AS before,
            score, status, reason, alert_count, watch_count FROM health_windows
            WHERE run_id=? ORDER BY window_before""", (run["run_id"],))):
        expected_start = start + index * step
        if (index >= count or clean._utc(row["start"]) != expected_start
                or clean._utc(row["before"]) != expected_start + duration):
            raise ValueError("Health windows do not match the assessment time grid.")
        windows[row["before"]] = dict(row, evidence=[])
    if len(windows) != count:
        raise ValueError("Health windows do not match the assessment time grid.")

    for row in db.execute("""SELECT window_before, point_id, present, status, reason, mean,
            slope_per_hour, deviation, observed_count, expected_count, coverage FROM health_evidence
            WHERE run_id=? ORDER BY window_before, point_id""", (run["run_id"],)):
        window = windows.get(row["window_before"])
        expected = expected_counts.get(row["point_id"])
        if window is None or expected is None:
            raise ValueError("Evidence refers to an unknown health window or point.")
        item = _evidence(row, expected)
        del item["window_before"]
        window["evidence"].append(item)
    # Missing trend data still has an explicit present=false assessment row.
    for window in windows.values():
        if (len(window["evidence"]) != len(expected_counts)
                or {item["point_id"] for item in window["evidence"]} != expected_counts.keys()):
            raise ValueError("Assessment is missing a required point evidence row.")
        _validate_window(window)
    return list(windows.values())


def _quality(path, run, points):
    with _snapshot(path, clean.APPLICATION_ID, clean.SCHEMA_VERSION, "cleaning") as db:
        cleaning_id = run["cleaning_run_id"]
        source = db.execute("""SELECT origin, node_id, device_id, start_at, before_at
                               FROM cleaning_runs WHERE run_id=?""",
                            (cleaning_id,)).fetchone()
        if source is None or any(source[field] != run[field] for field in ("origin", "node_id", "device_id")):
            raise ValueError("Cleaning database does not match the assessment source.")
        cleaning_start, cleaning_before = clean._utc(source["start_at"]), clean._utc(source["before_at"])

        summaries = []
        for point in points:
            key = (cleaning_id, point["point_id"])
            row = db.execute("""SELECT point_id, stream_id, last_cursor, raw_count, expected_count,
                    clean_count, missing_count, reason_counts_json FROM cleaned_points
                    WHERE run_id=? AND point_id=?""", key).fetchone()
            if (row is None or row["stream_id"] != point["source_stream_id"]
                    or row["last_cursor"] != point["last_cursor"]):
                raise ValueError("Cleaning point does not match the assessment stream and checkpoint.")
            summary = {field: row[field] for field in
                       ("point_id", "raw_count", "expected_count", "clean_count", "missing_count")}
            if (any(type(row[field]) is not int or row[field] < 0 for field in
                    ("raw_count", "expected_count", "clean_count", "missing_count"))
                    or row["clean_count"] > row["raw_count"]
                    or row["clean_count"] + row["missing_count"] > row["expected_count"]):
                raise ValueError("Invalid cleaning diagnostic counts.")
            reasons = json.loads(row["reason_counts_json"])
            if not isinstance(reasons, dict) or any(type(n) is not int or n < 0 for n in reasons.values()):
                raise ValueError("Invalid cleaning diagnostic counts.")
            summary["reason_counts"] = reasons
            gap_count, missing = db.execute("""SELECT count(*), coalesce(sum(slot_count),0)
                    FROM missing_gaps WHERE run_id=? AND point_id=?""", key).fetchone()
            if missing != row["missing_count"]:
                raise ValueError("Missing gap records do not match the cleaning summary.")
            summary["gap_count"] = gap_count
            summary["gaps"] = [dict(gap) for gap in db.execute("""SELECT start_at AS start,
                    before_at AS before, slot_count AS count FROM missing_gaps
                    WHERE run_id=? AND point_id=? ORDER BY start_at LIMIT ?""", (*key, GAP_PREVIEW_LIMIT))]
            previous = cleaning_start
            cadence = timedelta(seconds=point["cadence_seconds"])
            for gap in summary["gaps"]:
                start, before = clean._utc(gap["start"]), clean._utc(gap["before"])
                if (not previous <= start < before <= cleaning_before
                        or type(gap["count"]) is not int or gap["count"] <= 0
                        or (start - cleaning_start) % cadence
                        or -((start - before) // cadence) != gap["count"]):
                    raise ValueError("Invalid cleaning gap interval.")
                previous = before
            summaries.append(summary)
        return summaries


def build_report(health_db, *, run_id=None, clean_db=None):
    """Return one frozen report. Only open files explicitly selected by the caller."""
    with _snapshot(health_db, assess.APPLICATION_ID, assess.SCHEMA_VERSION, "health") as db:
        run = _select_run(db, run_id)
        points = db.execute("""SELECT point_id, unit, weight, cadence_seconds, source_stream_id, last_cursor
                FROM health_points WHERE run_id=? ORDER BY point_id LIMIT ?""",
                            (run["run_id"], clean.MAX_POINTS + 1)).fetchall()
        if not 1 <= len(points) <= clean.MAX_POINTS:
            raise ValueError("Invalid number of assessment points.")
        if any(not finite_number(point["weight"]) or point["weight"] <= 0
               or not isinstance(point["unit"], str) for point in points):
            raise ValueError("Invalid assessment point metadata.")
        report = {key: run[key] for key in ("run_id", "trend_run_id", "cleaning_run_id", "node_id",
                                             "device_id", "window_seconds", "step_seconds")}
        report["points"] = [{key: point[key] for key in ("point_id", "unit", "weight")} for point in points]
        report["windows"] = _windows(db, run, points)
    report["quality"] = None if clean_db is None else _quality(clean_db, run, points)
    return report
