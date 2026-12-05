"""Credential boundaries and failure semantics of the public client."""

import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from edge_node_cloud import CloudClient, CloudError


@contextmanager
def server(respond):
    received = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_request(self):
            received.append((self.command, self.path, self.headers.get("Authorization")))
            respond(self)
            self.close_connection = True

        do_GET = do_POST = handle_request

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}", received
        finally:
            httpd.shutdown()
            thread.join()


class ClientTest(unittest.TestCase):
    key = "example-credential-for-test-only"

    def test_requires_secure_origin(self):
        for url in ("http://example.com", "https://admin@example.com", "http://localhost.bad",
                    "https://example.com/path", "https://example.com/?token=secret"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                CloudClient(url, self.key)

    def test_http_and_websocket_do_not_follow_redirects(self):
        with server(lambda request: request.send_error(410)) as (other, forwarded):
            def redirect(request):
                request.send_response(307)
                request.send_header("Location", other.replace("http:", "ws:") + "/landing"
                                    if request.headers.get("Upgrade") else other + "/landing")
                request.send_header("Content-Length", "0")
                request.end_headers()

            with server(redirect) as (base, received):
                client = CloudClient(base, self.key)
                with self.assertRaises(CloudError) as http_error:
                    client.list_nodes()
                with self.assertRaises(CloudError) as ws_error:
                    client.subscribe([{"node_id": str(uuid4()), "device_id": "1", "point_id": "2"}])
                self.assertEqual([http_error.exception.status, ws_error.exception.status], [307, 307])
                self.assertEqual(received, [("GET", "/api/nodes", "Bearer " + self.key),
                                            ("GET", "/api/v1/stream", None)])
                self.assertEqual(forwarded, [])

    def test_missing_write_response_is_one_attempt_and_can_be_looked_up(self):
        node, command = uuid4(), uuid4()
        with server(lambda request: None) as (base, received):
            client = CloudClient(base, self.key)
            with self.assertRaises(CloudError) as error:
                client.create_command(node, command_id=command, device_id="101", point_id="1001", value=30)
            self.assertEqual(error.exception.code, "TRANSPORT_ERROR")
            with self.assertRaises(CloudError):
                client.get_command(node, command)
            self.assertEqual([(verb, path) for verb, path, key in received], [
                ("POST", f"/api/nodes/{node}/commands"),
                ("GET", f"/api/nodes/{node}/commands/{command}"),
            ])
