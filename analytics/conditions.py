"""Paired one-minute pump scenarios. Truth never enters the v1 payload."""

from dataclasses import dataclass
from datetime import timedelta
import math
import random

from analytics.dataset import DEFAULT_START, POINTS, pump_values


SCENARIOS = ("normal", "gradual", "sudden", "outage")
MINUTES = 360
WARMUP = 11
Frame = tuple[float, float, float] | None
Interval = tuple[int, int]  # half-open minute offsets in the evaluation period


@dataclass(frozen=True)
class Trial:
    scenario: str
    seed: int
    frames: tuple[Frame, ...]  # includes the healthy prefix
    faults: tuple[Interval, ...] = ()
    outages: tuple[Interval, ...] = ()

    @property
    def evaluated(self):
        return self.frames[WARMUP:]


def healthy(split, seed, count):
    """Separate random streams for training, calibration and paired tests."""
    rng = random.Random(f"pump-v1/{split}/{seed}")
    phase = rng.randrange(30)
    load = rng.uniform(-1, 1)
    offset = rng.uniform(0, math.tau)
    for step in range(count):
        # The original pump model supplies its nominal levels and load cycle.
        # Slowly changing demand plus independent instrument noise varies by run.
        temp, vibration, flow = pump_values(step + phase, 0, rng)
        load = 0.92 * load + rng.gauss(0, 0.28)
        demand = load + 0.7 * math.sin(step * math.tau / 97 + offset)
        yield (round(temp + 0.6 * demand + rng.gauss(0, 0.35), 3),
               round(vibration + 0.12 * demand + rng.gauss(0, 0.085), 3),
               round(flow + 1.9 * demand + rng.gauss(0, 1.05), 3))


def simulate(scenario, seed):
    """Use the same healthy background for the four counterfactuals of a seed."""
    if scenario not in SCENARIOS:
        raise ValueError("Unknown pump scenario")
    frames = list(healthy("evaluation", seed, MINUTES + WARMUP))
    rng = random.Random(f"pump-v1/injection/{scenario}/{seed}")
    faults, outages = (), ()

    def shift(minute, offsets):
        index = WARMUP + minute
        frames[index] = tuple(round(x + delta, 3) for x, delta in zip(frames[index], offsets))

    if scenario == "gradual":
        start = rng.randint(75, 135)
        faults = ((start, MINUTES),)
        final = (rng.uniform(3, 8), rng.uniform(0.9, 2.5), -rng.uniform(6, 20))
        for minute in range(start, MINUTES):
            fraction = (minute + 1 - start) / (MINUTES - start)
            shift(minute, (v * fraction for v in final))
    elif scenario == "sudden":
        # A short vibration burst, a flow restriction and a multivariate upset.
        events = (
            (rng.randint(45, 80), rng.randint(1, 3), (0, rng.uniform(0.55, 1.5), 0)),
            (rng.randint(140, 185), rng.randint(4, 10), (0, 0, -rng.uniform(6, 16))),
            (rng.randint(255, 300), rng.randint(10, 24),
             (rng.uniform(2, 6), rng.uniform(0.4, 1.4), -rng.uniform(4, 12))),
        )
        faults = tuple((start, start + length) for start, length, _ in events)
        for start, length, delta in events:
            for minute in range(start, start + length):
                shift(minute, delta)
    elif scenario == "outage":
        start = rng.randint(100, 190)
        outages = ((start, start + rng.randint(15, 45)),)
        # One- and two-frame losses are nuisance cases, not sustained outages.
        for begin, end in ((32, 33), *outages, (310, 312)):
            frames[WARMUP + begin:WARMUP + end] = [None] * (end - begin)
    return Trial(scenario, seed, tuple(frames), faults, outages)


def observations(trial):
    """Emit only received frames. Missing minutes are absent, never zeroes."""
    for minute, frame in enumerate(trial.evaluated):
        if frame is None:
            continue
        observed = (DEFAULT_START + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")
        for (point, name, unit), value in zip(POINTS, frame):
            yield {"telemetry": dict(spec_version="1.0", device_id="101", point_id=point,
                                     name=name, unit=unit, value=value, quality="NORMAL",
                                     observed_at=observed)}
