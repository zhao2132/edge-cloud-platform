"""Check maintenance container initialization and read-only dashboard binding."""
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
import sqlite3
from threading import Thread

import pytest

from analytics.dashboard import create_server
from deployment import maintenance


@pytest.fixture
def synthetic_pipeline(monkeypatch):
    calls = []

    def dataset(path, *, samples, seed):
        assert samples == 720 and seed == 42
        path.write_text("synthetic fixture", encoding="utf-8")

    def pipeline(dataset_file, output):
        assert dataset_file.is_file()
        calls.append(output)
        output.mkdir()
        tables = {
            "raw.sqlite3": ("CREATE TABLE archive_events (id INTEGER PRIMARY KEY)", None),
            "clean.sqlite3": ("CREATE TABLE cleaning_runs (archive_path TEXT)", "cleaning_runs"),
            "trends.sqlite3": (
                "CREATE TABLE analysis_runs (run_id TEXT, cleaning_run_id TEXT, archive_path TEXT, cleaning_path TEXT)",
                "analysis_runs"),
            "health.sqlite3": (
                "CREATE TABLE health_runs (archive_path TEXT, cleaning_path TEXT, trend_path TEXT)", "health_runs"),
        }
        for name, (statement, table) in tables.items():
            with closing(sqlite3.connect(output / name)) as connection, connection:
                connection.execute(statement)
                if table is None:
                    connection.executemany("INSERT INTO archive_events DEFAULT VALUES", [()] * 2157)
                else:
                    paths = [str((output / "raw.sqlite3").resolve())]
                    if name in ("trends.sqlite3", "health.sqlite3"):
                        paths.append(str((output / "clean.sqlite3").resolve()))
                    if name == "trends.sqlite3":
                        paths = ["trend-id", "clean-id"] + paths
                    if name == "health.sqlite3":
                        paths.append(str((output / "trends.sqlite3").resolve()))
                    marks = ", ".join("?" for _ in paths)
                    connection.execute(f"INSERT INTO {table} VALUES ({marks})", paths)

    def report(health, *, clean_db):
        assert health.is_file() and clean_db.is_file()
        return {
            "run_id": "assessment-id", "trend_run_id": "trend-id", "cleaning_run_id": "clean-id",
            "windows": [{"evidence": [{}, {}, {}]}] * 97,
            "quality": [{"raw_count": 2157, "clean_count": 2112}],
        }

    monkeypatch.setattr(maintenance, "write_dataset", dataset)
    monkeypatch.setattr(maintenance, "_run_pipeline", pipeline)
    monkeypatch.setattr(maintenance, "build_report", report)
    return calls


def test_initialization_promotes_once_and_reuses_report_without_mutation(tmp_path, synthetic_pipeline):
    directory, report = maintenance.prepare_assessment(tmp_path)
    assert directory == tmp_path / "assessment"
    assert report["run_id"] == "assessment-id"
    assert len(synthetic_pipeline) == 1
    assert {path.name for path in tmp_path.iterdir()} == {"assessment"}
    assert {path.name for path in directory.iterdir()} == {*maintenance.ARTIFACTS, maintenance.DATASET}
    with closing(sqlite3.connect(directory / "health.sqlite3")) as connection:
        assert connection.execute("SELECT * FROM health_runs").fetchone() == tuple(
            str((directory / name).resolve()) for name in ("raw.sqlite3", "clean.sqlite3", "trends.sqlite3")
        )
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    second_dir, second_report = maintenance.prepare_assessment(tmp_path)
    assert second_dir == directory and second_report == report
    assert len(synthetic_pipeline) == 1
    assert before == {path.name: path.read_bytes() for path in directory.iterdir()}


def test_failed_pipeline_cleans_only_its_staging_directory(tmp_path, synthetic_pipeline, monkeypatch):
    unrelated = tmp_path / ".maintenance-build-other"
    unrelated.mkdir()
    (unrelated / "preserve").write_text("other interrupted or active run")

    def fail(dataset, output):
        output.mkdir()
        (output / "raw.sqlite3").write_text("partial")
        raise RuntimeError("injected pipeline failure")

    monkeypatch.setattr(maintenance, "_run_pipeline", fail)
    with pytest.raises(RuntimeError, match="injected"):
        maintenance.prepare_assessment(tmp_path)
    assert {path.name for path in tmp_path.iterdir()} == {unrelated.name}
    assert (unrelated / "preserve").is_file()


def test_incomplete_persisted_assessment_is_rejected_not_reseeded(tmp_path, synthetic_pipeline):
    existing = tmp_path / "assessment"
    existing.mkdir()
    (existing / "raw.sqlite3").write_text("partial")
    with pytest.raises(RuntimeError, match="missing or has an invalid"):
        maintenance.prepare_assessment(tmp_path)
    assert not synthetic_pipeline
    assert (existing / "raw.sqlite3").read_text() == "partial"


def test_corrupt_persisted_database_is_rejected_not_reseeded(tmp_path, synthetic_pipeline):
    directory, _ = maintenance.prepare_assessment(tmp_path)
    (directory / "health.sqlite3").write_text("not a SQLite file")
    with pytest.raises(sqlite3.Error):
        maintenance.prepare_assessment(tmp_path)
    assert len(synthetic_pipeline) == 1
    assert (directory / "health.sqlite3").read_text() == "not a SQLite file"


@pytest.mark.parametrize("value", ["", "no", "-1", "0", "65536"])
def test_invalid_dashboard_port(value):
    with pytest.raises(ValueError, match="MAINTENANCE_PORT"):
        maintenance.maintenance_port(value)


def test_container_binding_explicit_and_rejects_other_hosts():
    report = {"run_id": "one", "windows": []}
    with create_server(report, 0) as default:
        assert default.server_address[0] == "127.0.0.1"

    with create_server(report, 0, container=True) as container:
        assert container.server_address[0] == "0.0.0.0"
        thread = Thread(target=container.serve_forever, daemon=True)
        thread.start()
        try:
            for host, status in ((f"localhost:{container.server_port}", 200),
                                 (f"127.0.0.1:{container.server_port}", 200),
                                 (f"evil.example:{container.server_port}", 403),
                                 (f"localhost:{container.server_port + 1}", 403)):
                connection = HTTPConnection("127.0.0.1", container.server_port, timeout=5)
                try:
                    connection.request("GET", "/api/report", headers={"Host": host})
                    response = connection.getresponse()
                    assert response.status == status
                    response.read()
                finally:
                    connection.close()
        finally:
            container.shutdown()
            thread.join(timeout=5)
