"""Evaluate the complete maintenance scoring pipeline on independent noise seeds."""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from analytics import run_clock
from analytics.analyze import analyze_archive
from analytics.archive import open_archive
from analytics.assess import assess_archive
from analytics.clean import clean_archive
from analytics.dataset import generate


PROFILES = Path(__file__).resolve().parents[1] / "profiles"


@pytest.mark.parametrize("seed,clock_rollback", [(42, False), (7, False), (1234, False), (7, True)])
def test_comprehensive_health_warning_on_independent_synthetic_pumps(tmp_path, seed, clock_rollback, monkeypatch):
    raw, clean, trends, health = (tmp_path / name for name in ("raw.db", "clean.db", "trends.db", "health.db"))
    node = str(uuid4())
    point_ids = ("1001", "1002", "1003")
    onset = high_risk_start = None
    with closing(open_archive(raw)) as connection, connection:
        streams = {}
        for point_id in point_ids:
            cursor = connection.execute("""INSERT INTO archive_streams(origin,node_id,device_id,point_id)
                VALUES (?,?,?,?)""", ("http://127.0.0.1:18000", node, "101", point_id))
            streams[point_id] = cursor.lastrowid
        for index, row in enumerate(generate(720, seed), 1):
            measurement = row["telemetry"]
            stamp = datetime.fromisoformat(measurement["observed_at"])
            # The evaluation oracle lives in this test only; the analysis
            # pipeline receives telemetry with no generator phase or truth labels.
            phase = row["truth"]["phase"]
            if phase == "degrading":
                onset = stamp if onset is None else min(onset, stamp)
            elif phase == "high_risk":
                high_risk_start = stamp if high_risk_start is None else min(high_risk_start, stamp)
            event = dict(measurement, type="telemetry", event_id=str(index), node_id=node,
                         received_at=(datetime(2026, 2, 1, tzinfo=timezone.utc)
                                      + timedelta(seconds=index)).isoformat())
            assert not {"truth", "phase", "artifact"}.intersection(event)
            stream = streams[event["point_id"]]
            connection.execute("INSERT INTO archive_events VALUES (?,?,?,?)",
                               (stream, index, stamp.isoformat(), json.dumps(event)))
            connection.execute("UPDATE archive_streams SET last_cursor=? WHERE stream_id=?", (index, stream))
    assert onset is not None and high_risk_start is not None

    if clock_rollback:
        # Force a backwards wall-clock step inside each atomic run while the
        # monotonic elapsed clock keeps advancing. The whole pipeline must still
        # preserve provenance, produce the expected windows and stay readable.
        start = datetime(2026, 2, 1, tzinfo=timezone.utc)
        instants = iter(instant for offset in (0, 10, 20) for instant in (
            start + timedelta(seconds=offset), start + timedelta(seconds=offset - 2)))
        ticks = iter((100.0, 100.25, 200.0, 200.5, 300.0, 300.75))
        monkeypatch.setattr(run_clock, "_utc_now", lambda: next(instants))
        monkeypatch.setattr(run_clock, "monotonic", lambda: next(ticks))

    original_raw = raw.read_bytes()
    cleaning = clean_archive(raw, clean, node, PROFILES / "pump-synthetic.json")
    original_clean = clean.read_bytes()
    analysis = analyze_archive(clean, trends, PROFILES / "pump-trend.json", cleaning_run_id=cleaning.run_id)
    original_trends = trends.read_bytes()
    profile = PROFILES / "pump-health.json"
    report = assess_archive(trends, health, profile, trend_run_id=analysis.run_id)
    assert raw.read_bytes() == original_raw
    assert clean.read_bytes() == original_clean
    assert trends.read_bytes() == original_trends
    assert report.trend_run_id == analysis.run_id
    assert report.cleaning_run_id == cleaning.run_id
    assert report.window_count == 97
    assert sum(report.status_counts.values()) == 97
    if clock_rollback:
        for index, (database, table, elapsed) in enumerate((
            (clean, "cleaning_runs", 0.25), (trends, "analysis_runs", 0.5), (health, "health_runs", 0.75),
        )):
            with closing(sqlite3.connect(database)) as connection:
                started, finished = connection.execute(f"SELECT started_at,finished_at FROM {table}").fetchone()
            assert datetime.fromisoformat(started) == start + timedelta(seconds=10 * index)
            assert datetime.fromisoformat(finished) == datetime.fromisoformat(started) + timedelta(seconds=elapsed)

    # Confirm the source provenance and exact synchronized window join.
    with closing(sqlite3.connect(trends)) as connection:
        original_evidence = {
            (end, point_id): (coverage, mean, slope, deviation, status, reason)
            for end, point_id, coverage, mean, slope, deviation, status, reason in connection.execute("""
                SELECT window_before,point_id,coverage,mean,slope_per_hour,deviation,status,reason
                FROM trend_results WHERE run_id=?""", (analysis.run_id,))
        }
    with closing(sqlite3.connect(health)) as connection:
        assert connection.execute("""SELECT trend_run_id,cleaning_run_id,node_id,device_id
            FROM health_runs WHERE run_id=?""", (report.run_id,)).fetchone() == (
                analysis.run_id, cleaning.run_id, node, "101")
        saved_windows = connection.execute("""SELECT window_start,window_before,score,status,alert_count,watch_count
            FROM health_windows WHERE run_id=? ORDER BY window_before""", (report.run_id,)).fetchall()
        saved_evidence = connection.execute("""SELECT window_before,point_id,present,coverage,mean,slope_per_hour,
            deviation,trend_status,trend_reason,status,reason
            FROM health_evidence WHERE run_id=?""", (report.run_id,)).fetchall()
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    assert len(saved_windows) == 97
    assert len(saved_evidence) == len(original_evidence) == 291
    grouped = defaultdict(dict)
    for end, point_id, present, coverage, mean, slope, deviation, status, reason, final, final_reason in saved_evidence:
        assert present == 1
        assert original_evidence[(end, point_id)] == (coverage, mean, slope, deviation, status, reason)
        assert (final, final_reason) == (status, reason)
        grouped[end][point_id] = final

    observed_counts = Counter()
    settings = json.loads(profile.read_text(encoding="utf-8"))
    weights = settings["weights"]
    costs = {"NORMAL": 0.0, "WATCH": settings["watch_penalty"], "TREND_ALERT": 1.0}
    for start, end, score, status, alerts, watches in saved_windows:
        point_statuses = grouped[end]
        assert set(point_statuses) == set(point_ids)
        assert alerts == list(point_statuses.values()).count("TREND_ALERT")
        assert watches == list(point_statuses.values()).count("WATCH")
        observed_counts[status] += 1
        if "INSUFFICIENT_DATA" in point_statuses.values():
            assert status == "INSUFFICIENT_DATA" and score is None
        else:
            expected_score = 100 * (1 - sum(weights[point_id] * costs[state]
                                             for point_id, state in point_statuses.items()) / sum(weights.values()))
            assert score == pytest.approx(expected_score, abs=1e-9)
            expected_status = ("HIGH_RISK" if alerts >= settings["high_risk_alert_count"]
                               else "WARNING" if alerts else "WATCH" if watches else "HEALTHY")
            assert status == expected_status
    assert report.status_counts == {status: observed_counts[status] for status in report.status_counts}

    normal_windows = [row for row in saved_windows if datetime.fromisoformat(row[1]) <= onset]
    assert normal_windows and any(row[3] == "HEALTHY" for row in normal_windows)
    assert all(row[3] not in ("WARNING", "HIGH_RISK") for row in normal_windows)
    first_warning = next(row[1] for row in saved_windows if row[3] in ("WARNING", "HIGH_RISK"))
    first_high_risk = next(row[1] for row in saved_windows if row[3] == "HIGH_RISK")
    assert report.first_warning_before == first_warning
    assert report.first_high_risk_before == first_high_risk
    assert onset < datetime.fromisoformat(first_warning) <= datetime.fromisoformat(first_high_risk)
    assert datetime.fromisoformat(first_high_risk) <= onset + timedelta(hours=2) < high_risk_start
    plateau = [row for row in saved_windows if datetime.fromisoformat(row[0]) >= high_risk_start]
    assert plateau and all(row[3] == "HIGH_RISK" and row[2] == pytest.approx(0) for row in plateau)
    assert report.latest.window_before == saved_windows[-1][1]
    assert report.latest.status == "HIGH_RISK" and report.latest.score == pytest.approx(0)
