"""Durable container credential provisioning against the actual application."""

import asyncio
import os
import secrets

from fastapi.testclient import TestClient
import pytest

from app import browser_accounts
from app.config import Settings
from app.main import create_app
from deployment import cloud, edge, provision
from deployment.common import DeploymentError, ORIGIN, Paths, ensure_admin_token, read_json


@pytest.fixture
def live(tmp_path):
    paths = Paths(tmp_path)
    admin = ensure_admin_token(paths)
    with TestClient(create_app(Settings(admin_token=admin, database_path=paths.database))) as client:
        def api(path, token, body=None, *, method=None):
            result = client.request(method or ("POST" if body is not None else "GET"), path,
                                    headers={"Authorization": f"Bearer {token}"}, json=body)
            if not result.is_success:
                raise DeploymentError(f"HTTP {result.status_code}")
            return result.json()

        yield paths, admin, api


def test_cloud_secret_is_stable_and_missing_secret_for_existing_database_fails(tmp_path):
    paths = Paths(tmp_path)
    first = ensure_admin_token(paths)
    assert len(first) == 43 and ensure_admin_token(paths) == first
    if os.name == "posix":
        assert paths.admin_token.stat().st_mode & 0o777 == 0o600
    env = cloud.environment(paths, {"CLOUD_PUBLIC_PORT": "19000", "CLOUD_ADMIN_TOKEN": "ignored"})
    assert env["CLOUD_ADMIN_TOKEN"] == first
    assert env["CLOUD_DB_PATH"] == str(paths.database)
    assert env["CLOUD_STREAM_ALLOWED_ORIGINS"] == "http://127.0.0.1:19000,http://localhost:19000"
    paths.database.parent.mkdir()
    paths.database.touch()
    paths.admin_token.unlink()
    with pytest.raises(DeploymentError, match="restore its secret volume"):
        ensure_admin_token(paths)
    assert not paths.admin_token.exists()


def test_provision_is_idempotent_and_respects_manual_changes(live):
    paths, admin, api = live
    unrelated = api("/api/nodes", admin, {"name": "Unrelated"})
    initial = provision.provision(paths, api)
    access = provision.show_access(paths)
    assert set(access) == {"admin_username", "admin_password", "viewer_api_key"}
    assert initial["complete"] and len(set(initial["nodes"].values())) == 2
    assert {n["node_id"] for n in api("/api/nodes", access["viewer_api_key"])} == set(initial["nodes"].values())
    assert unrelated["node_id"] not in initial["nodes"].values()
    key = api("/api/api-keys", admin)[0]
    assert key["role"] == "viewer" and len(key["grants"]) == 4
    assert all(g["collector_id"] == "101" and not g["can_write"] for g in key["grants"])
    session = browser_accounts.login(paths.database, access["admin_username"], access["admin_password"])
    assert session and session.principal.role == "admin"
    pump = initial["nodes"]["pump"]
    alarms = f"/api/v1/nodes/{pump}/alarm-rules"
    assert api(alarms, admin)[0]["high"] == 30.0
    api(alarms + "/101/1001", admin, {"high": 45.0, "recovery": 40.0, "unit": "°C"}, method="PUT")

    saved_files = {kind: paths.node(kind).read_bytes() for kind in initial["nodes"]}
    assert provision.provision(paths, api) == initial
    assert browser_accounts.lookup_session(paths.database, session.token) is not None
    assert api(alarms, admin)[0]["high"] == 45.0

    # The saved access bundle is initial access information, not a password
    # reset mechanism or a way to resurrect revoked credentials.
    changed_password = secrets.token_urlsafe(32)
    browser_accounts.set_account(paths.database, access["admin_username"], changed_password, "admin")
    api(f"/api/api-keys/{key['key_id']}/revoke", admin, {})
    assert provision.provision(paths, api) == initial
    assert len(api("/api/nodes", admin)) == 3
    assert len(api("/api/api-keys", admin)) == 1
    assert api("/api/api-keys", admin)[0]["revoked_at"] is not None
    assert browser_accounts.login(paths.database, access["admin_username"], changed_password)
    assert browser_accounts.login(paths.database, access["admin_username"], access["admin_password"]) is None
    for kind, content in saved_files.items():
        assert paths.node(kind).read_bytes() == content
        spec, env = edge.launch_spec(kind, paths, {"CLOUD_ADMIN_TOKEN": admin, "OTHER": "kept"})
        assert env["CLOUD_URL"] == ORIGIN and env["CLOUD_NODE_ID"] == initial["nodes"][kind]
        assert env["CLOUD_NODE_TOKEN"] == read_json(paths.node(kind))["node_token"]
        assert env["CLOUD_NODE_TOKEN"] not in spec and "CLOUD_ADMIN_TOKEN" not in env
        assert env["OTHER"] == "kept"
        if kind == "pump":
            assert str(paths.pump_state) in spec
        else:
            assert str(paths.bike_state) in spec
    if os.name == "posix":
        assert all(path.stat().st_mode & 0o777 == 0o600
                   for path in (paths.access, paths.node("pump"), paths.node("bike")))


def test_interrupted_account_setup_reuses_saved_password(live, monkeypatch):
    paths, admin, api = live
    original = provision.ensure_viewer

    def interrupted(*_):
        raise DeploymentError("simulated interruption before viewer creation")

    monkeypatch.setattr(provision, "ensure_viewer", interrupted)
    with pytest.raises(DeploymentError, match="interruption"):
        provision.provision(paths, api)
    saved = read_json(paths.access)
    assert saved["account_initialized"] is True and saved["complete"] is False
    with pytest.raises(DeploymentError, match="not ready"):
        provision.show_access(paths)
    monkeypatch.setattr(provision, "ensure_viewer", original)
    finished = provision.provision(paths, api)
    assert finished["complete"] and finished["admin_password"] == saved["admin_password"]
    assert finished["nodes"] == saved["nodes"] and len(api("/api/nodes", admin)) == 2


def test_registration_without_saved_response_fails_closed_instead_of_duplicating(live):
    paths, admin, api = live

    def interrupted(path, token, body=None, *, method=None):
        result = api(path, token, body, method=method)
        if path == "/api/nodes" and body is not None:
            raise DeploymentError("simulated response loss")
        return result

    with pytest.raises(DeploymentError, match="response loss"):
        provision.provision(paths, interrupted)
    assert len(api("/api/nodes", admin)) == 1 and not paths.node("pump").exists()
    with pytest.raises(DeploymentError, match="credential is missing"):
        provision.provision(paths, api)
    assert len(api("/api/nodes", admin)) == 1


def test_missing_node_volume_fails_closed(live):
    paths, admin, api = live
    provision.provision(paths, api)
    paths.node("bike").unlink()
    with pytest.raises(DeploymentError, match="credential volume is missing"):
        provision.provision(paths, api)
    assert len(api("/api/nodes", admin)) == 2


def test_unowned_browser_account_is_preserved(live):
    paths, admin, api = live
    password = secrets.token_urlsafe(32)
    browser_accounts.set_account(paths.database, provision.ADMIN_USERNAME, password, "admin")
    with pytest.raises(DeploymentError, match="will not be overwritten"):
        provision.provision(paths, api)
    assert api("/api/nodes", admin) == []
    assert browser_accounts.login(paths.database, provision.ADMIN_USERNAME, password)


def test_relay_preserves_bytes_and_half_close():
    async def exercise():
        request = b"GET /manage HTTP/1.1\r\nHost: localhost:19000\r\nOrigin: http://localhost:19000\r\n\r\n"
        response = b"HTTP/1.1 101 Switching Protocols\r\n\r\n"
        frame = bytes(range(256))

        async def upstream(reader, writer):
            try:
                assert await reader.readexactly(len(request)) == request
                writer.write(response)
                await writer.drain()
                assert await reader.read() == frame
                writer.write(frame[::-1])
                await writer.drain()
                writer.write_eof()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            async with cloud.relay("127.0.0.1", 0, "127.0.0.1", port) as forwarder:
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", forwarder.sockets[0].getsockname()[1])
                try:
                    writer.write(request)
                    await writer.drain()
                    assert await reader.readexactly(len(response)) == response
                    writer.write(frame)
                    await writer.drain()
                    writer.write_eof()
                    assert await reader.read() == frame[::-1]
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


def test_relay_shutdown_closes_open_connections():
    async def exercise():
        started = asyncio.Event()
        finished = asyncio.Event()

        async def upstream(reader, writer):
            started.set()
            try:
                await reader.read()
            except OSError:
                pass
            finally:
                writer.close()
                await asyncio.gather(writer.wait_closed(), return_exceptions=True)
                finished.set()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            async with cloud.relay("127.0.0.1", 0, "127.0.0.1", port) as forwarder:
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", forwarder.sockets[0].getsockname()[1])
                await started.wait()
            try:
                assert await reader.read() == b""
            except ConnectionResetError:
                pass
            finally:
                writer.close()
                await asyncio.gather(writer.wait_closed(), return_exceptions=True)
            await finished.wait()

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))
