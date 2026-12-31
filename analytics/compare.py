"""Reproduce an offline pump benchmark and optional protocol-compatible traces."""

import argparse
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from statistics import median

from analytics.conditions import MINUTES, SCENARIOS, WARMUP, healthy, observations, simulate
from analytics.detectors import Detectors, METHODS, QUANTILE, TIMEOUTS, TREES, WINDOW, link_alarm


BASELINE = 2880
DEFAULT_SEED = 42
DEFAULT_RUNS = 20


def ranges(flags):
    """Turn consecutive alarm minutes into half-open intervals."""
    start = None
    for index, active in enumerate([*flags, False]):
        if active and start is None:
            start = index
        elif not active and start is not None:
            yield start, index
            start = None


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


@dataclass
class Counts:
    tp: int = 0
    fp: int = 0
    tn: int = 0
    fn: int = 0
    false_starts: int = 0
    delays: list[int | None] = field(default_factory=list)

    def add(self, predictions, intervals):
        if any(type(p) is not bool for p in predictions):
            raise ValueError("Scored minutes must have a decision.")
        truth = [False] * len(predictions)
        end = 0
        for begin, before in intervals:
            if not end <= begin < before <= len(truth):
                raise ValueError("Invalid or overlapping interval.")
            truth[begin:before] = [True] * (before - begin)
            end = before
        for expected, alarm in zip(truth, predictions):
            self.tp += expected and alarm
            self.fp += not expected and alarm
            self.fn += expected and not alarm
            self.tn += not expected and not alarm
        starts = [start for start, _ in ranges(predictions)]
        self.false_starts += sum(not truth[m] for m in starts)
        for begin, before in intervals:
            # An alarm already active before onset is not a new detection.
            self.delays.append(next((s - begin for s in starts if begin <= s < before), None))

    def metrics(self):
        tp, fp, tn, fn = self.tp, self.fp, self.tn, self.fn
        delays = sorted(d for d in self.delays if d is not None)
        return dict(tp=tp, fp=fp, tn=tn, fn=fn, minutes=tp + fp + tn + fn,
                    accuracy=ratio(tp + tn, tp + fp + tn + fn), precision=ratio(tp, tp + fp),
                    recall=ratio(tp, tp + fn), f1=ratio(2 * tp, 2 * tp + fp + fn),
                    false_positive_rate=ratio(fp, tn + fp), false_starts=self.false_starts,
                    events=len(self.delays), detected=len(delays), missed=len(self.delays)-len(delays),
                    event_recall=ratio(len(delays), len(self.delays)),
                    median_delay=median(delays) if delays else None,
                    p90_delay=delays[math.ceil(len(delays) * 0.9) - 1] if delays else None)


def decisions(model, trial):
    if trial.scenario == "outage":
        return {f"gap_{n}": list(link_alarm(trial.evaluated, n)) for n in TIMEOUTS}
    return {name: flags[WARMUP:] for name, flags in model.predict(trial.frames).items()}


def _export(folder, trial, flags):
    path = folder / f"{trial.seed}-{trial.scenario}"
    with path.with_suffix(".jsonl").open("x", encoding="utf-8", newline="\n") as target:
        for row in observations(trial):
            target.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    audit = dict(seed=trial.seed, scenario=trial.scenario, faults=trial.faults, outages=trial.outages,
                 warmup=trial.frames[:WARMUP], frames=trial.evaluated, predictions=flags)
    with path.with_suffix(".audit.json").open("x", encoding="utf-8") as target:
        json.dump(audit, target, allow_nan=False, separators=(",", ":"))


def benchmark(seed=DEFAULT_SEED, runs=DEFAULT_RUNS, *, traces=None):
    if type(seed) is not int or not 0 <= seed <= 2**32 - 1:
        raise ValueError("Choose a seed in the uint32 range.")
    if type(runs) is not int or not 1 <= runs <= 100:
        raise ValueError("Choose between 1 and 100 paired runs.")
    import sklearn

    train = list(healthy("training", seed, BASELINE))
    calibration = list(healthy("calibration", seed, BASELINE + WARMUP))
    model = Detectors(train, calibration, seed)
    if traces is not None:
        traces.mkdir(parents=True, exist_ok=False)
    pooled = {m: Counts() for m in METHODS}
    cases = {}
    for scenario in SCENARIOS:
        metrics = {}
        replicas = []
        for test_seed in range(seed, seed + runs):
            trial = simulate(scenario, test_seed)
            predictions = decisions(model, trial)
            events = trial.outages if scenario == "outage" else trial.faults
            detail = {}
            for method, flags in predictions.items():
                if len(flags) != MINUTES:
                    raise ValueError("Incomplete simulation.")
                counts = metrics.setdefault(method, Counts())
                previous = len(counts.delays)
                counts.add(flags, events)
                detail[method] = counts.delays[previous:]
                if scenario != "outage":
                    pooled[method].add(flags, events)
            replicas.append(dict(seed=test_seed, delays=detail))
            if test_seed == seed:
                example = dict(seed=test_seed, intervals=events, readings=trial.evaluated,
                               alarms={name: list(ranges(flags)) for name, flags in predictions.items()})
            if traces is not None:
                _export(traces, trial, predictions)
        cases[scenario] = dict(metrics={m: c.metrics() for m, c in metrics.items()},
                               example=example, runs=replicas)
    return dict(schema="pump-comparison-v1", synthetic=True,
                settings=dict(seed=seed, runs=runs, minutes=MINUTES, cadence_seconds=60,
                              training_minutes=BASELINE, calibration_minutes=BASELINE, warmup_minutes=WARMUP,
                              quantile=QUANTILE, window=WINDOW, trees=TREES, forest_samples=256,
                              sklearn=sklearn.__version__, center=model.center, scale=model.scale,
                              cutoffs=model.cutoffs, timeouts=TIMEOUTS),
                equipment={m: c.metrics() for m, c in pooled.items()}, scenarios=cases)


def serialize(report):
    return json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--output", type=Path, required=True, help="new JSON report file")
    parser.add_argument("--traces", type=Path, help="new directory for v1 JSONL and separate decision logs")
    args = parser.parse_args(argv)
    try:
        if args.output.exists() or args.output.is_symlink():
            parser.error("Choose a new report file.")
        report = benchmark(args.seed, args.runs, traces=args.traces)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8", newline="\n") as target:
            target.write(serialize(report))
    except ImportError:
        parser.error("Install analytics/requirements-comparison.txt to run this experiment.")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Synthetic pump benchmark: {args.runs} runs per scenario, {MINUTES} minutes each.")
    print("Method         Accuracy  Precision  Recall    F1      FPR   Events   Median delay (min)")
    for name, stats in {**report["equipment"], **report["scenarios"]["outage"]["metrics"]}.items():
        rates = [stats[k] for k in ("accuracy", "precision", "recall", "f1", "false_positive_rate")]
        print(f"{name:12s}", " ".join(f"{v:8.2%}" if v is not None else "       —" for v in rates),
              f"  {stats['detected']}/{stats['events']}   {stats['median_delay']}")
    print(f"Saved {args.output}")


if __name__ == "__main__":
    main()
