from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import sys
from uuid import uuid4

import pytest

from analytics import analyze, assess


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ORIGIN = "http://127.0.0.1:18000"
POINTS = ("1001", "1002", "1003")
WEIGHTS = {"1001": 0.25, "1002": 0.45, "1003": 0.3}
WINDOW_STATES = (
    ("NORMAL", "NORMAL", "NORMAL"),
    ("WATCH", "NORMAL", "NORMAL"),
    ("NORMAL", "TREND_ALERT", "WATCH"),
    ("TREND_ALERT", "TREND_ALERT", "NORMAL"),
    ("TREND_ALERT", "TREND_ALERT", "TREND_ALERT"),
)


def stamp(minute):
    return (START + timedelta(minutes=minute)).isoformat(timespec="microseconds")


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def insert_run(db, *, node=None):
    run_id, cleaning_run_id, node = str(uuid4()), str(uuid4()), node or str(uuid4())
    profile = {
        "baseline_start": stamp(0), "baseline_before": stamp(30),
        "evaluation_start": stamp(30), "evaluation_before": stamp(60),
        "window_seconds": 600, "step_seconds": 300, "min_coverage_ratio": 0.8,
        "points": [{"point_id": point_id, "unit": "mm/s", "cadence_seconds": 60,
                    "direction": "increase", "min_slope_per_hour": 1, "min_deviation": 0.2,
                    "consecutive_windows": 1} for point_id in POINTS],
    }
    db.execute("INSERT INTO analysis_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        run_id, "/example/clean.sqlite3", cleaning_run_id, "/example/raw.sqlite3", ORIGIN,
        node, "101", stamp(0), stamp(30), stamp(30), stamp(60), json.dumps(profile), stamp(0), stamp(1),
    ))
    for stream_id, point in enumerate(POINTS, start=1):
        statuses = [window[stream_id - 1] for window in WINDOW_STATES]
        counts = {status: statuses.count(status) for status in analyze.STATUSES}
        first_alert = next((stamp(40 + 5*i) for i, state in enumerate(statuses) if state == "TREND_ALERT"), None)
        db.execute("INSERT INTO trend_points VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            run_id, point, "mm/s", 60, stream_id, 120, 30, 30, 1.0, 10.0, 5, json.dumps(counts), first_alert,
        ))
        for index, state in enumerate(statuses):
            reason = {"NORMAL": "within_thresholds", "WATCH": "directional_deviation_only",
                      "TREND_ALERT": "sustained_trend"}[state]
            db.execute("INSERT INTO trend_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                run_id, point, stamp(30 + 5*index), stamp(40 + 5*index), 10, 10, 1.0,
                10.5, 2.0, 0.5, 1 if state == "TREND_ALERT" else 0, state, reason,
            ))
    return run_id, cleaning_run_id, node


@pytest.fixture
def inputs(tmp_path):
    trend = tmp_path / "trend.sqlite3"
    output = tmp_path / "health.sqlite3"
    profile = write_json(tmp_path / "profile.json", {
        "weights": WEIGHTS, "watch_penalty": 0.4, "high_risk_alert_count": 2,
    })
    with closing(sqlite3.connect(trend)) as db, db:
        analyze._prepare_output(db)
        run = insert_run(db)
    return trend, output, profile, run


def test_persist_scores_evidence_lineage_and_immutable_reruns(inputs):
    trend, output, profile, source = inputs
    trend_before = trend.read_bytes()
    first = assess.assess_archive(trend, output, profile)
    second = assess.assess_archive(trend, output, profile)
    assert first.run_id != second.run_id
    assert first.trend_run_id == second.trend_run_id == source[0]
    assert first.cleaning_run_id == second.cleaning_run_id == source[1]
    assert first.window_count == 5
    assert first.status_counts == {"HEALTHY": 1, "WATCH": 1, "WARNING": 1, "HIGH_RISK": 2,
                                   "INSUFFICIENT_DATA": 0}
    assert first.latest == second.latest
    assert first.latest.score == 0
    assert first.latest.status == "HIGH_RISK"
    assert first.first_warning_before == stamp(50)
    assert first.first_high_risk_before == stamp(55)
    assert trend.read_bytes() == trend_before
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (assess.APPLICATION_ID,)
        assert db.execute("PRAGMA user_version").fetchone() == (assess.SCHEMA_VERSION,)
        assert db.execute("SELECT count(*) FROM health_runs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM health_points").fetchone() == (6,)
        assert db.execute("SELECT count(*) FROM health_windows").fetchone() == (10,)
        assert db.execute("SELECT count(*) FROM health_evidence").fetchone() == (30,)
        provenance = db.execute("""SELECT trend_path,trend_run_id,cleaning_run_id,node_id,device_id,origin,
            profile_json,source_profile_json FROM health_runs WHERE run_id=?""", (first.run_id,)).fetchone()
        assert provenance[:6] == (str(trend.resolve()), *source, "101", ORIGIN)
        assert json.loads(provenance[6])["weights"] == WEIGHTS
        assert json.loads(provenance[7])["window_seconds"] == 600
        rows = db.execute("""SELECT window_start,window_before,score,status,alert_count,watch_count FROM health_windows
            WHERE run_id=? ORDER BY window_before""", (first.run_id,)).fetchall()
        assert [r[2] for r in rows] == pytest.approx([100, 90, 43, 30, 0])
        assert [r[3:] for r in rows] == [("HEALTHY", 0, 0), ("WATCH", 0, 1), ("WARNING", 1, 1),
                                         ("HIGH_RISK", 2, 0), ("HIGH_RISK", 3, 0)]
        assert rows[0][:2] == (stamp(30), stamp(40))
        assert rows[-1][:2] == (stamp(50), stamp(60))
        evidence = db.execute("""SELECT point_id,present,coverage,mean,slope_per_hour,deviation,trend_status,status
            FROM health_evidence WHERE run_id=? AND window_before=? ORDER BY point_id""",
                              (first.run_id, stamp(50))).fetchall()
        assert evidence == [(point, 1, 1.0, 10.5, 2.0, 0.5, state, state)
                            for point, state in zip(POINTS, WINDOW_STATES[2])]
        point = db.execute("""SELECT unit,cadence_seconds,weight,source_stream_id,last_cursor FROM health_points
            WHERE run_id=? AND point_id='1002'""", (first.run_id,)).fetchone()
        assert point == ("mm/s", 60, WEIGHTS["1002"], 2, 120)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_partial_or_fully_missing_window_is_not_healthy_and_never_borrowed(inputs):
    trend, output, profile, source = inputs
    with closing(sqlite3.connect(trend)) as db, db:
        other = insert_run(db)
        db.execute("DELETE FROM trend_results WHERE run_id=? AND point_id='1001' AND window_before=?",
                   (source[0], stamp(50)))
        db.execute("DELETE FROM trend_results WHERE run_id=? AND window_before=?", (source[0], stamp(60)))
    with pytest.raises(assess.AssessmentError, match="multiple trend runs"):
        assess.assess_archive(trend, output, profile)
    assert not output.exists()
    report = assess.assess_archive(trend, output, profile, trend_run_id=source[0])
    assert report.status_counts["INSUFFICIENT_DATA"] == 2
    assert report.window_count == 5
    assert report.latest.score is None and report.latest.status == "INSUFFICIENT_DATA"
    assert report.first_warning_before == report.first_high_risk_before == stamp(55)
    with closing(sqlite3.connect(output)) as db:
        rows = db.execute("""SELECT point_id,present,coverage,trend_status,status,reason FROM health_evidence
            WHERE run_id=? AND window_before=? ORDER BY point_id""", (report.run_id, stamp(50))).fetchall()
        assert rows[0] == ("1001", 0, None, None, "INSUFFICIENT_DATA", "missing_trend_window")
        assert rows[1] == ("1002", 1, 1.0, "TREND_ALERT", "TREND_ALERT", "sustained_trend")
        assert db.execute("""SELECT score,status,alert_count,watch_count FROM health_windows
            WHERE run_id=? AND window_before=?""", (report.run_id, stamp(50))).fetchone() == (
                None, "INSUFFICIENT_DATA", 1, 1)
        assert db.execute("""SELECT count(*) FROM health_evidence WHERE run_id=? AND window_before=? AND present=0""",
                          (report.run_id, stamp(60))).fetchone() == (3,)
    complete = assess.assess_archive(trend, output, profile, trend_run_id=other[0])
    assert complete.status_counts["INSUFFICIENT_DATA"] == 0


def test_coverage_and_baseline_are_conservative_even_if_source_claims_normal(inputs):
    trend, output, profile, source = inputs
    with closing(sqlite3.connect(trend)) as db, db:
        db.execute("""UPDATE trend_results SET observed_count=5,coverage=0.5
            WHERE run_id=? AND point_id='1001' AND window_before=?""", (source[0], stamp(40)))
        db.execute("""UPDATE trend_results SET mean=NULL,slope_per_hour=NULL,deviation=NULL,observed_count=0,
            coverage=0,status='INSUFFICIENT_DATA',reason='insufficient_window' WHERE run_id=? AND point_id='1001'
            AND window_before=?""", (source[0], stamp(45)))
    report = assess.assess_archive(trend, output, profile)
    assert report.status_counts["INSUFFICIENT_DATA"] == 2
    with closing(sqlite3.connect(output)) as db:
        rows = db.execute("""SELECT coverage,trend_status,status,reason FROM health_evidence
            WHERE run_id=? AND point_id='1001' ORDER BY window_before LIMIT 2""", (report.run_id,)).fetchall()
        assert rows == [(0.5, "NORMAL", "INSUFFICIENT_DATA", "source_window_below_threshold"),
                        (0.0, "INSUFFICIENT_DATA", "INSUFFICIENT_DATA", "insufficient_window")]
    with closing(sqlite3.connect(trend)) as db, db:
        db.execute("""UPDATE trend_points SET baseline_count=0,baseline_coverage=0,baseline_mean=NULL
            WHERE run_id=? AND point_id='1002'""", (source[0],))
    report = assess.assess_archive(trend, output, profile)
    assert report.status_counts["INSUFFICIENT_DATA"] == 5
    assert report.latest.score is None
    assert report.first_warning_before is report.first_high_risk_before is None


@pytest.mark.parametrize("change, pattern", [
    ("UPDATE trend_results SET window_start='2026-01-01T00:31:00+00:00' WHERE point_id='1001'", "window grid"),
    ("UPDATE trend_points SET cadence_seconds=120 WHERE point_id='1001'", "point metadata"),
    ("UPDATE trend_results SET coverage=0.5 WHERE point_id='1001'", "Invalid trend evidence"),
])
def test_bad_source_provenance_rejected_before_output_creation(inputs, change, pattern):
    trend, output, profile, _ = inputs
    with closing(sqlite3.connect(trend)) as db, db:
        db.execute(change)
    before = trend.read_bytes()
    with pytest.raises(assess.AssessmentError, match=pattern):
        assess.assess_archive(trend, output, profile)
    assert not output.exists()
    assert trend.read_bytes() == before


def test_aliases_wrong_source_and_existing_unrelated_db_rejected(inputs, tmp_path):
    trend, output, profile, _ = inputs
    alias = tmp_path / "alias.sqlite3"
    os.link(trend, alias)
    before = trend.read_bytes()
    for target in (trend, alias):
        with pytest.raises(assess.AssessmentError, match="separate"):
            assess.assess_archive(trend, target, profile)
    wrong = tmp_path / "wrong.sqlite3"
    with closing(sqlite3.connect(wrong)) as db, db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(assess.AssessmentError, match="trend analysis database"):
        assess.assess_archive(wrong, output, profile)
    assert not output.exists()
    wrong_before = wrong.read_bytes()
    with pytest.raises(assess.AssessmentError, match="health assessment database"):
        assess.assess_archive(trend, wrong, profile)
    assert wrong.read_bytes() == wrong_before and trend.read_bytes() == before


def test_invalid_profile_and_required_points_rejected(inputs, monkeypatch):
    trend, output, profile, _ = inputs
    document = json.loads(profile.read_text())
    for override, pattern in [
        ({"weights": {"1001": 1, "1004": 1}}, "Required point"),
        ({"weights": {"1001": 1, "01001": 1}}, "Duplicate point"),
        ({"weights": {"1001": float("nan"), "1002": 1}}, "finite"),
        ({"high_risk_alert_count": True}, "High-risk alert count"),
        ({"unknown": 1}, "Profile requires"),
    ]:
        write_json(profile, document | override)
        with pytest.raises(ValueError, match=pattern):
            assess.assess_archive(trend, output, profile)
        assert not output.exists()
    write_json(profile, document)
    with pytest.raises(assess.AssessmentError, match="Requested trend run"):
        assess.assess_archive(trend, output, profile, trend_run_id=str(uuid4()))
    monkeypatch.setattr(assess, "MAX_WINDOWS", 14)
    with pytest.raises(assess.AssessmentError, match="window run limit"):
        assess.assess_archive(trend, output, profile)
    assert not output.exists()


def test_midrun_failure_rolls_back_existing_output(inputs, monkeypatch):
    trend, output, profile, _ = inputs
    first = assess.assess_archive(trend, output, profile)
    original = assess.assess_window
    calls = 0

    def fail_second(evidence, policy):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("simulated midrun failure")
        return original(evidence, policy)

    monkeypatch.setattr(assess, "assess_window", fail_second)
    with pytest.raises(ValueError, match="simulated midrun failure"):
        assess.assess_archive(trend, output, profile)
    assert calls == 2
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT run_id FROM health_runs").fetchall() == [(first.run_id,)]
        assert db.execute("SELECT count(*) FROM health_points").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM health_windows").fetchone() == (5,)
        assert db.execute("SELECT count(*) FROM health_evidence").fetchone() == (15,)


def test_cli_outputs_json_report(inputs, monkeypatch, capsys):
    trend, output, profile, run = inputs
    monkeypatch.setattr(sys, "argv", ["analytics.assess", "--trend-db", str(trend), "--output", str(output),
                                     "--profile", str(profile), "--run", run[0]])
    assess.main()
    document = json.loads(capsys.readouterr().out)
    assert document["trend_run_id"] == run[0]
    assert document["latest"]["score"] == 0.0
    assert document["first_high_risk_before"] == stamp(55)
