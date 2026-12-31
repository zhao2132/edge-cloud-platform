"""Exercise authorization, versioning and crash recovery through real API boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import sqlite3
from uuid import uuid4
import wave

from fastapi.testclient import TestClient
import pytest

from app.browser_accounts import set_account
from app.config import Settings
from app.main import create_app
from app.prompt_audio import MAX_BYTES
from simulator.bike_prompt import BikePrompt
from simulator.node import ProtocolError


ORIGIN = "https://example.test"
TOKEN = "admin-test-" + "a" * 36
ADMIN = {"Authorization": "Bearer " + TOKEN}


def wav(sample=1, frames=800, rate=8000, channels=1, width=2):
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((channels, width, rate, 0, "NONE", "NONE"))
        audio.writeframes(bytes([sample]) * frames * channels * width)
    return output.getvalue()


def register(api):
    node = api.post("/api/nodes", headers=ADMIN, json={"name": "vehicle"}).raise_for_status().json()
    return node["node_id"], {"Authorization": "Bearer " + node["node_token"]}


@pytest.fixture
def fleet(tmp_path):
    database = tmp_path / "test.db"
    with TestClient(create_app(Settings(admin_token=TOKEN, database_path=database)), base_url=ORIGIN) as api:
        node, auth = register(api)
        base = f"/api/v1/nodes/{node}/files/bike-prompt"
        yield api, database, node, base, auth


def poll(api, base, auth):
    return api.post(base + "/claim", headers=auth, json={"installed": None}).raise_for_status().json()["delivery"]


def send(api, url, data, auth=ADMIN):
    return api.put(url, headers={**auth, "Content-Type": "audio/wav"}, content=data)


def test_auth_scope_and_receipt_order(fleet):
    api, _, node, base, auth = fleet
    other, other_auth = register(api)
    url = base + "/" + str(uuid4())
    data = wav()
    assert api.get(base, headers=ADMIN).json()["supported"] is False
    assert send(api, url, data).status_code == 409
    assert api.post(base + "/claim", headers=ADMIN, json={"installed": None}).status_code == 401
    assert api.post(base + "/claim", headers=other_auth, json={"installed": None}).status_code == 401
    assert poll(api, base, auth) is None
    for role in ("viewer", "operator"):
        key = api.post("/api/api-keys", headers=ADMIN, json={
            "name": role, "role": role, "grants": [{"node_id": node, "can_write": role == "operator"}],
        }).json()["api_key"]
        headers = {"Authorization": "Bearer " + key}
        assert send(api, url, data, headers).status_code == 403
        assert api.get(base, headers=headers).status_code == 403
        assert api.get(url + "/preview", headers=headers).status_code == 403
    assert send(api, url, data, auth).status_code == 401
    queued = send(api, url, data).raise_for_status().json()
    assert queued["version"] == 1 and queued["status"] == "PENDING" and queued["duration_ms"] == 100
    assert queued["size"] == len(data) and queued["sha256"] == sha256(data).hexdigest()
    assert send(api, url, data).json() == queued
    assert send(api, url, wav(2)).status_code == 409
    assert send(api, base + "/" + str(uuid4()), data).status_code == 409
    assert api.get(url + "/content", headers=auth).status_code == 404
    receipt = dict(version=1, sha256=queued["sha256"], code="VERIFIED")
    report = url + "/result"
    assert api.post(report, headers=auth, json=receipt).status_code == 409
    first = poll(api, base, auth)
    assert poll(api, base, auth) == first
    assert first["node_id"] == node and first["status"] == "CLAIMED"
    assert api.post(url + "/cancel", headers=ADMIN).status_code == 409
    assert api.get(url + "/content", headers=other_auth).status_code == 401
    assert api.get(url.replace(node, other) + "/content", headers=other_auth).status_code == 404
    assert api.post(report.replace(node, other), headers=other_auth, json=receipt).status_code == 404
    downloaded = api.get(url + "/content", headers=auth)
    assert downloaded.content == data and downloaded.headers["cache-control"] == "no-store"
    for invalid in (dict(receipt, version=2), dict(receipt, sha256="b" * 64)):
        assert api.post(report, headers=auth, json=invalid).status_code == 409
    done = api.post(report, headers=auth, json=receipt).raise_for_status().json()
    assert done["status"] == "APPLIED" and done["attempts"] == 2
    assert api.post(report, headers=auth, json=receipt).json() == done
    assert api.post(report, headers=auth, json=dict(receipt, code="INVALID_AUDIO")).status_code == 409
    assert api.get(url + "/content", headers=auth).status_code == 404
    assert api.get(url + "/preview", headers=ADMIN).content == data
    assert send(api, url, data).json() == done


def test_admin_browser_upload_and_cancellation(fleet):
    api, database, node, base, auth = fleet
    poll(api, base, auth)
    path = base.replace("/api/v1/", "/api/management/")
    url = path + "/" + str(uuid4())
    for role in ("operator", "admin"):
        secret = "sample-browser-pass"
        set_account(database, role, secret, role, [{"node_id": node, "can_write": True}] if role == "operator" else [])
        session = api.post("/api/management/login", headers={"Origin": ORIGIN},
                           json={"username": role, "password": secret}).raise_for_status().json()
        headers = {"Origin": ORIGIN, "X-CSRF-Token": session["csrf_token"]}
        assert send(api, url, wav(), {"Origin": ORIGIN}).status_code == 403
        assert send(api, url, wav(), dict(headers, Origin="https://other.test")).status_code == 403
        if role == "operator":
            assert send(api, url, wav(), headers).status_code == 403
            assert api.get(path).status_code == 403
    assert send(api, url, wav(), headers).json()["created_by"] == "admin"
    assert api.get(url + "/preview").content == wav()
    assert api.post(url + "/cancel").status_code == 403
    cancelled = api.post(url + "/cancel", headers=headers).json()
    assert cancelled["status"] == "CANCELLED"
    assert api.post(url + "/cancel", headers=headers).json() == cancelled
    assert poll(api, base, auth) is None
    assert send(api, path + "/" + str(uuid4()), wav(2), headers).json()["version"] == 2


def test_invalid_audio_and_streamed_limit(fleet):
    api, _, _, base, auth = fleet
    poll(api, base, auth)
    url = base + "/" + str(uuid4())
    assert api.put(url, headers=ADMIN, content=wav()).status_code == 415
    for invalid in (b"", b"not a sound", wav()[:-1], wav() + b"extra", wav(width=1), wav(channels=2),
                    wav(rate=7999), wav(rate=48001), wav(frames=80001), wav(frames=0),
                    wav().replace(b"data", b"text"), wav().replace(b"fmt ", b"fmt!")):
        assert send(api, url, invalid).status_code == 422
    assert send(api, url, iter([bytes(MAX_BYTES), b"x"])).status_code == 413
    assert not api.get(base, headers=ADMIN).json()["items"]
    assert send(api, url, wav(frames=80000)).json()["duration_ms"] == 10000


def test_one_concurrent_delivery_and_bounded_payloads(fleet):
    api, database, _, base, auth = fleet
    poll(api, base, auth)
    with ThreadPoolExecutor(max_workers=4) as workers:
        replies = list(workers.map(lambda _: send(api, base + "/" + str(uuid4()), wav()), range(4)))
    assert sorted(r.status_code for r in replies) == [200, 409, 409, 409]
    claim = poll(api, base, auth)
    first = base + "/" + claim["delivery_id"]
    api.post(first + "/result", headers=auth, json={"version": 1, "sha256": claim["sha256"],
                                                   "code": "VERIFIED"}).raise_for_status()
    for i in range(2, 15):
        url = base + "/" + str(uuid4())
        assert send(api, url, wav(i)).json()["version"] == i
        api.post(url + "/cancel", headers=ADMIN).raise_for_status()
    assert api.get(first + "/preview", headers=ADMIN).content == wav()
    assert len(api.get(base, headers=ADMIN).json()["items"]) == 10
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(payload), count(*) FROM prompt_files").fetchone() == (11, 14)


class Gateway:
    def __init__(self, api, auth):
        self.api, self.auth = api, auth
        self.fault = None
        self.downloads = 0

    def post(self, path, body):
        result = self.api.post(path, headers=self.auth, json=body).raise_for_status().json()
        if self.fault == "lost_ack" and path.endswith("/result"):
            raise ProtocolError("network down after server commit")
        return result

    def download(self, path, limit):
        self.downloads += 1
        data = self.api.get(path, headers=self.auth).raise_for_status().content
        assert len(data) <= limit
        if self.fault == "offline":
            raise ProtocolError("network down during download")
        return data[:-1] + b"!" if self.fault == "corrupt" else data


def test_offline_download_crash_ack_corruption_and_rollback(fleet, tmp_path):
    api, _, node, base, auth = fleet
    client = Gateway(api, auth)
    state = tmp_path / "bike.sqlite"
    with closing(sqlite3.connect(state)) as db:
        bike = BikePrompt(db, node)
        bike.sync(client)
        assert bike.unlock() is None
        send(api, base + "/" + str(uuid4()), wav()).raise_for_status()
        client.fault = "offline"
        with pytest.raises(ProtocolError):
            bike.sync(client)
        assert bike.installed() is None
    with closing(sqlite3.connect(state)) as db:
        bike = BikePrompt(db, node)
        client.fault = "lost_ack"
        with pytest.raises(ProtocolError):
            bike.sync(client)
        assert bike.unlock() == wav()[44:]
    with closing(sqlite3.connect(state)) as db:
        bike = BikePrompt(db, node)
        client.fault = None
        bike.sync(client)
        assert client.downloads == 2
        report = api.get(base, headers=ADMIN).json()
        assert report["installed"]["plays"] == 1 and report["items"][0]["attempts"] == 2
        send(api, base + "/" + str(uuid4()), wav(2)).raise_for_status()
        client.fault = "corrupt"
        bike.sync(client)
        failed = api.get(base, headers=ADMIN).json()["items"][0]
        assert failed["status"] == "FAILED" and failed["code"] == "HASH_MISMATCH"
        assert bike.installed()["version"] == 1 and bike.unlock() == wav()[44:]
        client.fault = None
        for version, sample in [(3, 3), (4, 1)]:
            send(api, base + "/" + str(uuid4()), wav(sample)).raise_for_status()
            bike.sync(client)
            assert bike.installed()["version"] == version and bike.installed()["plays"] == 0
            assert bike.unlock() == wav(sample)[44:]
        assert db.execute("SELECT COUNT(*) FROM prompt_receipts WHERE acknowledged=1").fetchone()[0] == 4


def test_malformed_manifest_stale_version_and_atomic_receipt(fleet):
    _, _, node, _, _ = fleet
    with closing(sqlite3.connect(":memory:")) as db:
        bike = BikePrompt(db, node)
        item = dict(node_id=node, status="CLAIMED", version=2, sha256=sha256(wav()).hexdigest(),
                    delivery_id=str(uuid4()), size=len(wav()))
        for manifest in (dict(item, node_id=str(uuid4())), dict(item, delivery_id="../other"),
                         dict(item, version=True), dict(item, size=MAX_BYTES+1), dict(item, status="PENDING")):
            with pytest.raises(ProtocolError):
                bike.apply(manifest, wav())
        db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON prompt_receipts
                      BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            bike.apply(item, wav())
        assert bike.installed() is None
        db.execute("DROP TRIGGER fail_insert")
        bike.apply(item, wav())
        bike.unlock()
        bike.apply(item, wav())
        assert bike.installed()["plays"] == 1
        with pytest.raises(ProtocolError):
            bike.apply(dict(item, version=3), wav())
        bike.apply(dict(item, version=1, delivery_id=str(uuid4())), wav())
        invalid = b"!" * len(wav())
        bike.apply(dict(item, version=3, delivery_id=str(uuid4()), sha256=sha256(invalid).hexdigest()), invalid)
        assert bike.installed()["version"] == 2
        assert db.execute("SELECT code FROM prompt_receipts ORDER BY version").fetchall() == [
            ("STALE_VERSION",), ("VERIFIED",), ("INVALID_AUDIO",)]
