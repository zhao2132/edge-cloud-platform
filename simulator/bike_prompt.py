"""A single durable sound slot, with the device receipt committed alongside the bytes."""
from hashlib import sha256
import io
import re
from uuid import UUID
import wave

from cloud.app.prompt_audio import MAX_BYTES, inspect_wav
from .node import ProtocolError


class BikePrompt:
    def __init__(self, db, node_id):
        # TelemetryOutbox has already bound this state file to the gateway and origin.
        self.db = db
        self.node_id = node_id
        self.base = f"/api/v1/nodes/{node_id}/files/bike-prompt"
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS bike_prompt (
                id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
                sha256 TEXT NOT NULL, audio BLOB NOT NULL, plays INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS prompt_receipts (
                delivery_id TEXT PRIMARY KEY, version INTEGER NOT NULL, sha256 TEXT NOT NULL,
                code TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0)""")

    def installed(self):
        row = self.db.execute("SELECT version,sha256,plays FROM bike_prompt").fetchone()
        return dict(version=row[0], sha256=row[1], plays=row[2]) if row else None

    def unlock(self):
        """Consume the installed PCM frames as a simulated speaker, including when offline."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT audio,sha256 FROM bike_prompt").fetchone()
            if not row:
                return
            if sha256(row[0]).hexdigest() != row[1]:
                raise ProtocolError("Stored prompt failed its integrity check")
            with wave.open(io.BytesIO(row[0]), "rb") as speaker:
                frames = speaker.readframes(speaker.getnframes())
                if len(frames) != speaker.getnframes() * 2:
                    raise ProtocolError("Stored prompt is incomplete")
            self.db.execute("UPDATE bike_prompt SET plays=plays+1")
            return frames

    def _validate(self, item):
        try:
            if (not isinstance(item, dict) or item["node_id"] != self.node_id or item["status"] != "CLAIMED"
                    or type(item["version"]) is not int or not 1 <= item["version"] < 2**53
                    or type(item["size"]) is not int or not 44 < item["size"] <= MAX_BYTES
                    or str(UUID(item["delivery_id"])) != item["delivery_id"]
                    or not re.fullmatch("[a-f0-9]{64}", item["sha256"])):
                raise ProtocolError("Invalid audio delivery")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ProtocolError("Invalid audio manifest") from exc

    def _known(self, item):
        row = self.db.execute("SELECT version,sha256 FROM prompt_receipts WHERE delivery_id=?",
                              (item["delivery_id"],)).fetchone()
        if row is None:
            return False
        if tuple(row) != (item["version"], item["sha256"]):
            raise ProtocolError("Reused delivery ID has different content")
        return True

    def apply(self, item, data):
        self._validate(item)
        delivery, version, digest = item["delivery_id"], item["version"], item["sha256"]
        code = "HASH_MISMATCH"
        if len(data) == item["size"] and sha256(data).hexdigest() == digest:
            try:
                inspect_wav(data)
            except ValueError:
                code = "INVALID_AUDIO"
            else:
                code = "VERIFIED"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self._known(item):
                self.db.execute("UPDATE prompt_receipts SET acknowledged=0 WHERE delivery_id=?", (delivery,))
                return
            current = self.installed()
            if current and version <= current["version"]:
                code = "STALE_VERSION"
            if code == "VERIFIED":
                self.db.execute("INSERT OR REPLACE INTO bike_prompt VALUES(1,?,?,?,0)", (version, digest, data))
                saved = self.db.execute("SELECT audio FROM bike_prompt WHERE id=1").fetchone()[0]
                if sha256(saved).hexdigest() != digest:
                    raise ProtocolError("Audio readback failed")
            self.db.execute("""INSERT INTO prompt_receipts(delivery_id,version,sha256,code)
                               VALUES(?,?,?,?)""", (delivery, version, digest, code))

    def flush(self, cloud):
        rows = self.db.execute("""SELECT delivery_id,version,sha256,code FROM prompt_receipts
                                  WHERE acknowledged=0 ORDER BY version""").fetchall()
        for delivery, version, digest, code in rows:
            receipt = dict(version=version, sha256=digest, code=code)
            ack = cloud.post(f"{self.base}/{delivery}/result", receipt)
            expected = "APPLIED" if code == "VERIFIED" else "FAILED"
            if (ack.get("node_id") != self.node_id or ack.get("delivery_id") != delivery
                    or ack.get("status") != expected or any(ack.get(k) != v for k, v in receipt.items())):
                raise ProtocolError("Cloud acknowledgement differs from the audio receipt")
            with self.db:
                self.db.execute("UPDATE prompt_receipts SET acknowledged=1 WHERE delivery_id=?", (delivery,))

    def sync(self, cloud):
        self.flush(cloud)
        claim = cloud.post(self.base + "/claim", {"installed": self.installed()})
        if "delivery" not in claim:
            raise ProtocolError("Missing file delivery response")
        item = claim["delivery"]
        if item is None:
            return
        self._validate(item)
        if self._known(item):
            with self.db:
                self.db.execute("UPDATE prompt_receipts SET acknowledged=0 WHERE delivery_id=?",
                                (item["delivery_id"],))
        else:
            data = cloud.download(f"{self.base}/{item['delivery_id']}/content", MAX_BYTES)
            self.apply(item, data)
        self.flush(cloud)
