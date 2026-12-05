from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from analytics.cleaning import CleanSample
from analytics.trend import PointTrendPolicy, WindowPolicy, analyze_point


ORIGIN = datetime(2026, 1, 1, tzinfo=timezone.utc)


def minute(index):
    return ORIGIN + timedelta(minutes=index)


def samples(values):
    """Build clean samples, interpreting None as an unavailable observation."""
    return [CleanSample(index + 1, minute(index).isoformat(), value, "mm/s")
            for index, value in enumerate(values) if value is not None]


def windows(*, end=18, start=4, step=1, coverage=0.8):
    return WindowPolicy(ORIGIN, minute(4), minute(start), minute(end), 240,
                        step * 60, coverage)


def point(*, direction="increase", slope=20, deviation=1, consecutive=3):
    return PointTrendPolicy("mm/s", 60, direction, slope, deviation, consecutive)


def test_sustained_increase_alert_persists_on_elevated_plateau_then_recovers():
    values = [10] * 4 + [11, 12, 13, 14, 15, 16] + [16] * 4 + [10] * 4
    result = analyze_point(samples(values), point(), windows())

    assert result.baseline_count == result.baseline_expected_count == 4
    assert result.baseline_coverage == 1
    assert result.baseline_mean == 10
    first, second, third = result.windows[:3]
    assert (first.start, first.before) == ("2026-01-01T00:04:00.000000+00:00",
                                          "2026-01-01T00:08:00.000000+00:00")
    assert first.mean == pytest.approx(12.5)
    assert first.slope_per_hour == pytest.approx(60)
    assert first.deviation == pytest.approx(2.5)
    assert [(row.status, row.reason, row.streak) for row in (first, second, third)] == [
        ("WATCH", "trend_building", 1),
        ("WATCH", "trend_building", 2),
        ("TREND_ALERT", "sustained_trend", 3),
    ]
    plateau = result.windows[6]
    assert plateau.slope_per_hour == 0
    assert plateau.deviation == pytest.approx(6)
    assert (plateau.status, plateau.reason, plateau.streak) == (
        "TREND_ALERT", "persistent_deviation", 0,
    )
    assert result.windows[-1].status == "NORMAL"
    assert result.windows[-1].before == "2026-01-01T00:18:00.000000+00:00"


def test_slope_uses_actual_time_when_samples_are_missing():
    readings = samples([10] * 4 + [20, None, None, 26])
    result = analyze_point(readings, point(consecutive=1), windows(end=8, coverage=0.5))

    row = result.windows[0]
    assert row.observed_count == 2
    assert row.expected_count == 4
    assert row.coverage == 0.5
    assert row.mean == pytest.approx(23)
    # Six units over three minutes; index-based regression would be incorrect.
    assert row.slope_per_hour == pytest.approx(120)
    assert row.status == "TREND_ALERT"


def test_threshold_equality_is_inclusive_despite_regression_roundoff():
    readings = samples([0] * 4 + [0, 1, 2, 3])
    threshold = point(slope=60, deviation=1.5, consecutive=1)
    result = analyze_point(readings, threshold, windows(end=8))
    assert result.windows[0].slope_per_hour == pytest.approx(60)
    assert result.windows[0].deviation == pytest.approx(1.5)
    assert result.windows[0].status == "TREND_ALERT"
    assert analyze_point(readings, replace(threshold, min_slope_per_hour=60.1),
                         windows(end=8)).windows[0].status == "WATCH"


def test_small_normal_oscillations_remain_within_thresholds():
    values = [10 + (0.1 if index % 2 else -0.1) for index in range(18)]
    result = analyze_point(samples(values), point(), windows())
    assert result.baseline_mean == pytest.approx(10)
    assert all(row.status == "NORMAL" and row.reason == "within_thresholds"
               for row in result.windows)


def test_negative_direction_and_minimum_slope_and_deviation_are_distinct():
    readings = samples([100] * 4 + [98, 96, 94, 92])
    decrease = point(direction="decrease", consecutive=1)
    row = analyze_point(readings, decrease, windows(end=8)).windows[0]
    assert row.status == "TREND_ALERT"
    assert row.slope_per_hour == pytest.approx(-120)
    assert row.deviation == pytest.approx(-5)
    assert analyze_point(readings, point(), windows(end=8)).windows[0].status == "NORMAL"
    assert analyze_point(readings, replace(decrease, min_deviation=10),
                         windows(end=8)).windows[0].reason == "directional_slope_only"
    assert analyze_point(readings, replace(decrease, min_slope_per_hour=200),
                         windows(end=8)).windows[0].reason == "directional_deviation_only"


def test_insufficient_window_breaks_confirmation_and_clears_previous_alert():
    values = [10] * 4 + [12, 13, 14, 15, 16, 17, 18, 19] + [20, None, None, None]
    values += [20] * 4 + [10] * 4 + [12, 13, 14, 15]
    result = analyze_point(samples(values), point(consecutive=2),
                           windows(end=28, step=4, coverage=0.75))

    assert [row.status for row in result.windows] == [
        "WATCH", "TREND_ALERT", "INSUFFICIENT_DATA", "WATCH", "NORMAL", "WATCH",
    ]
    unavailable = result.windows[2]
    assert unavailable.observed_count == 1
    assert unavailable.coverage == 0.25
    assert unavailable.mean is unavailable.slope_per_hour is unavailable.deviation is None
    assert unavailable.reason == "insufficient_window"
    assert unavailable.streak == 0
    assert result.windows[3].reason == "directional_deviation_only"
    assert result.windows[-1].streak == 1


def test_complete_evaluation_does_not_hide_an_inadequate_baseline():
    values = [10, None, None, 10] + list(range(20, 28))
    result = analyze_point(samples(values), point(), windows(end=12))
    assert result.baseline_coverage == 0.5
    assert result.baseline_mean is None
    assert all(row.status == "INSUFFICIENT_DATA" and row.reason == "insufficient_baseline"
               for row in result.windows)
    assert all(row.deviation is None and row.mean is not None
               for row in result.windows)


def test_future_samples_do_not_change_completed_observation_windows():
    early = samples([10] * 4 + list(range(11, 19)))
    full = early + [CleanSample(index + 1, minute(index).isoformat(), 1000, "mm/s")
                    for index in range(12, 20)]
    short = analyze_point(early, point(), windows(end=12))
    long = analyze_point(full, point(), windows(end=20))
    assert short.baseline_mean == long.baseline_mean
    assert short.windows == long.windows[:len(short.windows)]


def test_trailing_partial_window_is_not_evaluated_and_before_is_exclusive():
    policy = replace(windows(end=8), evaluation_before=minute(8) + timedelta(seconds=15))
    result = analyze_point(samples([10] * 4 + [11, 12, 13, 14, 1000]), point(), policy)
    assert len(result.windows) == 1
    assert result.windows[0].observed_count == 4
    assert result.windows[0].mean == pytest.approx(12.5)


def test_timezone_offsets_are_normalized_before_grid_calculation():
    readings = [replace(sample, observed_at=datetime.fromisoformat(sample.observed_at)
                        .astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat())
                for sample in samples([10] * 4 + [11, 12, 13, 14])]
    result = analyze_point(readings, point(), windows(end=8))
    assert result.windows[0].start.endswith("+00:00")
    assert result.windows[0].observed_count == 4
    assert result.windows[0].slope_per_hour == pytest.approx(60)


@pytest.mark.parametrize("field,invalid", [
    ("direction", "either"), ("min_slope_per_hour", 0), ("min_deviation", float("inf")),
    ("cadence_seconds", True), ("consecutive_windows", 0), ("unit", ""),
])
def test_invalid_point_policy(field, invalid):
    with pytest.raises(ValueError):
        replace(point(), **{field: invalid})


def test_invalid_window_policy_and_misaligned_cadence():
    with pytest.raises(ValueError):
        replace(windows(), evaluation_start=minute(3))
    with pytest.raises(ValueError):
        replace(windows(), min_coverage_ratio=0)
    with pytest.raises(ValueError):
        replace(windows(), window_seconds=9000)
    with pytest.raises(ValueError):
        analyze_point([], point(), replace(windows(), step_seconds=10))
    with pytest.raises(ValueError):
        analyze_point([], point(), replace(windows(), window_seconds=60))


def test_invalid_clean_data_is_rejected_before_analysis():
    good = samples([10] * 4 + [11, 12, 13, 14])
    for bad in (
        good[:1] + good,
        list(reversed(good)),
        [replace(good[0], value=True)] + good[1:],
        [replace(good[0], unit="°C")] + good[1:],
        [replace(good[0], observed_at=(minute(0) + timedelta(seconds=1)).isoformat())] + good[1:],
    ):
        with pytest.raises(ValueError):
            analyze_point(bad, point(), windows(end=8))


def test_large_window_workload_is_rejected_before_iterating_samples():
    policy = WindowPolicy(minute(0), minute(10), minute(10), minute(400_000),
                          3600, 1, 0.8)
    with pytest.raises(ValueError, match="bounded analysis workload"):
        analyze_point([], replace(point(), cadence_seconds=1), policy)
