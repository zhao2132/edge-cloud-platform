"""Create a persistent synthetic maintenance assessment and serve its dashboard."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from analytics.dataset import write_dataset
from analytics.maintenance_report import build_report


REPO = Path(__file__).resolve().parents[1]
STATE = Path("/state/maintenance")
ARTIFACTS = ("raw.sqlite3", "clean.sqlite3", "trends.sqlite3", "health.sqlite3")
DATASET = "pump-42.jsonl"


def maintenance_port(value):
    try:
        port = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("MAINTENANCE_PORT must be an integer between 1 and 65535.") from error
    if not 1 <= port <= 65535:
        raise ValueError("MAINTENANCE_PORT must be an integer between 1 and 65535.")
    return port


def validate_assessment(directory):
    """Fail closed if a persisted demo run is missing an artifact or is invalid."""
    if not directory.is_dir() or directory.is_symlink():
        raise RuntimeError("Expected a complete, regular maintenance assessment directory.")
    for name in (*ARTIFACTS, DATASET):
        path = directory / name
        if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
            raise RuntimeError(f"Maintenance assessment is missing or has an invalid {name}.")
    for name in ARTIFACTS:
        uri = (directory / name).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise RuntimeError(f"Maintenance database integrity check failed: {name}.")
            if name == "raw.sqlite3" and connection.execute(
                    "SELECT count(*) FROM archive_events").fetchone() != (2157,):
                raise RuntimeError("The maintenance raw archive does not contain the expected synthetic samples.")
    report = build_report(directory / "health.sqlite3", clean_db=directory / "clean.sqlite3")
    if (len(report["windows"]) != 97 or sum(len(window["evidence"]) for window in report["windows"]) != 291
            or sum(point["raw_count"] for point in report["quality"]) != 2157
            or sum(point["clean_count"] for point in report["quality"]) != 2112):
        raise RuntimeError("The maintenance assessment does not match the expected synthetic scenario.")
    uri = (directory / "trends.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
        connection.execute("PRAGMA trusted_schema=OFF")
        if connection.execute(
                "SELECT cleaning_run_id FROM analysis_runs WHERE run_id=?", (report["trend_run_id"],)
        ).fetchone() != (report["cleaning_run_id"],):
            raise RuntimeError("The maintenance trend run does not match the health assessment.")
    return report


def _run_pipeline(dataset, output):
    # The lab creates its own temporary cloud and uses scoped API credentials.
    # It is not connected to the persistent live equipment demo.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CLOUD_", "BLUEBIRD_"))}
    subprocess.run(
        [sys.executable, str(REPO / "demo/maintenance_lab.py"), "--dataset", str(dataset),
         "--profile", str(REPO / "analytics/profiles/pump-synthetic.json"),
         "--trend-profile", str(REPO / "analytics/profiles/pump-trend.json"),
         "--health-profile", str(REPO / "analytics/profiles/pump-health.json"),
         "--output-dir", str(output)],
        cwd=REPO, env=env, check=True,
    )


def _relocate_sources(staged, destination):
    """Keep file lineage valid after renaming a newly generated run directory."""
    source_columns = (
        ("clean.sqlite3", "cleaning_runs", {"archive_path": "raw.sqlite3"}),
        ("trends.sqlite3", "analysis_runs", {"archive_path": "raw.sqlite3", "cleaning_path": "clean.sqlite3"}),
        ("health.sqlite3", "health_runs", {"archive_path": "raw.sqlite3", "cleaning_path": "clean.sqlite3",
                                          "trend_path": "trends.sqlite3"}),
    )
    for name, table, columns in source_columns:
        with closing(sqlite3.connect(staged / name, timeout=10)) as connection, connection:
            setters = ", ".join(f"{column}=?" for column in columns)
            current = " AND ".join(f"{column}=?" for column in columns)
            new_paths = [str((destination / file).resolve()) for file in columns.values()]
            old_paths = [str((staged / file).resolve()) for file in columns.values()]
            updated = connection.execute(f"UPDATE {table} SET {setters} WHERE {current}",
                                         new_paths + old_paths)
            if updated.rowcount != 1:
                raise RuntimeError("Unexpected maintenance source file lineage during publication.")


def prepare_assessment(state=STATE):
    """Build and validate once, then publish a completed run on the same volume."""
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    destination = state / "assessment"
    if destination.exists() or destination.is_symlink():
        return destination, validate_assessment(destination)

    # The final directory is absent until all four DBs and the dataset pass
    # validation. A failed/interrupted generation is never mistaken for a run.
    with tempfile.TemporaryDirectory(prefix=".maintenance-build-", dir=state) as temporary:
        scratch = Path(temporary)
        dataset = scratch / DATASET
        write_dataset(dataset, samples=720, seed=42)
        assessment = scratch / "assessment"
        _run_pipeline(dataset, assessment)
        dataset.rename(assessment / DATASET)
        report = validate_assessment(assessment)
        _relocate_sources(assessment, destination)
        if destination.exists() or destination.is_symlink():
            # Another initializer may have published a valid run while we built.
            return destination, validate_assessment(destination)
        try:
            assessment.rename(destination)
        except OSError:
            if destination.exists() or destination.is_symlink():
                return destination, validate_assessment(destination)
            raise
        return destination, report


def main():
    try:
        port = maintenance_port(os.environ.get("MAINTENANCE_PORT", "18160"))
        directory, report = prepare_assessment()
        print(f"Maintenance assessment ready: {report['run_id']} (synthetic history)", flush=True)
        os.execv(sys.executable, [
            sys.executable, "-m", "analytics.dashboard", "--container", "--port", str(port),
            "--health-db", str(directory / "health.sqlite3"),
            "--clean-db", str(directory / "clean.sqlite3"), "--run", report["run_id"],
        ])
    except (ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Maintenance startup failed: {error}") from None


if __name__ == "__main__":
    main()
