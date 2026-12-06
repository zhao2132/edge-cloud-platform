from contextlib import closing
import json
import sqlite3
from uuid import uuid4

import pytest

from analytics import assess, clean, maintenance_report


START = "2026-01-01T04:00:00.000000+00:00"
BEFORE = "2026-01-01T04:05:00.000000+00:00"


@pytest.fixture
def databases(tmp_path):
    health_db = tmp_path / "health with #.sqlite3"
    clean_db = tmp_path / "clean.sqlite3"
    run, trend, cleaning, node = [str(uuid4()) for _ in range(4)]
    origin = "http://example.test:18000"
    with closing(sqlite3.connect(health_db)) as db, db:
        assess._prepare_output(db)
        db.execute("INSERT INTO health_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (run, "/internal/trend", trend, "/internal/clean", cleaning, "/internal/raw",
                    origin, node, "101", "{}", "{}", START, BEFORE, 300, 300, START, BEFORE))
        for stream, point, unit in [(1, "1001", "°C"), (2, "1002", "mm/s")]:
            db.execute("INSERT INTO health_points VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (run, point, unit, 60, 0.5, stream, 42, 20, 20, 1.0, 5.0))
        db.execute("INSERT INTO health_windows VALUES (?,?,?,?,?,?,?,?)", (
            run, START, BEFORE, None, "INSUFFICIENT_DATA", "missing_required_points", 1, 0))
        db.execute("INSERT INTO health_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            run, BEFORE, "1001", 1, 5, 5, 1.0, 75.0, 2.5, 3.0, 3,
            "TREND_ALERT", "sustained_trend", "TREND_ALERT", "sustained_trend"))
        db.execute("INSERT INTO health_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            run, BEFORE, "1002", 0, *([None] * 9), "INSUFFICIENT_DATA", "missing_trend_window"))
    with closing(sqlite3.connect(clean_db)) as db, db:
        clean._prepare_output(db)
        db.execute("INSERT INTO cleaning_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (cleaning, "/internal/raw", origin, node, "101", START, BEFORE, "{}", START, BEFORE))
        for stream, point, missing in [(1, "1001", 0), (2, "1002", 5)]:
            db.execute("INSERT INTO cleaned_points VALUES (?,?,?,?,?,?,?,?,?,?)", (
                cleaning, point, stream, 42, 5 - missing, 5, 5 - missing, 0, missing, "{}"))
        db.execute("INSERT INTO missing_gaps VALUES (?,?,?,?,?)", (cleaning, "1002", START, BEFORE, 5))
    return health_db, clean_db, run


def test_report_tracks_quality_and_preserves_unknown_values(databases, monkeypatch):
    health, cleaned, run = databases
    original = [file.read_bytes() for file in (health, cleaned)]
    report = maintenance_report.build_report(health, clean_db=cleaned)
    assert report["run_id"] == run
    encoded = json.dumps(report, allow_nan=False)
    assert "/internal" not in encoded and "example.test" not in encoded
    assert report["points"] == [{"point_id": "1001", "unit": "°C", "weight": 0.5},
                                {"point_id": "1002", "unit": "mm/s", "weight": 0.5}]
    window, = report["windows"]
    assert (window["start"], window["before"], window["score"], window["alert_count"]) == (START, BEFORE, None, 1)
    first, second = window["evidence"]
    assert first["present"] is True and first["observed_count"] == 5 and first["mean"] == 75.0
    assert second["present"] is False and second["mean"] is None and second["coverage"] is None
    assert report["quality"][1] == {
        "point_id": "1002", "raw_count": 0, "expected_count": 5, "clean_count": 0,
        "missing_count": 5, "reason_counts": {}, "gap_count": 1,
        "gaps": [{"start": START, "before": BEFORE, "count": 5}],
    }
    monkeypatch.setattr(maintenance_report, "GAP_PREVIEW_LIMIT", 0)
    truncated = maintenance_report.build_report(health, run_id=run, clean_db=cleaned)["quality"][1]
    assert truncated["gap_count"] == 1 and truncated["missing_count"] == 5 and truncated["gaps"] == []
    assert maintenance_report.build_report(health)["quality"] is None
    assert original == [file.read_bytes() for file in (health, cleaned)]


@pytest.mark.parametrize("mutation", [
    "UPDATE cleaning_runs SET node_id='different'",
    "UPDATE cleaning_runs SET origin='http://another.test'",
    "UPDATE cleaning_runs SET device_id='202'",
    "UPDATE cleaning_runs SET run_id='different'",
    "UPDATE cleaned_points SET last_cursor=43 WHERE point_id='1001'",
    "UPDATE cleaned_points SET stream_id=9 WHERE point_id='1001'",
    "DELETE FROM missing_gaps",
])
def test_different_or_inconsistent_cleaning_source_rejected(databases, mutation):
    health, cleaned, _ = databases
    with closing(sqlite3.connect(cleaned)) as db, db:
        db.execute(mutation)
    with pytest.raises(ValueError, match="match"):
        maintenance_report.build_report(health, clean_db=cleaned)


def test_report_requires_unambiguous_assessment(databases):
    health, _, run = databases
    with closing(sqlite3.connect(health)) as db, db:
        row = db.execute("SELECT * FROM health_runs").fetchone()
        db.execute("INSERT INTO health_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (str(uuid4()), *row[1:]))
    with pytest.raises(ValueError, match="--run"):
        maintenance_report.build_report(health)
    with pytest.raises(ValueError, match="does not exist"):
        maintenance_report.build_report(health, run_id=str(uuid4()))
    assert maintenance_report.build_report(health, run_id=run)["windows"][0]["alert_count"] == 1


def test_missing_or_wrong_files_and_partial_windows(databases, tmp_path, monkeypatch):
    health, cleaned, _ = databases
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        maintenance_report.build_report(missing)
    assert not missing.exists()
    with pytest.raises(ValueError, match="health database"):
        maintenance_report.build_report(cleaned)
    with monkeypatch.context() as patch:
        patch.setattr(maintenance_report, "MAX_EVIDENCE_ROWS", 1)
        with pytest.raises(ValueError, match="snapshot limit"):
            maintenance_report.build_report(health)
    with closing(sqlite3.connect(health)) as db, db:
        db.execute("DELETE FROM health_evidence WHERE present=0")
    with pytest.raises(ValueError, match="missing a required"):
        maintenance_report.build_report(health)
    with closing(sqlite3.connect(health)) as db, db:
        db.execute("DELETE FROM health_windows")
    with pytest.raises(ValueError, match="time grid"):
        maintenance_report.build_report(health)


@pytest.mark.parametrize(("mutation", "message"), [
    ("UPDATE health_evidence SET coverage=0.25 WHERE present=1", "measurements or coverage"),
    ("UPDATE health_evidence SET expected_count=10, observed_count=10 WHERE present=1",
     "measurements or coverage"),
    ("UPDATE health_evidence SET mean=NULL WHERE present=1", "measurements or coverage"),
    ("UPDATE health_evidence SET mean=1e309 WHERE present=1", "measurements or coverage"),
    ("UPDATE health_evidence SET status='UNKNOWN' WHERE present=1", "Invalid point evidence"),
    ("UPDATE health_evidence SET mean=0 WHERE present=0", "no measured values"),
    ("UPDATE health_windows SET alert_count=0", "does not match"),
    ("UPDATE health_windows SET status='HEALTHY', score=100", "does not match"),
    ("UPDATE health_points SET weight=0", "point metadata"),
])
def test_inconsistent_health_data_rejected(databases, mutation, message):
    health, _, _ = databases
    with closing(sqlite3.connect(health)) as db, db:
        db.execute(mutation)
    with pytest.raises(ValueError, match=message):
        maintenance_report.build_report(health)


@pytest.mark.parametrize(("mutation", "message"), [
    ("UPDATE cleaned_points SET clean_count=-1", "diagnostic counts"),
    ("UPDATE cleaned_points SET clean_count=6 WHERE point_id='1001'", "diagnostic counts"),
    ("UPDATE missing_gaps SET start_at='2026-01-01T04:01:00.000000+00:00'",
     "gap interval"),
])
def test_inconsistent_quality_data_rejected(databases, mutation, message):
    health, cleaned, _ = databases
    with closing(sqlite3.connect(cleaned)) as db, db:
        db.execute(mutation)
    with pytest.raises(ValueError, match=message):
        maintenance_report.build_report(health, clean_db=cleaned)
