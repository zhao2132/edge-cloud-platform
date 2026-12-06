from dataclasses import FrozenInstanceError, replace

import pytest

from analytics.health import HealthPointEvidence, HealthPolicy, assess_window


def policy(**kwargs):
    return HealthPolicy({"1002": 45, "1003": 30, "1001": 25}, **kwargs)


def point(point_id, status="NORMAL", coverage=0.9, **kwargs):
    return HealthPointEvidence(point_id, status, coverage, **kwargs)


def evidence(temp="NORMAL", vibration="NORMAL", flow="NORMAL"):
    return {"1003": point("1003", flow), "1001": point("1001", temp),
            "1002": point("1002", vibration)}


@pytest.mark.parametrize("statuses,score,status,reason,counts", [
    (("NORMAL", "NORMAL", "NORMAL"), 100, "HEALTHY", "all_points_normal", (0, 0)),
    (("WATCH", "NORMAL", "NORMAL"), 90, "WATCH", "point_watch", (0, 1)),
    (("WATCH", "WATCH", "WATCH"), 60, "WATCH", "point_watch", (0, 3)),
    (("NORMAL", "TREND_ALERT", "NORMAL"), 55, "WARNING", "confirmed_point_trend", (1, 0)),
    (("NORMAL", "TREND_ALERT", "WATCH"), 43, "WARNING", "confirmed_point_trend", (1, 1)),
    (("TREND_ALERT", "TREND_ALERT", "NORMAL"), 30, "HIGH_RISK", "alert_count_threshold_met", (2, 0)),
    (("TREND_ALERT", "TREND_ALERT", "TREND_ALERT"), 0, "HIGH_RISK", "alert_count_threshold_met", (3, 0)),
])
def test_weighted_health_and_severity(statuses, score, status, reason, counts):
    result = assess_window(evidence(*statuses), policy())
    assert result.score == pytest.approx(score)
    assert (result.status, result.reason) == (status, reason)
    assert (result.alert_count, result.watch_count) == counts
    assert tuple(point.point_id for point in result.evidence) == ("1001", "1002", "1003")


def test_watch_penalty_and_high_risk_confirmation_count_are_independently_configurable():
    signals = evidence("WATCH", "TREND_ALERT", "TREND_ALERT")
    result = assess_window(signals, policy(watch_penalty=0.2, high_risk_alert_count=3))
    assert result.score == pytest.approx(20)
    assert result.status == "WARNING"
    assert assess_window(signals, policy(high_risk_alert_count=1)).status == "HIGH_RISK"


def test_tiny_weight_alert_cannot_be_classified_as_healthy_by_rounded_score():
    result = assess_window(evidence(temp="TREND_ALERT"), HealthPolicy({
        "1001": 1e-20, "1002": 1, "1003": 1,
    }))
    assert result.score == pytest.approx(100)
    assert result.status == "WARNING"


def test_weights_are_relative_and_scaling_avoids_numeric_overflow():
    signals = evidence(temp="TREND_ALERT", flow="WATCH")
    normal = HealthPolicy({"1001": 1, "1002": 1, "1003": 1})
    huge = HealthPolicy({"1001": 1e308, "1002": 1e308, "1003": 1e308})
    assert assess_window(signals, huge) == assess_window(signals, normal)
    assert assess_window(signals, huge).score == pytest.approx(100 * 1.6 / 3)


def test_missing_point_no_score_and_retains_available_evidence_and_alert():
    signals = evidence("TREND_ALERT", "WATCH", "NORMAL")
    del signals["1003"]
    result = assess_window(signals, policy())
    assert (result.score, result.status, result.reason) == (None, "INSUFFICIENT_DATA", "missing_required_points")
    assert (result.alert_count, result.watch_count) == (1, 1)
    assert result.evidence == (signals["1001"], signals["1002"])
    empty = assess_window({}, policy())
    assert empty.score is None and empty.evidence == ()


@pytest.mark.parametrize("status,coverage", [
    ("INSUFFICIENT_DATA", 1.0), ("NORMAL", None), ("WATCH", 0),
])
def test_insufficient_data_suppresses_score_instead_of_renormalizing_around_missing_point(status, coverage):
    signals = evidence(temp="TREND_ALERT")
    signals["1003"] = point("1003", status, coverage)
    result = assess_window(signals, policy())
    assert (result.score, result.status, result.reason) == (None, "INSUFFICIENT_DATA", "insufficient_point_data")
    assert result.alert_count == 1
    assert result.evidence[-1] == signals["1003"]


def test_evidence_retains_source_metrics_and_reasons():
    signals = evidence()
    signals["1002"] = point("1002", "TREND_ALERT", 0.98, mean=3.2,
                            slope_per_hour=1.1, deviation=0.9, reason="sustained_trend")
    result = assess_window(signals, policy())
    assert result.evidence[1] == signals["1002"]
    assert result.evidence[1].reason == "sustained_trend"


def test_single_required_sensor_can_be_configured_to_trigger_high_risk():
    selected = HealthPolicy({"1001": 5}, high_risk_alert_count=1)
    result = assess_window({"1001": point("1001", "TREND_ALERT")}, selected)
    assert (result.score, result.status) == (0, "HIGH_RISK")


def test_policy_defensively_copies_weights_and_evidence_is_immutable():
    weights = {"1001": 1, "1002": 2}
    settings = HealthPolicy(weights)
    weights["1001"] = 1000
    assert settings.weights["1001"] == 1
    with pytest.raises(TypeError):
        settings.weights["1001"] = 3
    with pytest.raises(FrozenInstanceError):
        point("1001").status = "TREND_ALERT"


@pytest.mark.parametrize("weights", [
    {}, None, [1, 2], {1: 1, "1002": 1}, {"": 1, "1002": 1},
    {" 1001": 1, "1002": 1}, {"1001": 0, "1002": 1},
    {"1001": True, "1002": 1}, {"1001": -1, "1002": 1},
    {"1001": float("nan"), "1002": 1}, {"1001": float("inf"), "1002": 1},
    {"1001": 10**1000, "1002": 1}, {"1001": "1", "1002": 1},
])
def test_invalid_weights(weights):
    with pytest.raises(ValueError):
        HealthPolicy(weights)


@pytest.mark.parametrize("kwargs", [
    {"watch_penalty": 0}, {"watch_penalty": 1}, {"watch_penalty": True},
    {"watch_penalty": float("nan")}, {"watch_penalty": "0.4"}, {"watch_penalty": -1},
    {"high_risk_alert_count": 0}, {"high_risk_alert_count": 4},
    {"high_risk_alert_count": 1.5}, {"high_risk_alert_count": True},
])
def test_invalid_watch_and_alert_policies(kwargs):
    with pytest.raises(ValueError):
        policy(**kwargs)


@pytest.mark.parametrize("field,value", [
    ("point_id", None), ("point_id", " 1001 "), ("point_id", 1001),
    ("status", "healthy"), ("status", None), ("status", ["NORMAL"]),
    ("coverage", -0.1), ("coverage", 1.01), ("coverage", float("nan")),
    ("coverage", True), ("mean", "0"), ("mean", float("inf")),
    ("deviation", False), ("slope_per_hour", float("nan")), ("reason", " "), ("reason", 1),
])
def test_invalid_point_evidence(field, value):
    with pytest.raises(ValueError):
        replace(point("1001"), **{field: value})


@pytest.mark.parametrize("signals", [
    [point("1001")], {"unexpected": point("unexpected")},
    {"1001": point("1002")}, {"1001": "NORMAL"}, {1001: point("1001")},
])
def test_unexpected_evidence_is_rejected(signals):
    with pytest.raises(ValueError):
        assess_window(signals, policy())
