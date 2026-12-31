"""Check the standalone browser entry point and its fixed report route."""

from http.client import HTTPConnection
import json
from threading import Thread

from analytics.dashboard import create_server


def test_server_exposes_bundled_app_and_one_read_only_snapshot():
    report = {"run_id": "one", "windows": []}
    with create_server(report, 0) as server:
        report["run_id"] = "later"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def fetch(method, path):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path)
                    response = conn.getresponse()
                    return response.status, response.headers, response.read()
                finally:
                    conn.close()

            status, _, html = fetch("GET", "/")
            assert status == 200 and b"/app.js" in html
            assert b'href="/comparison"' in html
            assert b"/comparison.js" in fetch("GET", "/comparison")[2]
            for asset in ("/comparison.js", "/comparison.css"):
                assert fetch("HEAD", asset)[0] == 200
            experiment = json.loads(fetch("GET", "/api/comparison")[2])
            assert experiment["synthetic"] and experiment["settings"]["minutes"] == 360
            assert fetch("GET", "/api/comparison/../assessment.db")[0] == 404
            for asset in ("/app.js", "/i18n.js", "/style.css"):
                assert asset.encode() in html
                status, headers, body = fetch("HEAD", asset)
                assert status == 200 and int(headers["Content-Length"]) > 0 and body == b""
            status, headers, body = fetch("GET", "/api/report")
            assert status == 200 and headers["Cache-Control"] == "no-store"
            assert json.loads(body) == {"run_id": "one", "windows": []}
            assert fetch("POST", "/api/report")[0] == 501
            assert fetch("GET", "/health.sqlite3")[0] == 404
        finally:
            server.shutdown()
            thread.join(timeout=5)
