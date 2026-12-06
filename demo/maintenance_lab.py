"""Run the synthetic pump data pipeline in an isolated local cloud."""

import argparse
from pathlib import Path
import secrets
import shlex
import sqlite3
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "sdk/python/src"))

from run import cloud, request
from analytics.analyze import analyze_archive, load_profile as load_trend_profile
from analytics.archive import archive_point
from analytics.assess import assess_archive, load_profile as load_health_profile
from analytics.clean import clean_archive, load_profile
from analytics.replay import replay_dataset
from edge_node_cloud import CloudClient
from simulator.node import NodeClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=REPO / "analytics/data/pump-42.jsonl")
    parser.add_argument("--profile", type=Path, default=REPO / "analytics/profiles/pump-synthetic.json")
    parser.add_argument("--trend-profile", type=Path, help="optional JSON policy for trend analysis after cleaning")
    parser.add_argument("--health-profile", type=Path, help="optional JSON policy for composite equipment health; requires --trend-profile")
    parser.add_argument("--output-dir", required=True, type=Path, help="new directory for output databases")
    args = parser.parse_args()
    if not args.dataset.is_file():
        parser.error("Generate the dataset first with python -m analytics.dataset.")
    if args.health_profile is not None and args.trend_profile is None:
        parser.error("--health-profile requires --trend-profile.")
    try:
        _, _, points = load_profile(args.profile)
        if args.trend_profile is not None:
            load_trend_profile(args.trend_profile)
        if args.health_profile is not None:
            load_health_profile(args.health_profile)
        args.output_dir.mkdir(parents=True, exist_ok=False)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    archive = args.output_dir / "raw.sqlite3"
    clean = args.output_dir / "clean.sqlite3"
    admin = secrets.token_urlsafe(40)
    with tempfile.TemporaryDirectory(prefix="maintenance-lab-") as scratch:
        with cloud(Path(scratch), 0, admin) as port:
            url = f"http://127.0.0.1:{port}"
            node = request(port, "/api/nodes", admin, {"name": "Synthetic maintenance dataset"})
            node_id = node["node_id"]
            count = replay_dataset(NodeClient(url, node_id, node["node_token"]), args.dataset)
            print(f"Uploaded {count} telemetry rows", flush=True)
            key = request(port, "/api/api-keys", admin, {
                "name": "Maintenance archive", "role": "viewer", "grants": [
                    {"node_id": node_id, "collector_id": "101", "tag_id": point_id}
                    for point_id in points
                ],
            })["api_key"]
            client = CloudClient(url, key)
            for point_id in points:
                result = archive_point(client, url, archive, node_id, "101", point_id, limit=1000)
                print(f"Archived point 101/{point_id}: {result.inserted} rows", flush=True)
        report = clean_archive(archive, clean, node_id, args.profile)
    print(f"Cleaning run {report.run_id}")
    for point in report.points:
        print(f"Point {point.point_id}: raw={point.raw_count}, usable={point.clean_count}, "
              f"expected={point.expected_count}, missing={point.missing_count}")
        print("  " + ", ".join(f"{reason}={count}" for reason, count in sorted(point.reason_counts.items())))
    print(f"Raw archive: {archive.resolve()}")
    print(f"Clean data: {clean.resolve()}")
    if args.trend_profile is not None:
        trends = args.output_dir / "trends.sqlite3"
        try:
            analysis = analyze_archive(clean, trends, args.trend_profile, cleaning_run_id=report.run_id)
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.exit(1, f"Trend analysis failed: {exc}\n")
        print(f"Trend analysis run {analysis.run_id}")
        for point in analysis.points:
            counts = ", ".join(f"{status}={count}" for status, count in point.status_counts.items())
            print(f"Point {point.point_id}: {counts}")
            print(f"  First confirmed alert (UTC): {point.first_alert_before or 'none'}")
        print(f"Trend analysis: {trends.resolve()}")
        if args.health_profile is not None:
            health = args.output_dir / "health.sqlite3"
            try:
                assessment = assess_archive(trends, health, args.health_profile, trend_run_id=analysis.run_id)
            except (ValueError, OSError, sqlite3.Error) as exc:
                parser.exit(1, f"Equipment health assessment failed: {exc}\n")
            print(f"Health assessment run {assessment.run_id}")
            counts = ", ".join(f"{status}={count}" for status, count in assessment.status_counts.items())
            print(f"Equipment health: {counts}")
            latest = assessment.latest
            if latest is not None:
                score = "unavailable" if latest.score is None else f"{latest.score:.2f}/100"
                print(f"  Latest (UTC): {latest.window_before}, {latest.status}, score={score}")
            print(f"  First warning (UTC): {assessment.first_warning_before or 'none'}")
            print(f"  First high risk (UTC): {assessment.first_high_risk_before or 'none'}")
            print(f"Health assessment: {health.resolve()}")
            command = [sys.executable, "-m", "analytics.dashboard", "--health-db", str(health.resolve()),
                       "--clean-db", str(clean.resolve()), "--run", assessment.run_id]
            print("View this assessment from the repository root:\n" + shlex.join(command))


if __name__ == "__main__":
    main()
