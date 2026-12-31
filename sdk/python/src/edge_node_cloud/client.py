from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.sync.client import reconnect


class CloudError(Exception):
    """A transport, API or stream error. A failed write request may have reached the cloud."""

    def __init__(self, code: str, *, status: int | None = None, close_code: int | None = None):
        self.code = code
        self.status = status
        self.close_code = close_code
        message = code if status is None else f"{code} (HTTP {status})"
        if close_code is not None:
            message += f" (WebSocket {close_code})"
        super().__init__(message)


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value) or int(value) >= 2**64:
        raise ValueError("Expected a uint64 decimal string.")
    return str(int(value))


def _uuid(value: str | UUID) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValueError("Expected a UUID.") from None


def _history_cursor(value: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}", value)
            or int(value) > 2**63 - 1):
        raise ValueError("Expected a nonnegative decimal event cursor.")
    return str(int(value))


def _history_time(value: datetime | str) -> datetime:
    try:
        instant = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(instant, datetime) and instant.utcoffset() is not None:
            return instant.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ValueError("Expected a timezone-aware ISO 8601 timestamp or datetime.")


def _valid_event(event):
    """Check a v1 reading before it reaches a callback or a durable checkpoint."""
    if not isinstance(event, dict):
        return False
    try:
        value = event["value"]
        return (event["type"] == "telemetry" and event["spec_version"] == "1.0"
                and _uuid(event["node_id"]) == event["node_id"]
                and _identifier(event["device_id"]) == event["device_id"]
                and _identifier(event["point_id"]) == event["point_id"]
                and _history_cursor(event["event_id"]) == event["event_id"] != "0"
                and isinstance(event["name"], str) and bool(event["name"].strip())
                and (event.get("unit") is None or isinstance(event["unit"], str))
                and event["quality"] in ("NORMAL", "ERROR", "LOST")
                and (type(value) in (str, int, bool) or type(value) is float and math.isfinite(value))
                and all(isinstance(event[key], str) and _history_time(event[key])
                        for key in ("observed_at", "received_at")))
    except (KeyError, ValueError, TypeError):
        return False


def _validate_history_page(page, *, node_id, device_id, point_id, after, through, limit):
    """Protect consumer checkpoints against inconsistent cursor envelopes."""
    invalid = CloudError("INVALID_RESPONSE")
    try:
        upper = _history_cursor(page.get("through"))
        next_cursor = _history_cursor(page.get("next_cursor"))
        events = page.get("events")
        has_more = page.get("has_more")
        if (upper != page["through"] or next_cursor != page["next_cursor"]
                or (through is not None and upper != through)
                or int(upper) < int(after) or not isinstance(events, list)
                or len(events) > limit or type(has_more) is not bool):
            raise invalid
        previous = int(after)
        for event in events:
            if not _valid_event(event):
                raise invalid
            event_id = _history_cursor(event.get("event_id"))
            if (event_id != event["event_id"] or not previous < int(event_id) <= int(upper)
                    or event.get("type") != "telemetry" or event.get("spec_version") != "1.0"
                    or event.get("node_id") != node_id
                    or (device_id is not None
                        and (event.get("device_id"), event.get("point_id")) != (device_id, point_id))):
                raise invalid
            previous = int(event_id)
        if has_more:
            if not events or int(next_cursor) != previous or previous >= int(upper):
                raise invalid
        elif next_cursor != upper:
            raise invalid
    except ValueError:
        raise invalid from None
    return page


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _origin(url: str):
    try:
        parts = urlsplit(url)
        if (parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
                and parts.path in {"", "/"} and not any(c in url for c in ("?", "#", "\\", "%"))
                and not any(ord(c) <= 32 or ord(c) == 127 for c in url)
                and (parts.port is None or parts.port > 0)
                and (parts.scheme == "https" or _loopback(parts.hostname))):
            return parts
    except ValueError:
        pass
    raise ValueError("Expected an HTTPS origin, or HTTP on loopback.")


# Frame-level debug logging would include the authentication message.
_wire_logger = logging.Logger("edge_node_cloud.websocket")
_wire_logger.disabled = True


class _SingleOriginHandshake(reconnect):
    # websockets 17.4 normally follows HTTP redirects during connect(). Our
    # application sends its credential after the upgrade, so reject every redirect.
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


class Subscription(Iterator[dict]):
    """A live subscription. Use as a context manager to release its connection."""

    def __init__(self, handshake: _SingleOriginHandshake, targets):
        self._targets = {(t["node_id"], t["device_id"], t["point_id"]) for t in targets}
        self._handshake = handshake
        self._connection = handshake.__enter__()
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if not self._closed:
            self._closed = True
            self._handshake.__exit__(None, None, None)

    def _frame(self, timeout: float | None) -> dict:
        try:
            raw = self._connection.recv(timeout=timeout)
        except TimeoutError:
            # An idle live stream is valid. The caller may receive again.
            raise CloudError("TIMEOUT") from None
        except ConnectionClosed as error:
            raise CloudError("STREAM_CLOSED", close_code=error.rcvd.code if error.rcvd else 1006) from None
        except OSError:
            raise CloudError("TRANSPORT_ERROR") from None
        try:
            frame = json.loads(raw) if isinstance(raw, str) else None
        except (ValueError, RecursionError):
            frame = None
        if not isinstance(frame, dict):
            raise CloudError("INVALID_RESPONSE")
        if frame.get("type") == "error":
            # Don't echo arbitrary text supplied by a proxy or broken service.
            code = frame.get("code")
            known = {"CONNECTION_LIMIT", "AUTHENTICATION_FAILED", "ACCESS_DENIED",
                     "INVALID_MESSAGE", "MESSAGE_TOO_LARGE", "HANDSHAKE_TIMEOUT",
                     "RATE_LIMIT", "STREAM_GAP", "SLOW_CONSUMER"}
            raise CloudError(code if isinstance(code, str) and code in known else "STREAM_ERROR")
        return frame

    def recv(self, timeout: float | None = None) -> dict:
        """Wait for one new v1 telemetry event; a TIMEOUT leaves the stream open."""
        if self._closed:
            raise CloudError("STREAM_CLOSED")
        try:
            event = self._frame(timeout)
            if (not _valid_event(event)
                    or (event["node_id"], event["device_id"], event["point_id"]) not in self._targets):
                raise CloudError("INVALID_RESPONSE")
            return event
        except CloudError as error:
            if error.code != "TIMEOUT":
                self.close()
            raise

    def __next__(self):
        if self._closed:
            raise StopIteration
        return self.recv()


class CloudClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 10):
        self._origin = _origin(base_url)
        if not isinstance(api_key, str) or not api_key or not all(33 <= ord(c) <= 126 for c in api_key):
            raise ValueError("Expected an API key without whitespace or control characters.")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Timeout must be finite and positive.")
        self._key = api_key
        self._timeout = timeout

    def _request(self, method: str, path: str, *, body: dict | None = None, collection=False):
        connection_type = (http.client.HTTPSConnection if self._origin.scheme == "https"
                           else http.client.HTTPConnection)
        connection = connection_type(self._origin.hostname, self._origin.port, timeout=self._timeout)
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            # One attempt, to the configured origin only. Never follow a redirect.
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise CloudError("HTTP_ERROR", status=response.status)
            result = json.loads(response.read())
        except TimeoutError:
            raise CloudError("TIMEOUT") from None
        except (OSError, http.client.HTTPException):
            raise CloudError("TRANSPORT_ERROR") from None
        except (ValueError, RecursionError):
            raise CloudError("INVALID_RESPONSE") from None
        finally:
            connection.close()
        if collection:
            if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
                raise CloudError("INVALID_RESPONSE")
        elif not isinstance(result, dict):
            raise CloudError("INVALID_RESPONSE")
        return result

    def list_nodes(self) -> list[dict]:
        return self._request("GET", "/api/nodes", collection=True)

    def list_alarm_events(self, node_id: str | UUID, *, after: str = "0", limit: int = 100) -> list[dict]:
        """Read durable alarm transitions in order, starting after the given transition ID."""
        if (not isinstance(after, str) or not re.fullmatch(r"[0-9]{1,19}", after)
                or int(after) > 2**63 - 1):
            raise ValueError("Expected a nonnegative decimal alarm transition ID.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Limit must be an integer between 1 and 100.")
        query = urlencode({"after": after, "limit": limit})
        return self._request("GET", f"/api/v1/nodes/{_uuid(node_id)}/alarm-events?{query}", collection=True)

    def list_points(self, node_id: str | UUID) -> list[dict]:
        """Include idle points and points configured before their first sample."""
        return self._request("GET", f"/api/v1/nodes/{_uuid(node_id)}/points", collection=True)

    def query_telemetry(self, node_id: str | UUID, *, device_id: str | None = None,
                        point_id: str | None = None, limit: int = 20, order_by: str = "event_id") -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Limit must be an integer between 1 and 100.")
        if (device_id is None) != (point_id is None):
            raise ValueError("Supply device_id and point_id together.")
        params = {"limit": str(limit)}
        if order_by not in ("event_id", "observed_at") or (order_by == "observed_at" and device_id is None):
            raise ValueError("Use event_id or observed_at with a specific device and point.")
        if order_by == "observed_at":
            params["order_by"] = order_by
        if device_id is not None:
            params.update(device_id=_identifier(device_id), point_id=_identifier(point_id))
        node = _uuid(node_id)
        path = f"/api/v1/nodes/{node}/telemetry?{urlencode(params)}"
        events = self._request("GET", path, collection=True)
        if len(events) > limit or any(
            not _valid_event(event) or event["node_id"] != node
            or (device_id is not None and (event["device_id"], event["point_id"])
                != (params["device_id"], params["point_id"])) for event in events
        ):
            raise CloudError("INVALID_RESPONSE")
        return events

    def get_history_page(self, node_id: str | UUID, *, after: str = "0",
                         through: str | None = None, device_id: str | None = None,
                         point_id: str | None = None, limit: int = 100,
                         observed_from: datetime | str | None = None,
                         observed_before: datetime | str | None = None) -> dict:
        """Read one bounded, ascending page of authorized telemetry.

        Keep the returned through and identical filters for the next page. Persist
        next_cursor only after committing the page's events; omit through when
        starting a new snapshot.
        """
        node = _uuid(node_id)
        after = _history_cursor(after)
        through = _history_cursor(through) if through is not None else None
        if through is not None and int(after) > int(through):
            raise ValueError("after must not exceed through.")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Limit must be an integer between 1 and 1000.")
        if (device_id is None) != (point_id is None):
            raise ValueError("Supply device_id and point_id together.")
        params = {"after": after, "limit": str(limit)}
        if through is not None:
            params["through"] = through
        if device_id is not None:
            device_id, point_id = _identifier(device_id), _identifier(point_id)
            params.update(device_id=device_id, point_id=point_id)
        start = _history_time(observed_from) if observed_from is not None else None
        end = _history_time(observed_before) if observed_before is not None else None
        if start is not None and end is not None and start >= end:
            raise ValueError("observed_from must be earlier than observed_before.")
        if start is not None:
            params["observed_from"] = start.isoformat()
        if end is not None:
            params["observed_before"] = end.isoformat()
        page = self._request("GET", f"/api/v1/nodes/{node}/telemetry/history?{urlencode(params)}")
        return _validate_history_page(page, node_id=node, device_id=device_id, point_id=point_id,
                                      after=after, through=through, limit=limit)

    def create_command(self, node_id: str | UUID, *, command_id: str | UUID, device_id: str,
                       point_id: str, value: bool | int | float | str, ttl_seconds: int = 60) -> dict:
        """Submit once. Retain command_id and use get_command after an ambiguous response."""
        if type(value) not in (bool, int, float, str):
            raise ValueError("Expected a scalar command value.")
        if type(ttl_seconds) is not int or not 5 <= ttl_seconds <= 3600:
            raise ValueError("TTL must be an integer between 5 and 3600 seconds.")
        body = {"command_id": _uuid(command_id), "kind": "write_tag",
                "collector_id": _identifier(device_id), "tag_id": _identifier(point_id),
                "value": value, "ttl_seconds": ttl_seconds}
        return self._request("POST", f"/api/nodes/{_uuid(node_id)}/commands", body=body)

    def get_command(self, node_id: str | UUID, command_id: str | UUID) -> dict:
        return self._request("GET", f"/api/nodes/{_uuid(node_id)}/commands/{_uuid(command_id)}")

    def get_command_state(self, node_id: str | UUID, device_id: str, point_id: str) -> dict:
        """Read this point's write grant, unresolved blocker and 10 most recent commands."""
        path = (f"/api/v1/nodes/{_uuid(node_id)}/devices/{_identifier(device_id)}"
                f"/points/{_identifier(point_id)}/command-state")
        return self._request("GET", path)

    def subscribe(self, targets: Iterable[Mapping[str, str]]) -> Subscription:
        """Return after the server acknowledges a live-only subscription; no replay or reconnect."""
        normalized = [
            {"node_id": _uuid(t["node_id"]), "device_id": _identifier(t["device_id"]),
             "point_id": _identifier(t["point_id"])} for t in targets
        ]
        if not 1 <= len(normalized) <= 20 or len({tuple(t.values()) for t in normalized}) != len(normalized):
            raise ValueError("Supply between 1 and 20 distinct subscription targets.")
        origin = self._origin
        secure = origin.scheme == "https"
        url = f"{'wss' if secure else 'ws'}://{origin.netloc}/api/v1/stream"
        try:
            # Enter once and close with the subscription; iteration would enable reconnect.
            subscription = Subscription(_SingleOriginHandshake(
                url, proxy=None, logger=_wire_logger, open_timeout=self._timeout, close_timeout=self._timeout,
            ), normalized)
            try:
                subscription._connection.send(json.dumps({"type": "authenticate", "api_key": self._key}))
                subscription._connection.send(json.dumps({"type": "subscribe", "targets": normalized}))
                ack = subscription._frame(self._timeout)
                if (ack.get("type") != "subscribed" or ack.get("spec_version") != "1.0"
                        or ack.get("mode") != "live" or ack.get("targets") != normalized):
                    raise CloudError("INVALID_RESPONSE")
                return subscription
            except BaseException:
                subscription.close()
                raise
        except TimeoutError:
            raise CloudError("TIMEOUT") from None
        except InvalidStatus as error:
            raise CloudError("HTTP_ERROR", status=error.response.status_code) from None
        except ConnectionClosed as error:
            raise CloudError("STREAM_CLOSED", close_code=error.rcvd.code if error.rcvd else 1006) from None
        except (OSError, InvalidHandshake):
            raise CloudError("TRANSPORT_ERROR") from None
