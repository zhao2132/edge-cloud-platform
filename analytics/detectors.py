"""Causal pump alarms. Fitting and scoring receive only ordered sensor triples."""

from collections import deque
import math
from statistics import fmean, pstdev


METHODS = ("fixed", "rolling", "isolation")
WINDOW = 12
TIMEOUTS = (1, 3, 5)
QUANTILE = 0.995
TREES = 128


def link_alarm(frames, timeout):
    if type(timeout) is not int or timeout < 1:
        raise ValueError("Timeout must count at least one missing frame.")
    missed = 0
    for frame in frames:
        missed = missed + 1 if frame is None else 0
        yield missed >= timeout


class Detectors:
    """Fit once on healthy readings. Freeze all three cutoffs before testing."""

    def __init__(self, training, calibration, seed):
        from sklearn.ensemble import IsolationForest

        self.center = tuple(map(fmean, zip(*training)))
        self.scale = tuple(map(pstdev, zip(*training)))
        if len(self.center) != 3 or min(self.scale) <= 0:
            raise ValueError("All three baseline signals need nonzero variance.")
        self.forest = IsolationForest(n_estimators=TREES, max_samples=256, n_jobs=1,
                                      random_state=seed, contamination="auto").fit(training)
        self.cutoffs = {}
        for method, scores in self.scores(calibration).items():
            # Give every detector the same held-out minutes and false-alarm budget.
            valid = sorted(scores[WINDOW - 1:])
            if not valid:
                raise ValueError("Calibration must cover a full window.")
            self.cutoffs[method] = valid[math.ceil(QUANTILE * len(valid)) - 1]

    def deviation(self, frame):
        return max(abs(x - mean) / scale for x, mean, scale in zip(frame, self.center, self.scale))

    def scores(self, frames):
        # IsolationForest scores each reading independently. Vectorization does
        # not refit the forest, normalize the test run or use future readings.
        observed = [frame for frame in frames if frame is not None]
        anomaly = iter(-self.forest.score_samples(observed)) if observed else iter(())
        window = deque(maxlen=WINDOW)
        result = {m: [] for m in METHODS}
        for frame in frames:
            if frame is None:
                window.clear()
                for scores in result.values():
                    scores.append(None)
                continue
            window.append(frame)
            result["fixed"].append(self.deviation(frame))
            result["rolling"].append(self.deviation(map(fmean, zip(*window))) if len(window) == WINDOW else None)
            result["isolation"].append(float(next(anomaly)))
        return result

    def predict(self, frames):
        return {method: [None if score is None else score > self.cutoffs[method] for score in scores]
                for method, scores in self.scores(frames).items()}
