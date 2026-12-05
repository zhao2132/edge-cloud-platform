from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
from uuid import uuid4

import pytest

from analytics import analyze, clean
from analytics.archive import open_archive


NODE = str(uuid4())
ORIGIN = "http://127.0.0.1:18000"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def timestamp(minute):
    return (START + timedelta(minutes=minute)).isoformat()


def add_stream(db, point_id, rows):
    cursor = db.execute("""INSERT INTO archive_streams(origin,node_id,device_id,point_id,last_cursor)
        VALUES(?,?,?,?,?)""", (ORIGIN, NODE, "101", point_id, max((r[0] for r in rows), default=0)))
    stream = cursor.lastrowid
    for event_id, minute, value in rows:
        observed = timestamp(minute)
        event = {
            "event_id": str(event_id), "type": "telemetry", "spec_version": "1.0",
            "node_id": NODE, "device_id": "101", "point_id": point_id, "name": "test measurement",
            "unit": "mm/s", "value": value, "quality": "NORMAL",
            "observed_at": observed, "received_at": timestamp(0),
        }
        db.execute("INSERT INTO archive_events VALUES(?,?,?,?)",
                   (stream, event_id, observed, json.dumps(event)))
    return stream


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def inputs(tmp_path):
    raw = tmp_path / "raw.sqlite3"
    clean_db = tmp_path / "clean.sqlite3"
    output = tmp_path / "trend.sqlite3"
    clean_profile = write_json(tmp_path / "clean-profile.json", {
        "start": timestamp(0), "before": timestamp(120),
        "points": [{"point_id": p, "unit": "mm/s", "minimum": 0, "maximum": 100,
                    "cadence_seconds": 60} for p in ("1001", "1002", "1003")],
    })
    trend_profile = write_json(tmp_path / "trend-profile.json", {
        "baseline_start": timestamp(0), "baseline_before": timestamp(30),
        "evaluation_start": timestamp(30), "evaluation_before": timestamp(120),
        "window_seconds": 600, "step_seconds": 300, "min_coverage_ratio": 0.8,
        "points": [{"point_id": p, "unit": "mm/s", "cadence_seconds": 60, "direction": d,
                    "min_slope_per_hour": 1, "min_deviation": 0.2,
                    "consecutive_windows": 2}
                   for p, d in (("1001", "increase"), ("1002", "decrease"), ("1003", "increase"))],
    })
    with closing(open_archive(raw)) as db, db:
        add_stream(db, "1001", [(i + 1, i, 10 + max(i - 30, 0) / 10) for i in range(120)])
        add_stream(db, "1002", [(121 + i, i, 20 - max(i - 30, 0) / 10) for i in range(120)])
        add_stream(db, "1003", [])
    run = clean.clean_archive(raw, clean_db, NODE, clean_profile)
    return raw, clean_db, output, clean_profile, trend_profile, run


def test_analyze_clean_run_persists_evidence_and_immutable_reruns(inputs):
    raw, clean_db, output, _, profile, run = inputs
    raw_before, clean_before = raw.read_bytes(), clean_db.read_bytes()
    first = analyze.analyze_archive(clean_db, output, profile)
    second = analyze.analyze_archive(clean_db, output, profile)
    assert first.run_id != second.run_id
    assert first.cleaning_run_id == second.cleaning_run_id == run.run_id
    assert first.points == second.points
    assert raw.read_bytes() == raw_before and clean_db.read_bytes() == clean_before

    rising, falling, empty = first.points
    assert rising.baseline_count == rising.baseline_expected_count == 30
    assert rising.baseline_coverage == 1.0
    assert rising.baseline_mean == pytest.approx(10.0)
    assert falling.baseline_mean == pytest.approx(20.0)
    for point in (rising, falling):
        assert point.window_count == 17
        assert point.status_counts == {"NORMAL": 0, "WATCH": 1, "TREND_ALERT": 16, "INSUFFICIENT_DATA": 0}
        assert datetime.fromisoformat(point.first_alert_before) == START + timedelta(minutes=45)
    assert empty.baseline_mean is None
    assert empty.status_counts["INSUFFICIENT_DATA"] == 17
    assert empty.first_alert_before is None

    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT count(*) FROM analysis_runs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM trend_points").fetchone() == (6,)
        assert db.execute("SELECT count(*) FROM trend_results").fetchone() == (102,)
        provenance = db.execute("""SELECT cleaning_run_id,origin,node_id,device_id,profile_json
            FROM analysis_runs WHERE run_id=?""", (first.run_id,)).fetchone()
        assert provenance[:4] == (run.run_id, ORIGIN, NODE, "101")
        assert json.loads(provenance[4])["points"][1]["direction"] == "decrease"
        rows = db.execute("""SELECT window_start,window_before,observed_count,expected_count,coverage,
            mean,slope_per_hour,deviation,streak,status,reason FROM trend_results
            WHERE run_id=? AND point_id='1002' ORDER BY window_before""", (first.run_id,)).fetchall()
        assert datetime.fromisoformat(rows[0][0]) == START + timedelta(minutes=30)
        assert datetime.fromisoformat(rows[-1][1]) == START + timedelta(minutes=120)
        assert rows[0][2:5] == (10, 10, 1.0)
        assert rows[0][5:8] == pytest.approx((19.55, -6.0, -0.45))
        assert rows[0][8:] == (1, "WATCH", "trend_building")
        assert rows[1][9:] == ("TREND_ALERT", "sustained_trend")
        assert db.execute("""SELECT mean,slope_per_hour,deviation,status FROM trend_results
            WHERE run_id=? AND point_id='1003' LIMIT 1""",
                          (first.run_id,)).fetchone() == (None, None, None, "INSUFFICIENT_DATA")


def test_multiple_clean_runs_require_explicit_selection(inputs):
    raw, clean_db, output, clean_profile, trend_profile, first = inputs
    clean.clean_archive(raw, clean_db, NODE, clean_profile)
    with pytest.raises(analyze.AnalysisError, match="multiple cleaning runs"):
        analyze.analyze_archive(clean_db, output, trend_profile)
    assert not output.exists()
    selected = analyze.analyze_archive(clean_db, output, trend_profile, cleaning_run_id=first.run_id)
    assert selected.cleaning_run_id == first.run_id


def test_invalid_source_profile_and_output_do_not_mutate_databases(inputs, tmp_path):
    raw, clean_db, output, _, trend_profile, _ = inputs
    alias = tmp_path / "clean-alias.sqlite3"
    os.link(clean_db, alias)
    before = clean_db.read_bytes()
    for target in (clean_db, alias):
        with pytest.raises(analyze.AnalysisError, match="separate"):
            analyze.analyze_archive(clean_db, target, trend_profile)
    with pytest.raises(analyze.AnalysisError, match="cleaner database"):
        analyze.analyze_archive(raw, output, trend_profile)
    assert not output.exists()

    document = json.loads(trend_profile.read_text(encoding="utf-8"))
    cases = [
        ("unit/cadence", {"points": [{**document["points"][0], "unit": "°C"}]}),
        ("cleaning run's interval", {"evaluation_before": timestamp(121)}),
        ("align", {"baseline_start": "2026-01-01T00:00:30+00:00"}),
        ("Duplicate point", {"points": [document["points"][0], {**document["points"][0], "point_id": "01001"}]}),
    ]
    for pattern, override in cases:
        write_json(trend_profile, document | override)
        with pytest.raises(ValueError, match=pattern):
            analyze.analyze_archive(clean_db, output, trend_profile)
        assert not output.exists()
    write_json(trend_profile, document)

    with closing(sqlite3.connect(output)) as db, db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    unrelated = output.read_bytes()
    with pytest.raises(analyze.AnalysisError, match="existing trend analysis database"):
        analyze.analyze_archive(clean_db, output, trend_profile)
    assert output.read_bytes() == unrelated
    assert clean_db.read_bytes() == before


def test_second_point_failure_rolls_back_entire_analysis(inputs, monkeypatch):
    _, clean_db, output, _, profile, _ = inputs
    old = analyze.analyze_archive(clean_db, output, profile)
    real_analyze = analyze.analyze_point

    def fail_on_decrease(samples, policy, window):
        if policy.direction == "decrease":
            raise ValueError("simulated failure")
        return real_analyze(samples, policy, window)

    monkeypatch.setattr(analyze, "analyze_point", fail_on_decrease)
    with pytest.raises(ValueError, match="simulated failure"):
        analyze.analyze_archive(clean_db, output, profile)
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT run_id FROM analysis_runs").fetchall() == [(old.run_id,)]
        assert db.execute("SELECT count(*) FROM trend_points").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM trend_results").fetchone() == (51,)


def test_run_limits_fail_before_output_creation(inputs, monkeypatch):
    _, clean_db, output, _, profile, _ = inputs
    monkeypatch.setattr(analyze, "MAX_WINDOWS", 50)
    with pytest.raises(analyze.AnalysisError, match="window run limit"):
        analyze.analyze_archive(clean_db, output, profile)
    monkeypatch.setattr(analyze, "MAX_WINDOWS", 200_000)
    monkeypatch.setattr(analyze, "MAX_EVENTS", 239)
    with pytest.raises(analyze.AnalysisError, match="sample run limit"):
        analyze.analyze_archive(clean_db, output, profile)
    assert not output.exists()
