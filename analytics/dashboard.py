"""Serve a completed equipment health assessment to a local web browser."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3

from analytics.maintenance_report import build_report


ASSETS = Path(__file__).resolve().parents[1] / "apps" / "maintenance"
DEFAULT_COMPARISON = Path(__file__).resolve().parent / "benchmarks" / "pump-v1.json"
MEDIA_TYPES = {"index.html": "text/html", "style.css": "text/css",
               "app.js": "text/javascript", "i18n.js": "text/javascript",
               "comparison.html": "text/html", "comparison.css": "text/css",
               "comparison.js": "text/javascript"}


def create_server(report, port, *, container=False, comparison=DEFAULT_COMPARISON):
    """Freeze the report and shipped assets for the lifetime of this preview."""
    experiment = json.loads(comparison.read_text(encoding="utf-8"))
    if (not isinstance(experiment, dict) or experiment.get("schema") != "pump-comparison-v1"
            or experiment.get("synthetic") is not True):
        raise ValueError("Expected a synthetic pump comparison.")
    routes = {}
    for url, data in (("/api/report", report), ("/api/comparison", experiment)):
        if data is not None:
            routes[url] = ("application/json", json.dumps(
                data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8"))
    for name, content_type in MEDIA_TYPES.items():
        asset = ASSETS / name
        routes["/" + name] = (content_type, asset.read_bytes())
    routes["/comparison"] = routes["/comparison.html"]
    if report is None:
        routes["/index.html"] = routes["/comparison"]
    routes["/"] = routes["/index.html"]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.serve(include_body=True)

        def do_HEAD(self):
            self.serve(include_body=False)

        def serve(self, *, include_body):
            port = self.server.server_port
            allowed_hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
            if port == 80:
                allowed_hosts.update(("localhost", "127.0.0.1"))
            if self.headers.get("Host", "").lower() not in allowed_hosts:
                self.send_error(403)
                return
            route = routes.get(self.path.partition("?")[0])
            if route is None:
                self.send_error(404)
                return
            content_type, content = route
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                             "style-src 'self'; img-src 'self' data:; connect-src 'self'; "
                             "base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            if include_body:
                self.wfile.write(content)

    # A Docker-published endpoint reaches the container's interface rather
    # than its loopback. The explicit container mode retains the Host check.
    return ThreadingHTTPServer(("0.0.0.0" if container else "127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--health-db", type=Path, help="health assessment SQLite database")
    parser.add_argument("--comparison", type=Path, help="synthetic benchmark JSON, optionally served alone")
    parser.add_argument("--run", help="assessment UUID (required for a database with multiple runs)")
    parser.add_argument("--clean-db", type=Path, help="matching cleaning database for quality and gap details")
    parser.add_argument("--port", type=int, default=18160, help="loopback port, or 0 for an available port")
    parser.add_argument("--container", action="store_true",
                        help="bind inside a container; publish the same port to host loopback only")
    args = parser.parse_args()
    if not args.health_db and (not args.comparison or args.run or args.clean_db):
        parser.error("Supply --health-db for an assessment or --comparison for an experiment.")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535.")
    try:
        report = build_report(args.health_db, run_id=args.run, clean_db=args.clean_db) if args.health_db else None
        with create_server(report, args.port, container=args.container,
                           comparison=args.comparison or DEFAULT_COMPARISON) as server:
            print(f"Maintenance dashboard: http://127.0.0.1:{server.server_port}/", flush=True)
            if report:
                print(f"Assessment: {report['run_id']}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Dashboard startup failed: {exc}\n")


if __name__ == "__main__":
    main()
