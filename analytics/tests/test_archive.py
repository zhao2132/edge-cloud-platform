import sqlite3
from uuid import uuid4

import pytest

from analytics.archive import ArchiveError, archive_point


NODE = str(uuid4())
URL = "http://127.0.0.1:18000"


def event(identifier):
    return {"node_id": NODE, "device_id": "101", "point_id": "1002", "event_id": str(identifier),
            "observed_at": "2026-01-01T00:00:00Z", "value": 2.5}


class Client:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.requests = []

    def get_history_page(self, node, **query):
        self.requests.append((node, query))
        result = next(self.pages)
        if isinstance(result, Exception):
            raise result
        return result


def page(ids, through, next_cursor, more):
    return {"events": [event(i) for i in ids], "through": str(through),
            "next_cursor": str(next_cursor), "has_more": more}


def test_archive_commits_each_page_and_resumes_without_duplicate(tmp_path):
    path = tmp_path / "archive.sqlite3"
    first = Client([page([2, 4], 9, 4, True), RuntimeError("Connection stopped")])
    with pytest.raises(RuntimeError):
        archive_point(first, URL, path, NODE, "101", "1002", limit=2)
    resumed = Client([page([6, 9], 10, 10, False)])
    result = archive_point(resumed, URL, path, NODE, "101", "1002", limit=2)
    assert resumed.requests[0][1]["after"] == "4"
    assert result.inserted == 2 and result.cursor == "10"
    empty = Client([page([], 10, 10, False)])
    assert archive_point(empty, URL, path, NODE, "101", "1002").inserted == 0
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT event_id FROM archive_events ORDER BY event_id").fetchall() == [(2,), (4,), (6,), (9,)]


def test_inconsistent_page_cannot_advance_checkpoint(tmp_path):
    path = tmp_path / "archive.db"
    bad = page([1], 1, 1, False)
    bad["events"][0]["point_id"] = "1003"
    with pytest.raises(ArchiveError):
        archive_point(Client([bad]), URL, path, NODE, "101", "1002")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT last_cursor FROM archive_streams").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM archive_events").fetchone() == (0,)
