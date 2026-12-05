from datetime import datetime, timedelta, timezone
import json

import pytest

from analytics.cleaning import PointPolicy, RawEvent, clean_point


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
TARGET = ("example-node", "101", "1002")
POLICY = PointPolicy("mm/s", 0, 20, 60)


def stamp(minutes=0, seconds=0):
    return (START + timedelta(minutes=minutes, seconds=seconds)).isoformat()


def event(event_id, minute, value=2.1, *, seconds=0, quality="NORMAL", unit="mm/s", **fields):
    observed = stamp(minute, seconds)
    body = {
        "spec_version": "1.0", "type": "telemetry", "node_id": TARGET[0],
        "device_id": TARGET[1], "point_id": TARGET[2], "name": "pump_vibration",
        "event_id": str(event_id), "observed_at": observed, "received_at": stamp(900 + event_id),
        "value": value, "quality": quality, "unit": unit,
    }
    body.update(fields)
    return RawEvent(event_id, observed, json.dumps(body))


def clean(rows, *, start=START, before=None):
    if before is None:
        before = START + timedelta(minutes=12)
    return clean_point(rows, POLICY, target=TARGET, start=start, before=before)


def test_clean_preserves_late_readings_and_classifies_rejections_once():
    rows = [
        event(1, 0), event(2, 2, 2.3), event(3, 1, 2.2),
        event(4, 1, 2.2),  # A repeated late measurement is only a duplicate.
        event(5, 3, 0, quality="ERROR"), event(6, 4, 0, quality="LOST"),
        event(7, 5, unit="m/s"), event(8, 6, "2.0"), event(9, 7, True),
        event(10, 8, 160), event(11, 10, 3.1), event(12, 10, 3.2),
        event(13, 10, 3.1), event(14, 11, seconds=30),
        RawEvent(15, "bad-time", "{}"), event(16, 12),
    ]
    result = clean(rows)
    assert [sample.event_id for sample in result.samples] == [1, 3, 2]
    assert [sample.value for sample in result.samples] == [2.1, 2.2, 2.3]
    assert result.raw_count == 16
    assert result.expected_count == 12
    assert result.reason_counts == {
        "conflicting": 2, "duplicate": 2, "invalid_value": 2, "malformed": 1,
        "off_grid": 1, "out_of_order": 1, "out_of_range": 1, "outside_window": 1,
        "quality_error": 1, "quality_lost": 1, "unit_mismatch": 1,
    }
    assert [(gap.start, gap.before, gap.count) for gap in result.missing] == [
        ("2026-01-01T00:09:00.000000+00:00", "2026-01-01T00:10:00.000000+00:00", 1),
        ("2026-01-01T00:11:00.000000+00:00", "2026-01-01T00:12:00.000000+00:00", 1),
    ]
    assert len({issue.event_id for issue in result.issues}) == len(result.issues)
    assert {issue.event_id for issue in result.issues if issue.code == "out_of_order"} == {3}


def test_normalizes_observation_offset_and_ignores_cloud_receipt_time_for_duplicates():
    offset_time = "2025-12-31T19:00:00-05:00"
    duplicate = event(2, 0, observed_at=offset_time)
    rows = [event(1, 0), RawEvent(2, offset_time, duplicate.event_json)]
    result = clean(rows, before=START + timedelta(minutes=1))
    assert [sample.event_id for sample in result.samples] == [1]
    assert result.samples[0].observed_at == "2026-01-01T00:00:00.000000+00:00"
    assert result.reason_counts == {"duplicate": 1}
    assert result.missing == ()


def test_bad_envelope_and_quality_report_remain_distinct_from_missing():
    rows = [
        event(1, 0, event_id_override="ignored"), event(2, 1, quality="UNKNOWN"),
        event(3, 2, point_id="other"), event(4, 3, observed_at=stamp(4)),
        RawEvent(5, stamp(4), "{bad json"), event(6, 5, value=float("inf")),
        event(7, 6, 0), event(8, 7, 20), event(9, 8, 10**500),
    ]
    result = clean(rows, before=START + timedelta(minutes=9))
    assert [sample.event_id for sample in result.samples] == [1, 7, 8]
    assert result.reason_counts == {"invalid_quality": 1, "invalid_value": 1, "malformed": 4}
    assert result.missing == ()


def test_inferred_window_and_large_empty_windows_are_compressed():
    result = clean_point([event(1, 2), event(2, 5)], POLICY, target=TARGET)
    assert result.start == "2026-01-01T00:02:00.000000+00:00"
    assert result.before == "2026-01-01T00:06:00.000000+00:00"
    assert result.expected_count == 4
    assert len(result.missing) == 1
    assert result.missing[0].count == 2

    empty = clean_point([], POLICY, target=TARGET)
    assert empty.expected_count == 0 and empty.start is None and not empty.samples
    thirty_years = START + timedelta(days=365 * 30, seconds=10)
    big = clean([], before=thirty_years)
    assert len(big.missing) == 1 and big.missing[0].count == 365 * 30 * 1440 + 1
    assert big.missing[0].before == thirty_years.isoformat(timespec="microseconds")


@pytest.mark.parametrize("policy", [
    ("", 0, 20, 60), ("mm/s", True, 20, 60), ("mm/s", 21, 20, 60),
    ("mm/s", 0, float("inf"), 60), ("mm/s", 0, 20, True), ("mm/s", 0, 20, 0),
])
def test_invalid_policy_is_rejected(policy):
    with pytest.raises(ValueError):
        PointPolicy(*policy)


def test_invalid_window_and_unordered_event_ids_are_rejected():
    with pytest.raises(ValueError, match="both"):
        clean_point([], POLICY, target=TARGET, start=START)
    with pytest.raises(ValueError, match="timezone"):
        clean([], start=START.replace(tzinfo=None))
    with pytest.raises(ValueError, match="unique positive"):
        clean([event(2, 0), event(1, 1)])
