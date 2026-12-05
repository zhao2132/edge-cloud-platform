"""Evaluate the configured trend rules on independent synthetic noise seeds."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from analytics.analyze import analyze_archive
from analytics.archive import open_archive
from analytics.clean import clean_archive
from analytics.dataset import generate


PROFILES = Path(__file__).resolve().parents[1] / "profiles"


@pytest.mark.parametrize("seed", [42, 7, 1234])
def test_synthetic_trends_survive_cleaning_without_truth_leakage(tmp_path, seed):
    """Labels determine the evaluation interval only; they never enter the input database."""
    raw, clean, analysis = (tmp_path / name for name in ("raw.db", "clean.db", "trends.db"))
    node = str(uuid4())
    point_ids = ("1001", "1002", "1003")
    onset = None
    high_risk_start = None
    with closing(open_archive(raw)) as connection, connection:
        streams = {}
        for point in point_ids:
            cursor = connection.execute("""INSERT INTO archive_streams(origin,node_id,device_id,point_id)
                VALUES (?,?,?,?)""", ("http://127.0.0.1:18000", node, "101", point))
            streams[point] = cursor.lastrowid
        for index, row in enumerate(generate(720, seed), 1):
            measurement = row["telemetry"]
            stamp = datetime.fromisoformat(measurement["observed_at"])
            phase = row["truth"]["phase"]
            if phase == "degrading":
                onset = stamp if onset is None else min(onset, stamp)
            if phase == "high_risk":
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
    cleaning = clean_archive(raw, clean, node, PROFILES / "pump-synthetic.json")
    original_clean = clean.read_bytes()
    report = analyze_archive(clean, analysis, PROFILES / "pump-trend.json", cleaning_run_id=cleaning.run_id)
    assert clean.read_bytes() == original_clean
    with closing(sqlite3.connect(analysis)) as connection:
        assert connection.execute("SELECT cleaning_run_id FROM analysis_runs WHERE run_id=?",
                                  (report.run_id,)).fetchone() == (cleaning.run_id,)
        by_point = defaultdict(list)
        for point, start, end, status, coverage, reason in connection.execute("""
            SELECT point_id,window_start,window_before,status,coverage,reason
            FROM trend_results WHERE run_id=? ORDER BY window_before""", (report.run_id,)):
            by_point[point].append((datetime.fromisoformat(start), datetime.fromisoformat(end),
                                    status, coverage, reason))
        assert set(by_point) == set(point_ids)
        for rows in by_point.values():
            assert len(rows) == 97
            normal_windows = [r for r in rows if r[1] <= onset]
            assert normal_windows and all(r[2] != "TREND_ALERT" for r in normal_windows)
            alerts = [r for r in rows if r[2] == "TREND_ALERT"]
            # Allow the causal window/streak delay; require detection before the
            # generator's degrading phase finishes, using the very same policy.
            assert alerts and onset < alerts[0][1] <= onset + timedelta(hours=2)
            plateau = [r for r in rows if r[0] >= high_risk_start]
            assert plateau and all(r[2] == "TREND_ALERT" for r in plateau)
            assert all(0.8 <= r[3] <= 1 for r in alerts)
