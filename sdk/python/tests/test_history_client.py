"""History checkpoints must remain exact and tied to the original request."""

from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from edge_node_cloud import CloudClient, CloudError


NODE = "0c4427f7-5d9b-4f4b-a88e-70a28ddbf5c1"
TARGET = {"node_id": NODE, "device_id": "18446744073709551615", "point_id": "1001"}
AFTER = "9007199254740993"
UPPER = "9223372036854775807"


def event(event_id, **changes):
    return {"type": "telemetry", "spec_version": "1.0", **TARGET, "event_id": event_id,
            "name": "vibration", "value": 2.4, "quality": "NORMAL", "unit": "mm/s",
            "observed_at": "2026-12-03T10:00:00Z", "received_at": "2026-12-03T10:00:01Z",
            **changes}


def test_history_query_and_checkpoint_envelope():
    client = CloudClient("http://127.0.0.1", "test-key")
    last = "9007199254740995"
    page = {"events": [event(last)], "next_cursor": last, "through": UPPER, "has_more": True}
    final = {"events": [], "next_cursor": UPPER, "through": UPPER, "has_more": False}
    options = {"device_id": TARGET["device_id"], "point_id": "01001", "limit": 1000,
               "observed_from": "2026-12-03T03:00:00.123456-06:00",
               "observed_before": datetime(2026, 12, 4, tzinfo=timezone.utc)}
    with patch.object(client, "_request", side_effect=[page, final]) as request:
        assert client.get_history_page(NODE, after=AFTER, **options) == page
        assert client.get_history_page(NODE, after=last, through=UPPER, **options) == final
        first, second = request.call_args_list
    for call in (first, second):
        method, path = call.args
        assert method == "GET"
        parsed = urlsplit(path)
        assert parsed.path == f"/api/v1/nodes/{NODE}/telemetry/history"
        params = parse_qs(parsed.query)
        assert params["device_id"] == [TARGET["device_id"]]
        assert params["point_id"] == ["1001"]
        assert params["observed_from"] == ["2026-12-03T09:00:00.123456+00:00"]
        assert params["observed_before"] == ["2026-12-04T00:00:00+00:00"]
        assert params["limit"] == ["1000"]
    assert parse_qs(urlsplit(first.args[1]).query)["after"] == [AFTER]
    assert "through" not in parse_qs(urlsplit(first.args[1]).query)
    assert parse_qs(urlsplit(second.args[1]).query)["after"] == [last]
    assert parse_qs(urlsplit(second.args[1]).query)["through"] == [UPPER]


@pytest.mark.parametrize("options", [
    {"after": 1}, {"after": "-1"}, {"after": "9223372036854775808"},
    {"after": "2", "through": "1"}, {"limit": 1001}, {"limit": True},
    {"device_id": "101"}, {"observed_from": "2026-12-03T09:00:00"},
    {"observed_from": "2026-02-30T09:00:00Z"},
    {"observed_from": "2026-12-04T00:00:00Z", "observed_before": "2026-12-03T23:00:00Z"},
])
def test_invalid_query_fails_locally(options):
    client = CloudClient("http://127.0.0.1", "test-key")
    with patch.object(client, "_request") as request:
        with pytest.raises(ValueError):
            client.get_history_page(NODE, **options)
        request.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"through": "9223372036854775806"},
    {"next_cursor": "9007199254740995"},
    {"has_more": True, "events": []},
    {"has_more": "false"},
    {"events": [event("9007199254740995"), event("9007199254740994")]},
    {"events": [event(AFTER)]},
    {"events": [event("9007199254740995", node_id="f9e964b7-b823-48ab-9c0a-adccf8fda931")]},
    {"events": [event("9007199254740995", point_id="1002")]},
    {"events": [event("9007199254740995", value=None)]},
    {"events": [event("9007199254740995", observed_at="invalid")]},
    {"events": [event("9007199254740995", quality="bad")]},
])
def test_malformed_page_cannot_advance_checkpoint(changes):
    client = CloudClient("http://127.0.0.1", "test-key")
    page = {"events": [event("9007199254740995")], "through": UPPER,
            "next_cursor": UPPER, "has_more": False, **changes}
    with patch.object(client, "_request", return_value=page):
        with pytest.raises(CloudError, match="INVALID_RESPONSE"):
            client.get_history_page(NODE, after=AFTER, through=UPPER,
                                    device_id=TARGET["device_id"], point_id=TARGET["point_id"])


def test_stream_rejects_wrong_point_and_closes_before_delivery():
    import json
    from unittest.mock import MagicMock

    client = CloudClient("http://127.0.0.1", "test-key")
    connection = MagicMock()
    connection.recv.side_effect = [
        json.dumps(dict(type="subscribed", spec_version="1.0", mode="live", targets=[TARGET])),
        json.dumps(event("1", point_id="1002")),
    ]
    with patch("edge_node_cloud.client._SingleOriginHandshake") as handshake:
        handshake.return_value.__enter__.return_value = connection
        sub = client.subscribe([TARGET])
        with pytest.raises(CloudError, match="INVALID_RESPONSE"):
            sub.recv()
        handshake.return_value.__exit__.assert_called_once()
        with pytest.raises(CloudError, match="STREAM_CLOSED"):
            sub.recv()


def test_recent_readings_reject_wrong_scope_and_bad_order():
    client = CloudClient("http://127.0.0.1", "test-key")
    with patch.object(client, "_request", return_value=[event("1", point_id="42")]) as request:
        with pytest.raises(ValueError):
            client.query_telemetry(NODE, order_by="observed_at")
        request.assert_not_called()
        with pytest.raises(CloudError, match="INVALID_RESPONSE"):
            client.query_telemetry(NODE, device_id=TARGET["device_id"], point_id=TARGET["point_id"])
