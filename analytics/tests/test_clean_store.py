from contextlib import closing
import json
import os
import sqlite3
from uuid import uuid4

import pytest

from analytics import clean
from analytics.archive import open_archive


NODE = str(uuid4())
ORIGIN = "http://127.0.0.1:18000"
OTHER_ORIGIN = "http://127.0.0.1:18001"
START = "2026-01-01T00:00:00Z"
BEFORE = "2026-01-01T00:03:00Z"


def add_stream(db, point, rows, origin=ORIGIN):
    cursor = db.execute("""INSERT INTO archive_streams(origin,node_id,device_id,point_id,last_cursor)
        VALUES(?,?,?,?,?)""", (origin, NODE, "101", point, max((r[0] for r in rows), default=0)))
    stream = cursor.lastrowid
    for event_id, minute, value, quality in rows:
        observed = f"2026-01-01T00:{minute:02d}:00Z"
        event = {
            "event_id": str(event_id), "type": "telemetry", "spec_version": "1.0",
            "node_id": NODE, "device_id": "101", "point_id": point,
            "name": "test measurement", "unit": "°C", "value": value, "quality": quality,
            "observed_at": observed, "received_at": START,
        }
        db.execute("INSERT INTO archive_events VALUES(?,?,?,?)",
                   (stream, event_id, observed, json.dumps(event)))
    return stream


def write_profile(path, points=("1001", "1002"), **overrides):
    profile = {
        "start": START, "before": BEFORE,
        "points": [{"point_id": point, "unit": "°C", "minimum": 0, "maximum": 100,
                    "cadence_seconds": 60} for point in points],
    }
    path.write_text(json.dumps(profile | overrides), encoding="utf-8")
    return path


@pytest.fixture
def inputs(tmp_path):
    raw = tmp_path / "raw.sqlite3"
    output = tmp_path / "clean.sqlite3"
    profile = write_profile(tmp_path / "profile.json")
    with closing(open_archive(raw)) as db, db:
        add_stream(db, "1001", [(1, 0, 40, "NORMAL"), (2, 0, 40, "NORMAL"),
                                (3, 1, 0, "LOST"), (4, 2, 42, "NORMAL")])
        add_stream(db, "1002", [(5, 0, 44, "NORMAL"), (6, 2, 46, "NORMAL")])
    return raw, output, profile


def test_raw_immutable_audited_output_and_distinct_rerun(inputs):
    raw, output, profile = inputs
    raw_before = raw.read_bytes()
    first = clean.clean_archive(raw, output, NODE, profile)
    second = clean.clean_archive(raw, output, NODE, profile)
    assert first.run_id != second.run_id
    assert first.points == second.points
    assert raw.read_bytes() == raw_before
    a, b = first.points
    assert (a.raw_count, a.expected_count, a.clean_count, a.issue_count, a.missing_count) == (4, 3, 2, 2, 0)
    assert a.reason_counts == {"duplicate": 1, "quality_lost": 1}
    assert (b.raw_count, b.expected_count, b.clean_count, b.issue_count, b.missing_count) == (2, 3, 2, 0, 1)

    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT count(*) FROM cleaning_runs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM cleaned_points").fetchone() == (4,)
        assert db.execute("""SELECT point_id,event_id,value FROM clean_samples
            WHERE run_id=? ORDER BY point_id,observed_at""", (first.run_id,)).fetchall() == [
            ("1001", 1, 40.0), ("1001", 4, 42.0), ("1002", 5, 44.0), ("1002", 6, 46.0)]
        assert db.execute("""SELECT point_id,event_id,code FROM cleaning_issues
            WHERE run_id=? ORDER BY event_id""", (first.run_id,)).fetchall() == [
            ("1001", 2, "duplicate"), ("1001", 3, "quality_lost")]
        assert db.execute("SELECT point_id,slot_count FROM missing_gaps WHERE run_id=?",
                          (first.run_id,)).fetchall() == [("1002", 1)]
        assert db.execute("SELECT point_id,last_cursor FROM cleaned_points WHERE run_id=? ORDER BY point_id",
                          (first.run_id,)).fetchall() == [("1001", 4), ("1002", 6)]
        assert db.execute("SELECT origin,node_id,device_id FROM cleaning_runs WHERE run_id=?",
                          (first.run_id,)).fetchone() == (ORIGIN, NODE, "101")
        policy = db.execute("SELECT profile_json FROM cleaning_runs WHERE run_id=?", (first.run_id,)).fetchone()[0]
        assert json.loads(policy)["points"][0]["unit"] == "°C"


def test_failed_second_point_rolls_back_entire_run(inputs, monkeypatch):
    raw, output, profile = inputs
    old = clean.clean_archive(raw, output, NODE, profile)
    real_clean = clean.clean_point

    def fail_second(*args, target, **kwargs):
        if target[-1] == "1002":
            raise ValueError("simulated failure")
        return real_clean(*args, target=target, **kwargs)

    monkeypatch.setattr(clean, "clean_point", fail_second)
    with pytest.raises(ValueError, match="simulated failure"):
        clean.clean_archive(raw, output, NODE, profile)
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT run_id FROM cleaning_runs").fetchall() == [(old.run_id,)]
        assert db.execute("SELECT count(*) FROM cleaned_points").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM clean_samples").fetchone() == (4,)


def test_origin_must_be_explicit_when_ambiguous(inputs):
    raw, output, profile = inputs
    with closing(open_archive(raw)) as db, db:
        add_stream(db, "1001", [(1, 0, 77, "NORMAL")], OTHER_ORIGIN)
    with pytest.raises(clean.CleaningError, match="multiple archive origins"):
        clean.clean_archive(raw, output, NODE, profile)
    assert not output.exists()
    with pytest.raises(clean.CleaningError, match="Missing streams: 1002"):
        clean.clean_archive(raw, output, NODE, profile, origin=OTHER_ORIGIN)
    report = clean.clean_archive(raw, output, NODE, profile, origin=ORIGIN)
    assert report.points[0].clean_count == 2


def test_output_cannot_be_raw_alias_or_unrelated_database(inputs, tmp_path):
    raw, output, profile = inputs
    alias = tmp_path / "raw-alias.sqlite3"
    os.link(raw, alias)
    raw_before = raw.read_bytes()
    for path in (raw, alias):
        with pytest.raises(clean.CleaningError, match="separate"):
            clean.clean_archive(raw, path, NODE, profile)
    assert raw_before == raw.read_bytes()
    with closing(sqlite3.connect(output)) as db, db:
        db.execute("CREATE TABLE unrelated(key INTEGER)")
    before = output.read_bytes()
    with pytest.raises(clean.CleaningError, match="existing cleaner database"):
        clean.clean_archive(raw, output, NODE, profile)
    assert before == output.read_bytes()


def test_invalid_profiles_and_run_limit(inputs, monkeypatch):
    raw, output, profile = inputs
    write_profile(profile, start="2026-01-01T00:00:00")
    with pytest.raises(clean.CleaningError, match="timezone"):
        clean.clean_archive(raw, output, NODE, profile)
    write_profile(profile, points=("1001", "01001"))
    with pytest.raises(clean.CleaningError, match="Duplicate point"):
        clean.clean_archive(raw, output, NODE, profile)
    write_profile(profile)
    monkeypatch.setattr(clean, "MAX_EVENTS", 2)
    with pytest.raises(clean.CleaningError, match="event run limit"):
        clean.clean_archive(raw, output, NODE, profile)
    assert not output.exists()
