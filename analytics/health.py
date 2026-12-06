"""Explainable equipment health scoring from synchronized trend results.

Scores express a configurable rule-based index, not failure probabilities or
remaining useful life estimates. Point statuses are determined upstream by
trend analysis, including its observation coverage and baseline requirements.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Literal


PointStatus = Literal["NORMAL", "WATCH", "TREND_ALERT", "INSUFFICIENT_DATA"]
HealthStatus = Literal["HEALTHY", "WATCH", "WARNING", "HIGH_RISK", "INSUFFICIENT_DATA"]
POINT_STATUSES = ("NORMAL", "WATCH", "TREND_ALERT", "INSUFFICIENT_DATA")


def _finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_point_id(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


@dataclass(frozen=True)
class HealthPolicy:
    weights: Mapping[str, float]
    watch_penalty: float = 0.4
    high_risk_alert_count: int = 2

    def __post_init__(self):
        if not isinstance(self.weights, Mapping) or not self.weights:
            raise ValueError("The health policy requires at least one weighted point.")
        for point_id, weight in self.weights.items():
            if not _valid_point_id(point_id):
                raise ValueError("Every weighted point requires a nonempty string identifier.")
            if not _finite_number(weight) or weight <= 0:
                raise ValueError("Point weights must be finite and positive.")
        if not _finite_number(self.watch_penalty) or not 0 < self.watch_penalty < 1:
            raise ValueError("The WATCH penalty must be strictly between zero and one.")
        if (type(self.high_risk_alert_count) is not int
                or not 1 <= self.high_risk_alert_count <= len(self.weights)):
            raise ValueError("High-risk alert count must be from one to the number of weighted points.")
        # Protect a validated policy from mutation of either the original input
        # dictionary or the weights exposed by the resulting object.
        object.__setattr__(self, "weights", MappingProxyType(dict(sorted(self.weights.items()))))


@dataclass(frozen=True)
class HealthPointEvidence:
    point_id: str
    status: PointStatus
    coverage: float | None
    mean: float | None = None
    slope_per_hour: float | None = None
    deviation: float | None = None
    reason: str | None = None

    def __post_init__(self):
        if not _valid_point_id(self.point_id):
            raise ValueError("Point evidence requires a nonempty string identifier.")
        if self.status not in POINT_STATUSES:
            raise ValueError("Unknown point trend status.")
        if self.coverage is not None and (not _finite_number(self.coverage)
                                          or not 0 <= self.coverage <= 1):
            raise ValueError("Point coverage must be null or in [0, 1].")
        for value in (self.mean, self.slope_per_hour, self.deviation):
            if value is not None and not _finite_number(value):
                raise ValueError("Point metrics must be null or finite numbers.")
        if self.reason is not None and (not isinstance(self.reason, str) or not self.reason.strip()):
            raise ValueError("Point reason must be null or a nonempty string.")


@dataclass(frozen=True)
class HealthAssessment:
    score: float | None
    status: HealthStatus
    reason: str
    alert_count: int
    watch_count: int
    evidence: tuple[HealthPointEvidence, ...]


def assess_window(evidence: Mapping[str, HealthPointEvidence], policy: HealthPolicy) -> HealthAssessment:
    """Fuse one aligned trend window for all required equipment measurements.

    Required points absent from the input, explicitly insufficient trend data,
    or unknown/zero coverage suppress the overall score. Available evidence
    and alert/watch counts are retained, even when a score cannot be issued.
    Additional points and inconsistent point identifiers are rejected to avoid
    silently scoring an unintended collection of measurements.
    """
    if not isinstance(policy, HealthPolicy) or not isinstance(evidence, Mapping):
        raise ValueError("A health policy and mapping of point evidence are required.")
    for point_id, point in evidence.items():
        if not _valid_point_id(point_id) or point_id not in policy.weights:
            raise ValueError("Unexpected evidence point identifier.")
        if not isinstance(point, HealthPointEvidence) or point_id != point.point_id:
            raise ValueError("Evidence key and point identifier must match.")

    available = tuple(evidence[point_id] for point_id in policy.weights if point_id in evidence)
    alert_count = sum(point.status == "TREND_ALERT" for point in available)
    watch_count = sum(point.status == "WATCH" for point in available)
    if len(available) != len(policy.weights):
        return HealthAssessment(None, "INSUFFICIENT_DATA", "missing_required_points",
                                alert_count, watch_count, available)
    if any(point.status == "INSUFFICIENT_DATA" or not point.coverage for point in available):
        return HealthAssessment(None, "INSUFFICIENT_DATA", "insufficient_point_data",
                                alert_count, watch_count, available)

    # NORMAL costs 0 of a point's weight, WATCH costs the policy fraction,
    # TREND_ALERT costs its full weight. Calculate the equivalent weighted
    # remaining-health fraction directly for better precision near zero;
    # scale weights first to avoid overflow even for large finite weights.
    remaining = {"NORMAL": 1.0, "WATCH": 1.0 - policy.watch_penalty, "TREND_ALERT": 0.0}
    scale = max(policy.weights.values())
    weights = {point_id: weight / scale for point_id, weight in policy.weights.items()}
    score = 100 * (math.fsum(weights[point.point_id] * remaining[point.status]
                             for point in available) / math.fsum(weights.values()))
    score = max(0.0, min(100.0, score))

    # Severity derives from confirmed states rather than rounded score bands.
    # Even a very low-weight point's alert cannot be labeled healthy.
    if alert_count >= policy.high_risk_alert_count:
        status, reason = "HIGH_RISK", "alert_count_threshold_met"
    elif alert_count:
        status, reason = "WARNING", "confirmed_point_trend"
    elif watch_count:
        status, reason = "WATCH", "point_watch"
    else:
        status, reason = "HEALTHY", "all_points_normal"
    return HealthAssessment(score, status, reason, alert_count, watch_count, available)
