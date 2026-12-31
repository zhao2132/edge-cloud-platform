"""Node-authenticated protocol client and the simulated device's durable state."""

from contextlib import closing
from datetime import datetime, timezone
import http.client
import ipaddress
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit
from uuid import UUID

from cloud.edge_outbox import TelemetryOutbox


class ProtocolError(RuntimeError):
    """A safe diagnostic that can be logged without disclosing credentials."""


def now():
    return datetime.now(timezone.utc)


def timestamp(instant):
    return instant.isoformat().replace("+00:00", "Z")


def parse_time(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except (ValueError, TypeError):
        pass
    raise ProtocolError("Invalid command timestamp")


class NodeClient:
    def __init__(self, origin, node_id, token, timeout=5):
        parts = urlsplit(origin)
        host = parts.hostname
        if (not host or parts.scheme not in {"http", "https"} or parts.path not in ("", "/")
                or parts.username is not None or any(x in origin for x in ("?", "#", "\\", "%"))
                or any(ord(x) <= 32 or ord(x) == 127 for x in origin)):
            raise ValueError("CLOUD_URL must be an HTTP(S) origin")
        if parts.scheme == "http" and host != "localhost":
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = False
            if not local:
                raise ValueError("Use HTTPS outside loopback")
        if not token or not all(33 <= ord(c) <= 126 for c in token):
            raise ValueError("Invalid node credential")
        self.node_id = str(UUID(node_id))
        self.origin = f"{parts.scheme}://{parts.netloc.lower()}"
        self._token, self._host, self._port = token, host, parts.port
        self._connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        self.timeout = timeout

    def post(self, route, body, expected=200):
        # One request to the configured origin. The bearer token never follows a redirect.
        with closing(self._connection(self._host, self._port, timeout=self.timeout)) as conn:
            try:
                conn.request("POST", route, json.dumps(body, allow_nan=False).encode(), {
                    "Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                })
                reply = conn.getresponse()
                if reply.status != expected:
                    raise ProtocolError(f"Cloud returned HTTP {reply.status} for {route}")
                raw = reply.read(65537)
                if len(raw) > 65536:
                    raise ProtocolError("Cloud response exceeds size limit")
                result = json.loads(raw)
            except (OSError, http.client.HTTPException) as exc:
                raise ProtocolError(f"Connection failed for {route}") from exc
            except (ValueError, RecursionError) as exc:
                raise ProtocolError("Invalid cloud response") from exc
        if not isinstance(result, dict):
            raise ProtocolError("Expected a cloud response object")
        return result

    def download(self, route, limit):
        """Read bounded bytes only from the configured origin, without following redirects."""
        with closing(self._connection(self._host, self._port, timeout=self.timeout)) as conn:
            try:
                conn.request("GET", route, headers={"Authorization": f"Bearer {self._token}"})
                reply = conn.getresponse()
                if reply.status != 200:
                    raise ProtocolError(f"File download returned HTTP {reply.status}")
                data = reply.read(limit + 1)
                if reply.length or len(data) > limit:
                    raise ProtocolError("Incomplete or oversized download")
                return data
            except (OSError, http.client.HTTPException) as exc:
                raise ProtocolError("File download interrupted") from exc


def publish(cloud, outbox, readings):
    return outbox.forward(readings, lambda route, body: cloud.post(route, body, expected=201))


class Device:
    """The temperature register and command receipts share one SQLite transaction."""

    def __init__(self, path: Path, origin, node_id):
        self.node_id = node_id
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("""CREATE TABLE IF NOT EXISTS device (
                    id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT NOT NULL,
                    node TEXT NOT NULL, temperature REAL NOT NULL)""")
                self.db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                    command_id TEXT PRIMARY KEY, request TEXT NOT NULL, result TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0)""")
                self.db.execute("INSERT OR IGNORE INTO device VALUES (1,?,?,26.5)", (origin, node_id))
                if self.db.execute("SELECT origin,node FROM device").fetchone() != (origin, node_id):
                    raise ValueError("State file already belongs to another cloud or node")
            self.outbox = TelemetryOutbox(self.db, origin, node_id, "pump")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def temperature(self):
        return self.db.execute("SELECT temperature FROM device WHERE id=1").fetchone()[0]

    def execute(self, cmd):
        try:
            command_id = str(UUID(cmd["command_id"]))
            if (cmd["node_id"] != self.node_id or cmd["status"] != "CLAIMED"
                    or cmd["result"] is not None or cmd["kind"] != "write_tag"):
                raise ProtocolError("Invalid claimed command identity or state")
            parse_time(cmd["claimed_at"])
            deadline = min(parse_time(cmd["expires_at"]), parse_time(cmd["result_due_at"]))
            value = cmd["value"]
            target = (cmd["collector_id"], cmd["tag_id"])
        except (KeyError, ValueError, AttributeError, TypeError) as exc:
            raise ProtocolError("Invalid command payload") from exc
        fingerprint = json.dumps([target, value, cmd["expires_at"], cmd["result_due_at"]])
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            old = self.db.execute("SELECT request FROM receipts WHERE command_id=?", (command_id,)).fetchone()
            if old is not None:
                if old[0] != fingerprint:
                    raise ProtocolError("Reused command ID has different content")
                self.db.execute("UPDATE receipts SET acknowledged=0 WHERE command_id=?", (command_id,))
                return
            instant = now()
            status, observed = "FAILED", None
            if instant >= deadline:
                code = "COMMAND_EXPIRED"
            elif target != ("101", "1001"):
                code = "TARGET_NOT_ALLOWED"
            elif type(value) not in (int, float) or not -40 <= value <= 125:
                code = "VALUE_NOT_ALLOWED"
            else:
                self.db.execute("UPDATE device SET temperature=? WHERE id=1", (value,))
                observed = self.temperature()
                if observed != value:
                    raise ProtocolError("Simulated register readback mismatch")
                status, code = "SUCCEEDED", "READBACK_MATCHED"
            result = dict(status=status, code=code, observed_value=observed, finished_at=timestamp(instant))
            self.db.execute("INSERT INTO receipts (command_id,request,result) VALUES (?,?,?)",
                            (command_id, fingerprint, json.dumps(result, allow_nan=False)))

    def flush(self, cloud):
        pending = self.db.execute("SELECT command_id,result FROM receipts WHERE acknowledged=0 ORDER BY rowid")
        for command_id, saved in pending.fetchall():
            result = json.loads(saved)
            ack = cloud.post(f"/api/nodes/{self.node_id}/commands/{command_id}/result", result)
            if (ack.get("command_id") != command_id or ack.get("node_id") != self.node_id
                    or ack.get("status") != result["status"]
                    or json.dumps(ack.get("result"), sort_keys=True) != json.dumps(result, sort_keys=True)):
                raise ProtocolError("Cloud acknowledgement differs from saved result")
            with self.db:
                self.db.execute("UPDATE receipts SET acknowledged=1 WHERE command_id=?", (command_id,))

    def readings(self):
        instant = now()
        vibration = round(2.4 + .45 * math.sin(instant.timestamp() / 7), 3)
        points = (("1001", "Temperature", self.temperature(), "°C"), ("1002", "Vibration", vibration, "mm/s"))
        return [{
            "spec_version": "1.0", "device_id": "101", "point_id": point_id, "name": name,
            "value": value, "unit": unit, "quality": "NORMAL", "observed_at": timestamp(instant),
        } for point_id, name, value, unit in points]

    def cycle(self, cloud):
        base = f"/api/nodes/{self.node_id}"
        try:
            cloud.post(base + "/heartbeat", {})
        except ProtocolError:
            self.outbox.enqueue(self.readings())
            raise
        try:
            self.flush(cloud)
            claim = cloud.post(base + "/commands/claim", {})
            if "command" not in claim:
                raise ProtocolError("Invalid command claim response")
            if claim["command"] is not None:
                self.execute(claim["command"])
                self.flush(cloud)
        finally:
            publish(cloud, self.outbox, self.readings())
