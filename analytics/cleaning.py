"""Deterministic, conservative cleaning of one archived measurement stream."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from typing import Iterable


def finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class PointPolicy:
    unit: str
    minimum: float
    maximum: float
    cadence_seconds: int

    def __post_init__(self):
        if not isinstance(self.unit, str) or not self.unit.strip():
            raise ValueError("A cleaning policy requires an expected unit.")
        if not finite_number(self.minimum) or not finite_number(self.maximum) or self.minimum > self.maximum:
            raise ValueError("Cleaning bounds must be finite and ordered.")
        if type(self.cadence_seconds) is not int or self.cadence_seconds <= 0:
            raise ValueError("Expected cadence must be a positive integer number of seconds.")
        try:
            timedelta(seconds=self.cadence_seconds)
        except OverflowError:
            raise ValueError("Expected cadence is too large.") from None


@dataclass(frozen=True)
class RawEvent:
    event_id: int
    observed_at: str
    event_json: str


@dataclass(frozen=True)
class CleanSample:
    event_id: int
    observed_at: str
    value: float
    unit: str


@dataclass(frozen=True)
class Issue:
    event_id: int
    observed_at: str | None
    code: str


@dataclass(frozen=True)
class MissingGap:
    start: str
    before: str
    count: int


@dataclass(frozen=True)
class CleanResult:
    samples: tuple[CleanSample, ...]
    issues: tuple[Issue, ...]
    missing: tuple[MissingGap, ...]
    raw_count: int
    expected_count: int
    start: str | None
    before: str | None

    @property
    def reason_counts(self):
        return dict(sorted(Counter(issue.code for issue in self.issues).items()))


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required.")
    return value.astimezone(timezone.utc)


def _timestamp(value):
    return value.isoformat(timespec="microseconds")


def _non_json_constant(_):
    raise ValueError("Nonfinite numbers are not JSON.")


def _parse_event(row, target, observed):
    payload = json.loads(row.event_json, parse_constant=_non_json_constant)
    if (not isinstance(payload, dict)
            or payload.get("event_id") != str(row.event_id)
            or payload.get("spec_version") != "1.0"
            or payload.get("type") != "telemetry"
            or (payload.get("node_id"), payload.get("device_id"), payload.get("point_id")) != target
            or not isinstance(payload.get("name"), str)
            or _utc(payload.get("observed_at")) != observed):
        raise ValueError("Inconsistent archive event.")
    # The cloud record ID and receipt time identify an arrival, not the sampled
    # measurement. Normalize the observation time before comparing payloads.
    measurement = {key: value for key, value in payload.items() if key not in ("event_id", "received_at")}
    measurement["observed_at"] = _timestamp(observed)
    fingerprint = json.dumps(measurement, sort_keys=True, ensure_ascii=True, allow_nan=False)
    return payload, fingerprint


def _value_issue(payload, policy):
    quality = payload.get("quality")
    if quality == "ERROR":
        return "quality_error"
    if quality == "LOST":
        return "quality_lost"
    if quality != "NORMAL":
        return "invalid_quality"
    if payload.get("unit") != policy.unit:
        return "unit_mismatch"
    value = payload.get("value")
    if not finite_number(value):
        return "invalid_value"
    if not policy.minimum <= value <= policy.maximum:
        return "out_of_range"
    return None


def _missing_gaps(observed_times, start, before, cadence):
    """Return compressed gaps of physically absent expected timestamps."""
    expected = -((start - before) // cadence)
    occupied = sorted((observed - start) // cadence for observed in observed_times
                      if (observed - start) % cadence == timedelta(0))
    gaps = []
    first = 0
    for index in occupied:
        if index > first:
            gaps.append(MissingGap(_timestamp(start + first * cadence),
                                   _timestamp(start + index * cadence), index - first))
        first = index + 1
    if first < expected:
        gaps.append(MissingGap(_timestamp(start + first * cadence), _timestamp(before), expected - first))
    return tuple(gaps), expected


def clean_point(events: Iterable[RawEvent], policy: PointPolicy, *,
                target: tuple[str, str, str], start: datetime | None = None,
                before: datetime | None = None) -> CleanResult:
    """Clean a single point's archive in increasing cloud-event-ID order.

    An explicit window defines the cadence anchor and coverage. Otherwise the
    first observed timestamp anchors the cadence and the bounds are inferred
    from reported timestamps. One primary rejection reason is recorded per
    rejected row. Delayed retained samples receive an out_of_order diagnostic.
    """
    if (start is None) != (before is None):
        raise ValueError("Specify both window bounds or neither.")
    if start is not None:
        start, before = _utc(start), _utc(before)
        if start >= before:
            raise ValueError("Cleaning window start must precede its end.")
    cadence = timedelta(seconds=policy.cadence_seconds)
    observed_times = set()
    fingerprints = set()
    candidates = {}
    issues = []
    latest = None
    previous_id = 0
    raw_count = 0

    for row in events:
        if type(row.event_id) is not int or not previous_id < row.event_id <= 2**63 - 1:
            raise ValueError("Archive rows must be ordered by unique positive event IDs.")
        previous_id = row.event_id
        raw_count += 1
        try:
            observed = _utc(row.observed_at)
        except (ValueError, TypeError, OverflowError):
            issues.append(Issue(row.event_id, None, "malformed"))
            continue
        stamp = _timestamp(observed)
        if start is not None and not start <= observed < before:
            issues.append(Issue(row.event_id, stamp, "outside_window"))
            continue
        observed_times.add(observed)
        delayed = latest is not None and observed < latest
        if latest is None or observed > latest:
            latest = observed
        try:
            payload, fingerprint = _parse_event(row, target, observed)
        except (ValueError, TypeError, OverflowError, RecursionError):
            issues.append(Issue(row.event_id, stamp, "malformed"))
            continue
        if fingerprint in fingerprints:
            issues.append(Issue(row.event_id, stamp, "duplicate"))
            continue
        fingerprints.add(fingerprint)
        reason = _value_issue(payload, policy)
        if reason is not None:
            issues.append(Issue(row.event_id, stamp, reason))
            continue
        sample = CleanSample(row.event_id, stamp, payload["value"], policy.unit)
        candidates.setdefault(observed, []).append((sample, delayed))

    if start is None:
        if not observed_times:
            return CleanResult((), tuple(issues), (), raw_count, 0, None, None)
        start = min(observed_times)
        try:
            before = start + ((max(observed_times) - start) // cadence + 1) * cadence
        except OverflowError:
            raise ValueError("Inferred window exceeds the timestamp range.") from None

    samples = []
    for observed, group in sorted(candidates.items()):
        # A strict declared cadence deliberately avoids silently snapping an
        # observation to a different timestamp.
        if (observed - start) % cadence != timedelta(0):
            issues.extend(Issue(sample.event_id, sample.observed_at, "off_grid") for sample, _ in group)
        elif len(group) > 1:
            issues.extend(Issue(sample.event_id, sample.observed_at, "conflicting") for sample, _ in group)
        else:
            sample, delayed = group[0]
            samples.append(sample)
            if delayed:
                issues.append(Issue(sample.event_id, sample.observed_at, "out_of_order"))

    missing, expected = _missing_gaps(observed_times, start, before, cadence)
    issues.sort(key=lambda issue: issue.event_id)
    return CleanResult(tuple(samples), tuple(issues), missing, raw_count, expected,
                       _timestamp(start), _timestamp(before))
