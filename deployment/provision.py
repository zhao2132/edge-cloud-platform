"""Provision persistent simulated node and browser credentials once."""

import argparse
from contextlib import contextmanager
import http.client
import json
import os
import secrets
import sqlite3
import sys

from .common import (DeploymentError, Paths, TOKEN, canonical_node_id,
                     read_admin_token, read_json, validate_node, write_json)


NODE_NAMES = {"pump": "Docker demo · Pump station", "bike": "Docker demo · Bicycle gateway"}
ADMIN_USERNAME = "docker-demo-admin"
VIEWER_NAME = "Docker demo viewer"


def request(path, token, body=None, *, method=None):
    """Call the shared loopback server; never expose response bodies or tokens in errors."""
    connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=10)
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    try:
        connection.request(method or ("POST" if body is not None else "GET"), path, data, headers)
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise DeploymentError(f"Cloud request {path} returned HTTP {response.status}.")
        payload = response.read(4 * 1024 * 1024 + 1)
        if len(payload) > 4 * 1024 * 1024:
            raise DeploymentError("Unexpected oversized cloud response.")
        return json.loads(payload)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise DeploymentError(f"Cloud request {path} failed.") from None
    finally:
        connection.close()


def ensure_node(paths, kind, admin, api):
    path = paths.node(kind)
    existing = api("/api/nodes", admin)
    if path.exists():
        node = validate_node(read_json(path))
        node_id = canonical_node_id(node["node_id"])
        if not any(row["node_id"] == node_id for row in existing):
            raise DeploymentError(f"Saved {kind} node is absent from the cloud; restore matching volumes.")
        api(f"/api/nodes/{node_id}/heartbeat", node["node_token"], {})
        return node
    if any(row["name"] == NODE_NAMES[kind] for row in existing):
        raise DeploymentError(f"Cloud already has a deployment {kind} node but its credential is missing; restore its volume.")
    created = api("/api/nodes", admin, {"name": NODE_NAMES[kind]})
    node = {"version": 1, "node_id": canonical_node_id(created["node_id"]),
            "node_token": created["node_token"]}
    if kind == "pump":
        node["alarm_initialized"] = False
    validate_node(node)
    write_json(path, node, create=True)
    api(f"/api/nodes/{node['node_id']}/heartbeat", node["node_token"], {})
    return node


def ensure_initial_alarm(paths, pump, admin, api):
    if pump.get("alarm_initialized") is True:
        return
    base = f"/api/v1/nodes/{canonical_node_id(pump['node_id'])}/alarm-rules"
    existing = api(base + "?device_id=101&point_id=1001", admin)
    if not isinstance(existing, list):
        raise DeploymentError("Unexpected alarm configuration response.")
    if not existing:
        api(base + "/101/1001", admin,
            {"high": 30.0, "recovery": 28.0, "unit": "°C"}, method="PUT")
    # A later administrator edit is preserved, including after a service restart.
    pump["alarm_initialized"] = True
    write_json(paths.node("pump"), pump)


def account_role(database, username):
    from app.database import connect

    with connect(database) as db:
        row = db.execute("SELECT role FROM browser_accounts WHERE username = ?", (username,)).fetchone()
    return row["role"] if row else None


def validate_access(data):
    password = data.get("admin_password")
    nodes = data.get("nodes")
    key = data.get("viewer_api_key")
    key_id = data.get("viewer_key_id")
    if (data.get("version") != 1 or data.get("admin_username") != ADMIN_USERNAME
            or not isinstance(password, str) or not TOKEN.fullmatch(password)
            or not isinstance(nodes, dict) or set(nodes) != set(NODE_NAMES)
            or type(data.get("account_initialized")) is not bool
            or type(data.get("complete")) is not bool
            or (data["complete"] and (not data["account_initialized"] or key is None))
            or (key is None) != (key_id is None)):
        raise DeploymentError("Invalid saved demo access file.")
    for value in nodes.values():
        canonical_node_id(value)
    if key is not None:
        if not isinstance(key, str) or not key.startswith("enk_") or not TOKEN.fullmatch(key[4:]):
            raise DeploymentError("Invalid saved demo viewer key.")
        canonical_node_id(key_id)
    return data


def ensure_account(paths, access):
    from app.browser_accounts import login, revoke_session, set_account

    username, password = access["admin_username"], access["admin_password"]
    role = account_role(paths.database, username)
    if role is None:
        if access["account_initialized"]:
            raise DeploymentError("Saved demo browser account is absent; restore the matching cloud and access volumes.")
        set_account(paths.database, username, password, "admin")
    elif role != "admin":
        raise DeploymentError("Existing demo browser account has a different role; it will not be overwritten.")
    # An interrupted bootstrap can already have created this account. Verify its
    # password rather than calling set_account again and invalidating sessions.
    session = login(paths.database, username, password)
    if session is None:
        raise DeploymentError("Saved browser password does not match the account; it will not be reset.")
    try:
        if session.principal.role != "admin":
            raise DeploymentError("Saved browser account does not have administrator permissions.")
    finally:
        revoke_session(paths.database, session.token)
    if not access["account_initialized"]:
        access["account_initialized"] = True
        write_json(paths.access, access)


def grant_targets(grants):
    return {(canonical_node_id(grant["node_id"]), grant.get("collector_id"),
             grant.get("tag_id"), grant.get("can_write", False)) for grant in grants}


def ensure_viewer(paths, access, admin, api):
    grants = [{"node_id": node, "collector_id": "101", "tag_id": point}
              for node in access["nodes"].values() for point in ("1001", "1002")]
    keys = api("/api/api-keys", admin)
    if access["viewer_api_key"] is None:
        if any(row["name"] == VIEWER_NAME for row in keys):
            raise DeploymentError("A deployment viewer key already exists but its saved secret is missing; it will not be replaced.")
        created = api("/api/api-keys", admin, {"name": VIEWER_NAME, "role": "viewer", "grants": grants})
        access["viewer_key_id"] = canonical_node_id(created["key_id"])
        access["viewer_api_key"] = created["api_key"]
        validate_access(access)
        write_json(paths.access, access)
        keys = [created]
    row = next((key for key in keys if key["key_id"] == access["viewer_key_id"]), None)
    if (row is None or row["role"] != "viewer"
            or row.get("revoked_at") is not None or row.get("expires_at") is not None
            or grant_targets(row["grants"]) != grant_targets(grants)):
        raise DeploymentError("Saved demo viewer key is missing, revoked, expired or has a different scope.")
    view = api("/api/nodes", access["viewer_api_key"])
    if {node["node_id"] for node in view} != set(access["nodes"].values()):
        raise DeploymentError("Saved demo viewer key has unexpected node access.")


def provision(paths, api=request):
    admin = read_admin_token(paths)
    access = validate_access(read_json(paths.access)) if paths.access.exists() else None
    if access is not None:
        if any(not paths.node(kind).exists() for kind in NODE_NAMES):
            raise DeploymentError("A saved node credential volume is missing; restore the matching volumes.")
    elif account_role(paths.database, ADMIN_USERNAME) is not None:
        raise DeploymentError("The demo browser username already exists without owned credentials; it will not be overwritten.")

    nodes = {kind: ensure_node(paths, kind, admin, api) for kind in NODE_NAMES}
    node_ids = {kind: canonical_node_id(node["node_id"]) for kind, node in nodes.items()}
    if len(set(node_ids.values())) != len(node_ids):
        raise DeploymentError("The two deployment credential files identify the same node.")
    if access is not None and access["nodes"] != node_ids:
        raise DeploymentError("Saved node identities do not match demo access; restore the matching volumes.")
    ensure_initial_alarm(paths, nodes["pump"], admin, api)

    if access is None:
        # Persist the chosen password before account creation so that an
        # interrupted bootstrap can resume without rotating unknown credentials.
        access = {"version": 1, "admin_username": ADMIN_USERNAME,
                  "admin_password": secrets.token_urlsafe(32), "account_initialized": False, "complete": False,
                  "nodes": node_ids, "viewer_key_id": None, "viewer_api_key": None}
        write_json(paths.access, access, create=True)
    if not access["complete"]:
        ensure_account(paths, access)
        ensure_viewer(paths, access, admin, api)
        access["complete"] = True
        write_json(paths.access, access)
    # After bootstrap, normal administrator actions such as changing the
    # browser password or revoking the viewer key must survive restarts.
    # Initial access credentials can consequently become stale.
    return access


@contextmanager
def exclusive_provision(paths):
    """Serialize repeat provision commands against the same named volume."""
    import fcntl

    paths.access.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(paths.access.parent / ".provision.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def show_access(paths):
    access = validate_access(read_json(paths.access))
    if not access["complete"]:
        raise DeploymentError("Demo access is not ready; finish provisioning first.")
    # Display only the local browser and viewer credentials, never the cloud's
    # administrator API token or private simulator credentials.
    return {key: access[key] for key in ("admin_username", "admin_password", "viewer_api_key")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show-access", action="store_true", help="explicitly reveal local demo access credentials")
    args = parser.parse_args()
    paths = Paths()
    try:
        if args.show_access:
            print(json.dumps(show_access(paths), indent=2))
        else:
            with exclusive_provision(paths):
                provision(paths)
            print("Persistent demo nodes and local access are ready.", flush=True)
    except DeploymentError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        print("Unable to provision the deployment; check persistent volume consistency and cloud availability.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
