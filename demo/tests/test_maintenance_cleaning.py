"""Verify the synthetic pump pipeline from real HTTP ingestion to cleaned history."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys

from edge_node_cloud import CloudClient

from analytics.archive import archive_point
from analytics.clean import clean_archive
from analytics.dataset import DEFAULT_START, POINTS, write_dataset

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run import running_demo


def test_generated_history_through_cloud_archive_and_cleaner(tmp_path):
    steps = 120
    dataset = tmp_path / "pump.jsonl"
    archive = tmp_path / "raw.sqlite3"
    output = tmp_path / "clean.sqlite3"
    profile = tmp_path / "profile.json"
    before = DEFAULT_START + timedelta(minutes=steps)
    bounds = ((-40, 125), (0, 20), (0, 120))
    profile.write_text(json.dumps({
        "start": DEFAULT_START.isoformat(),
        "before": before.isoformat(),
        "points": [
            {"point_id": point, "unit": unit, "minimum": minimum, "maximum": maximum,
             "cadence_seconds": 60}
            for (point, _, unit), (minimum, maximum) in zip(POINTS, bounds, strict=True)
        ],
    }), encoding="utf-8")
    expected_count = write_dataset(dataset, samples=steps, seed=42)
    # Synthetic scenario labels are available only to this test oracle.
    with dataset.open(encoding="utf-8") as source:
        generated = [json.loads(line) for line in source]
    point_ids = [point for point, _, _ in POINTS]

    with running_demo(tmp_path, interval=.25, maintenance_data=dataset) as (demo, _):
        assert demo.maintenance_rows == expected_count
        node_id = demo.maintenance_node_id
        client = CloudClient(demo.url, demo.viewer_key)
        for point in point_ids:
            archived = archive_point(client, demo.url, archive, node_id, "101", point, limit=17)
            assert archived.pages > 1

    # The consumer and cleaner work after the cloud and simulator have stopped.
    with closing(sqlite3.connect(archive)) as raw:
        rows = raw.execute("SELECT event_id,event_json FROM archive_events ORDER BY event_id").fetchall()
        assert len(rows) == expected_count == 360
    original_archive = archive.read_bytes()
    expected_samples = defaultdict(list)
    expected_issues = defaultdict(list)
    observed_slots = defaultdict(set)
    high_risk_ids = set()
    reason = {
        "quality_error": "quality_error", "quality_lost": "quality_lost",
        "outlier": "out_of_range", "duplicate": "duplicate", "late": "out_of_order",
    }
    for row, (event_id, raw_json) in zip(generated, rows, strict=True):
        measurement = row["telemetry"]
        truth = row["truth"]
        archived = json.loads(raw_json)
        assert "truth" not in archived and "phase" not in archived and "artifact" not in archived
        point_id = measurement["point_id"]
        observed = datetime.fromisoformat(measurement["observed_at"])
        assert archived["node_id"] == node_id and archived["point_id"] == point_id
        assert datetime.fromisoformat(archived["observed_at"]) == observed
        assert archived["value"] == measurement["value"]
        assert archived["unit"] == measurement["unit"]
        assert archived["quality"] == measurement["quality"]
        observed_slots[point_id].add(observed)
        artifact = truth["artifact"]
        if artifact in reason:
            expected_issues[point_id].append((event_id, observed, reason[artifact]))
        if artifact in {"clean", "late"}:
            expected_samples[point_id].append((event_id, observed, measurement["value"], measurement["unit"]))
            if truth["phase"] == "high_risk":
                high_risk_ids.add(event_id)

    expected_slots = {DEFAULT_START + timedelta(minutes=step) for step in range(steps)}
    report = clean_archive(archive, output, node_id, profile)
    assert archive.read_bytes() == original_archive
    assert sum(point.clean_count for point in report.points) == 351
    assert sum(point.missing_count for point in report.points) == 3
    assert {point.point_id for point in report.points} == set(point_ids)

    with closing(sqlite3.connect(output)) as clean:
        for point in report.points:
            point_id = point.point_id
            expected = sorted(expected_samples[point_id], key=lambda row: row[1])
            samples = clean.execute(
                """SELECT event_id,observed_at,value,unit FROM clean_samples
                   WHERE run_id=? AND point_id=? ORDER BY observed_at,event_id""",
                (report.run_id, point_id),
            ).fetchall()
            assert [(event_id, datetime.fromisoformat(stamp), value, unit)
                    for event_id, stamp, value, unit in samples] == expected
            issues = clean.execute(
                """SELECT event_id,observed_at,code FROM cleaning_issues
                   WHERE run_id=? AND point_id=? ORDER BY event_id""",
                (report.run_id, point_id),
            ).fetchall()
            assert [(event_id, datetime.fromisoformat(stamp), code)
                    for event_id, stamp, code in issues] == expected_issues[point_id]
            assert point.clean_count == len(samples)
            assert point.expected_count == steps
            assert point.reason_counts == Counter(code for _, _, code in expected_issues[point_id])
            missing = set()
            for gap_start, gap_before, slot_count in clean.execute(
                """SELECT start_at,before_at,slot_count FROM missing_gaps
                   WHERE run_id=? AND point_id=?""",
                (report.run_id, point_id),
            ):
                first, end = map(datetime.fromisoformat, (gap_start, gap_before))
                assert end - first == timedelta(minutes=slot_count)
                missing.update(first + timedelta(minutes=step) for step in range(slot_count))
            assert missing == expected_slots - observed_slots[point_id]
            assert point.missing_count == len(missing)

        retained = {row[0] for row in clean.execute(
            "SELECT event_id FROM clean_samples WHERE run_id=?", (report.run_id,)
        )}
        # Valid high-risk observations must survive cleaning for the next
        # maintenance analysis stage, where unusual trends are valuable.
        assert high_risk_ids and high_risk_ids <= retained
        columns = {row[1] for row in clean.execute("PRAGMA table_info(clean_samples)")}
        assert columns.isdisjoint({"truth", "phase", "artifact"})
