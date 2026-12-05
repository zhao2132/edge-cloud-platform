from pathlib import Path
import sqlite3
import sys

from edge_node_cloud import CloudClient

from analytics.archive import archive_point
from analytics.dataset import write_dataset

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run import running_demo


def test_generated_data_through_cloud_to_independent_archive(tmp_path):
    dataset = tmp_path / "pump.jsonl"
    expected_count = write_dataset(dataset, samples=90, seed=42)
    db = tmp_path / "consumer.sqlite3"
    with running_demo(tmp_path, interval=.25, maintenance_data=dataset) as (demo, _):
        assert demo.maintenance_rows == expected_count
        node = demo.maintenance_node_id
        client = CloudClient(demo.url, demo.viewer_key)
        count = 0
        for point in ("1001", "1002", "1003"):
            first = archive_point(client, demo.url, db, node, "101", point, limit=17)
            assert first.inserted > 0 and first.pages > 1
            count += first.inserted
            resumed = archive_point(client, demo.url, db, node, "101", point, limit=17)
            assert resumed.inserted == 0 and resumed.cursor == first.cursor
        assert count == expected_count
        with sqlite3.connect(db) as connection:
            assert connection.execute("SELECT count(*) FROM archive_events").fetchone() == (expected_count,)
            assert connection.execute("SELECT count(*) FROM archive_streams").fetchone() == (3,)
            assert connection.execute("SELECT count(*) FROM archive_events WHERE json_type(event_json,'$.truth') IS NOT NULL").fetchone() == (0,)
            assert connection.execute("SELECT count(*) FROM archive_events WHERE json_extract(event_json,'$.quality')!='NORMAL'").fetchone()[0] > 0
