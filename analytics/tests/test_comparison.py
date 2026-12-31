"""Deterministic simulation, causal alarms and independently scored events."""

import json
from statistics import median

import pytest

from analytics.compare import Counts, benchmark, main, ranges, serialize
from analytics.conditions import MINUTES, SCENARIOS, WARMUP, healthy, observations, simulate
from analytics.dashboard import DEFAULT_COMPARISON
from analytics.detectors import Detectors, METHODS, WINDOW, link_alarm
from app.contract import TelemetryV1


def test_paired_conditions_share_only_healthy_background():
    normal, gradual, sudden, loss = [simulate(name, 47) for name in SCENARIOS]
    assert normal == simulate("normal", 47) and normal != simulate("normal", 48)
    assert list(healthy("training", 47, 12)) != list(healthy("calibration", 47, 12))
    assert len(normal.evaluated) == MINUTES and WARMUP == WINDOW - 1
    assert not normal.outages and not normal.faults
    assert len(gradual.faults) == 1 and len(sudden.faults) == 3
    for trial in (gradual, sudden, loss):
        assert trial.frames[:WARMUP] == normal.frames[:WARMUP]
        for i, frame in enumerate(trial.evaluated):
            if frame is not None and not any(a <= i < b for a, b in trial.faults):
                assert frame == normal.evaluated[i]
    for index, direction in enumerate((1, 1, -1)):
        delta = [direction * (x[index] - y[index]) for x, y in zip(gradual.evaluated, normal.evaluated)]
        assert delta[-1] > 0 and all(a <= b + 1e-9 for a, b in zip(delta, delta[1:]))


def test_loss_is_absent_from_v1_and_short_losses_do_not_page():
    trial = simulate("outage", 42)
    start, end = trial.outages[0]
    frames = trial.evaluated
    rows = list(observations(trial))
    assert len(rows) == 3 * (MINUTES - (end - start) - 3)
    for row in rows:
        assert set(row) == {"telemetry"}
        point = TelemetryV1.model_validate(row["telemetry"])
        minute = point.observed_at.hour * 60 + point.observed_at.minute
        assert frames[minute] is not None and point.value > 0
    assert list(ranges(link_alarm(frames, 1))) == [(32, 33), (start, end), (310, 312)]
    assert list(ranges(link_alarm(frames, 3))) == [(start + 2, end)]
    assert list(ranges(link_alarm(frames, 5))) == [(start + 4, end)]
    with pytest.raises(ValueError):
        list(link_alarm(frames, 0))


def test_event_detection_requires_a_new_alarm_and_never_backdates():
    counts = Counts()
    # The first incident starts during an existing false alarm. The second
    # incident gets a new alert one minute late. The last minute is a tail.
    counts.add([True, True, False, False, False, True, True], [(1, 3), (4, 6)])
    result = counts.metrics()
    assert [result[key] for key in ("tp", "fp", "tn", "fn")] == [2, 2, 1, 2]
    assert counts.delays == [None, 1] and result["event_recall"] == 0.5
    assert result["median_delay"] == result["p90_delay"] == 1
    assert result["false_starts"] == 1 and result["false_positive_rate"] == 2 / 3
    assert result["precision"] == result["recall"] == result["f1"] == 0.5
    clean = Counts()
    clean.add([False] * 5, [])
    assert clean.metrics()["accuracy"] == 1
    assert all(clean.metrics()[key] is None for key in ("recall", "precision", "event_recall", "median_delay"))
    with pytest.raises(ValueError):
        Counts().add([None], [])
    with pytest.raises(ValueError):
        Counts().add([True] * 6, [(1, 4), (3, 5)])


def test_causality_calibration_and_missing_data():
    pytest.importorskip("sklearn")
    calibration = list(healthy("calibration", 19, 811))
    model = Detectors(list(healthy("training", 19, 700)), calibration, 19)
    cutoffs = model.cutoffs.copy()
    prefix = list(healthy("evaluation", 20, 50))
    prior = model.scores(prefix)
    changed = model.scores(prefix + [(99, 20, 1)] * 30)
    mixed = model.predict(prefix + [None] + prefix)
    held_out = model.predict(calibration)
    for name in METHODS:
        assert prior[name] == changed[name][:len(prefix)]
        assert mixed[name][50] is None
        assert sum(held_out[name][WARMUP:]) <= 4
    assert mixed["rolling"][51:51+WARMUP] == [None] * WARMUP
    assert mixed["rolling"][51+WARMUP] is not None and model.cutoffs == cutoffs


@pytest.mark.parametrize("seed,runs", [(-1, 1), (2**32, 1), (0, 0), (1, 101)])
def test_experiment_bounds(seed, runs):
    with pytest.raises(ValueError):
        benchmark(seed, runs)


def test_cli_keeps_decisions_separate_and_preserves_existing_files(tmp_path):
    pytest.importorskip("sklearn")
    report = tmp_path / "experiment.json"
    directory = tmp_path / "traces"
    args = ["--output", str(report), "--traces", str(directory), "--runs", "1", "--seed", "5"]
    main(args)
    original = report.read_bytes()
    assert original == serialize(benchmark(5, 1)).encode()
    assert len(list(directory.glob("*.jsonl"))) == len(list(directory.glob("*.audit.json"))) == 4
    for case in SCENARIOS:
        evidence = json.loads((directory / f"5-{case}.audit.json").read_text())
        assert len(evidence["frames"]) == MINUTES
        assert set(evidence["predictions"]) == (set(METHODS) if case != "outage" else {"gap_1", "gap_3", "gap_5"})
        assert all(set(json.loads(line)) == {"telemetry"}
                   for line in (directory / f"5-{case}.jsonl").read_text(encoding="utf-8").splitlines())
    with pytest.raises(SystemExit):
        main(args)
    assert report.read_bytes() == original


def test_published_benchmark_reproduces_and_matches_independent_metrics(tmp_path):
    pytest.importorskip("sklearn")
    from sklearn.metrics import confusion_matrix, f1_score

    reference = json.loads(DEFAULT_COMPARISON.read_text(encoding="utf-8"))
    report = benchmark(traces=tmp_path / "traces")
    assert report["synthetic"] is True and report["settings"]["runs"] == 20
    assert report["equipment"] == reference["equipment"]
    assert json.loads(serialize(report))["scenarios"] == reference["scenarios"]
    for case, scenario in report["scenarios"].items():
        rows = [json.loads(path.read_text()) for path in
                sorted((tmp_path / "traces").glob(f"*-{case}.audit.json"))]
        for method, stats in scenario["metrics"].items():
            expected, actual, delays = [], [], []
            for row in rows:
                truth = row["outages"] if case == "outage" else row["faults"]
                flags = row["predictions"][method]
                expected.extend(any(a <= i < b for a, b in truth) for i in range(MINUTES))
                actual.extend(flags)
                for start, end in truth:
                    for i in range(start, end):
                        if flags[i] and not flags[i-1]:
                            delays.append(i - start)
                            break
            assert confusion_matrix(expected, actual, labels=[False, True]).ravel().tolist() == [
                stats[k] for k in ("tn", "fp", "fn", "tp")]
            assert stats["f1"] == pytest.approx(f1_score(expected, actual, zero_division=0))
            assert stats["detected"] == len(delays)
            assert stats["median_delay"] == (median(delays) if delays else None)
    for method in METHODS:
        totals = report["equipment"][method]
        assert totals["events"] == 80 and totals["minutes"] == 21600
        for name in ("tp", "fp", "tn", "fn", "detected", "missed"):
            assert totals[name] == sum(report["scenarios"][s]["metrics"][method][name] for s in SCENARIOS[:-1])
