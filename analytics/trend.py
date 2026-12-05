"""Observation-time trend analysis for a single cleaned measurement stream."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Iterable, Literal

from analytics.cleaning import CleanSample, finite_number


Status = Literal["NORMAL", "WATCH", "TREND_ALERT", "INSUFFICIENT_DATA"]
MAX_WINDOWS = 200_000
# Bound repeated work when a long window is evaluated at very short intervals.
MAX_WINDOW_SLOTS = 10_000_000
MAX_SAMPLES = 200_000


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("A timezone-aware observation time is required.")
    return value.astimezone(timezone.utc)


def _timestamp(value):
    return value.isoformat(timespec="microseconds")


@dataclass(frozen=True)
class PointTrendPolicy:
    unit: str
    cadence_seconds: int
    direction: Literal["increase", "decrease"]
    min_slope_per_hour: float
    min_deviation: float
    consecutive_windows: int

    def __post_init__(self):
        if not isinstance(self.unit, str) or not self.unit.strip():
            raise ValueError("A trend policy requires an expected unit.")
        if type(self.cadence_seconds) is not int or not 1 <= self.cadence_seconds <= 86400:
            raise ValueError("Cadence must be an integer from 1 to 86400 seconds.")
        if self.direction not in ("increase", "decrease"):
            raise ValueError("Trend direction must be increase or decrease.")
        if (not finite_number(self.min_slope_per_hour) or self.min_slope_per_hour <= 0
                or not finite_number(self.min_deviation) or self.min_deviation <= 0):
            raise ValueError("Trend thresholds must be finite and positive.")
        if type(self.consecutive_windows) is not int or not 1 <= self.consecutive_windows <= MAX_WINDOWS:
            raise ValueError("Consecutive windows must be a positive bounded integer.")


@dataclass(frozen=True)
class WindowPolicy:
    baseline_start: datetime
    baseline_before: datetime
    evaluation_start: datetime
    evaluation_before: datetime
    window_seconds: int
    step_seconds: int
    min_coverage_ratio: float

    def __post_init__(self):
        for field in ("baseline_start", "baseline_before", "evaluation_start", "evaluation_before"):
            object.__setattr__(self, field, _utc(getattr(self, field)))
        if not self.baseline_start < self.baseline_before <= self.evaluation_start < self.evaluation_before:
            raise ValueError("The baseline must finish before or at the start of evaluation.")
        if (type(self.window_seconds) is not int or type(self.step_seconds) is not int
                or not 1 <= self.step_seconds <= self.window_seconds):
            raise ValueError("Window and step must be positive integers with step no longer than window.")
        try:
            if timedelta(seconds=self.window_seconds) > self.evaluation_before - self.evaluation_start:
                raise ValueError("Evaluation must contain at least one complete window.")
        except OverflowError:
            raise ValueError("Window duration is too large.") from None
        if not finite_number(self.min_coverage_ratio) or not 0 < self.min_coverage_ratio <= 1:
            raise ValueError("Minimum coverage must be in (0, 1].")


@dataclass(frozen=True)
class TrendWindow:
    start: str
    before: str
    observed_count: int
    expected_count: int
    coverage: float
    mean: float | None
    slope_per_hour: float | None
    deviation: float | None
    streak: int
    status: Status
    reason: str


@dataclass(frozen=True)
class TrendResult:
    baseline_count: int
    baseline_expected_count: int
    baseline_coverage: float
    baseline_mean: float | None
    windows: tuple[TrendWindow, ...]


def _scaled_mean(values, scale):
    return math.fsum(value / scale for value in values) / len(values)


def _mean(values):
    # Avoid overflow from summing large finite readings with the same sign.
    scale = max(abs(value) for value in values) or 1.0
    return _scaled_mean(values, scale) * scale


def _metrics(times, values, start):
    """OLS regression coefficient against actual relative time in hours."""
    hours = [(value - start).total_seconds() / 3600 for value in times]
    scale = max(abs(value) for value in values) or 1.0
    mean_value = _scaled_mean(values, scale)
    mean_hour = math.fsum(hours) / len(hours)
    offsets = [hour - mean_hour for hour in hours]
    numerator = math.fsum(offset * (value / scale - mean_value)
                          for offset, value in zip(offsets, values))
    denominator = math.fsum(offset * offset for offset in offsets)
    slope = (numerator / denominator) * scale
    if not math.isfinite(slope):
        raise ValueError("Calculated slope is outside the supported numeric range.")
    return mean_value * scale, slope


def _meets_threshold(value, threshold):
    # Preserve inclusive policy boundaries despite floating-point roundoff in OLS.
    return value >= threshold or math.isclose(value, threshold, rel_tol=1e-12)


def analyze_point(samples: Iterable[CleanSample], point_policy: PointTrendPolicy,
                  window_policy: WindowPolicy) -> TrendResult:
    """Analyze completed half-open windows with only a preceding fixed baseline.

    Thresholds measure magnitude in the configured direction. A confirmed alert
    persists while the mean displacement remains above its threshold. A window
    with inadequate coverage clears the alert and its qualification streak.
    """
    policy = point_policy
    window = window_policy
    cadence = timedelta(seconds=policy.cadence_seconds)
    duration = timedelta(seconds=window.window_seconds)
    step = timedelta(seconds=window.step_seconds)
    zero = timedelta(0)
    baseline_duration = window.baseline_before - window.baseline_start
    if (baseline_duration % cadence != zero or duration % cadence != zero or step % cadence != zero
            or (window.evaluation_start - window.baseline_start) % cadence != zero):
        raise ValueError("Baseline, evaluation start, step and window must align to the point cadence.")
    baseline_expected = baseline_duration // cadence
    expected = duration // cadence
    if min(baseline_expected, expected) < 2:
        raise ValueError("Baseline and windows must each represent at least two sample times.")
    window_count = (window.evaluation_before - window.evaluation_start - duration) // step + 1
    if (window_count > MAX_WINDOWS or window_count * expected > MAX_WINDOW_SLOTS
            or baseline_expected > MAX_SAMPLES):
        raise ValueError("Trend policy exceeds the bounded analysis workload.")

    times = []
    values = []
    previous = None
    for index, sample in enumerate(samples):
        if index >= MAX_SAMPLES:
            raise ValueError("Analysis input exceeds the supported sample count.")
        stamp = _utc(sample.observed_at)
        if previous is not None and stamp <= previous:
            raise ValueError("Clean samples must be strictly ordered by unique observation time.")
        previous = stamp
        # Samples outside the analysis horizon cannot enter any result window.
        if not window.baseline_start <= stamp < window.evaluation_before:
            continue
        if sample.unit != policy.unit or not finite_number(sample.value):
            raise ValueError("Trend analysis requires numeric cleaned samples in the expected unit.")
        if (stamp - window.baseline_start) % cadence != zero:
            raise ValueError("Clean sample is off the declared cadence.")
        times.append(stamp)
        values.append(sample.value)

    baseline_stop = bisect_left(times, window.baseline_before)
    baseline_coverage = baseline_stop / baseline_expected
    baseline_mean = None
    if baseline_stop >= 2 and baseline_coverage >= window.min_coverage_ratio:
        baseline_mean = _mean(values[:baseline_stop])

    direction = 1 if policy.direction == "increase" else -1
    streak = 0
    alerted = False
    result = []
    for index in range(window_count):
        start = window.evaluation_start + index * step
        before = start + duration
        left = bisect_left(times, start)
        right = bisect_left(times, before, lo=left)
        count = right - left
        coverage = count / expected
        mean = slope = deviation = None

        if count >= 2 and coverage >= window.min_coverage_ratio:
            mean, slope = _metrics(times[left:right], values[left:right], start)
            if baseline_mean is not None:
                deviation = mean - baseline_mean
                if not math.isfinite(deviation):
                    raise ValueError("Mean deviation is outside the supported numeric range.")

        if baseline_mean is None or mean is None:
            status = "INSUFFICIENT_DATA"
            reason = "insufficient_baseline" if baseline_mean is None else "insufficient_window"
            streak = 0
            alerted = False
        else:
            slope_met = _meets_threshold(direction * slope, policy.min_slope_per_hour)
            deviation_met = _meets_threshold(direction * deviation, policy.min_deviation)
            if slope_met and deviation_met:
                streak += 1
            else:
                streak = 0

            if streak >= policy.consecutive_windows:
                alerted = True
                status, reason = "TREND_ALERT", "sustained_trend"
            elif alerted and deviation_met:
                status, reason = "TREND_ALERT", "persistent_deviation"
            else:
                alerted = False
                if slope_met and deviation_met:
                    status, reason = "WATCH", "trend_building"
                elif slope_met:
                    status, reason = "WATCH", "directional_slope_only"
                elif deviation_met:
                    status, reason = "WATCH", "directional_deviation_only"
                else:
                    status, reason = "NORMAL", "within_thresholds"

        result.append(TrendWindow(_timestamp(start), _timestamp(before), count, expected, coverage,
                                  mean, slope, deviation, streak, status, reason))

    return TrendResult(baseline_stop, baseline_expected, baseline_coverage, baseline_mean, tuple(result))
