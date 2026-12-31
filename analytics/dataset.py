"""Generate labelled, synthetic pump telemetry for data engineering exercises."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random


DEFAULT_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
MIN_SAMPLES = 60
POINTS = (
    ("1001", "pump_temperature", "°C"),
    ("1002", "pump_vibration", "mm/s"),
    ("1003", "pump_flow", "L/min"),
)


def _validate(samples, start):
    if type(samples) is not int or samples < MIN_SAMPLES:
        raise ValueError(f"samples must be an integer of at least {MIN_SAMPLES}")
    if not isinstance(start, datetime) or start.utcoffset() is None:
        raise ValueError("start must be a timezone-aware timestamp")
    try:
        start = start.astimezone(timezone.utc)
        start + timedelta(minutes=samples - 1)
    except OverflowError as error:
        raise ValueError("sample times exceed the supported date range") from error
    return start


def _phase(step, samples):
    normal_end = 2 * samples // 5
    degradation_end = 4 * samples // 5
    if step < normal_end:
        return "normal", 0.0
    if step < degradation_end:
        degradation = (step - normal_end + 1) / (degradation_end - normal_end)
        return "degrading", degradation
    return "high_risk", 1.0


def pump_values(step, degradation, rng):
    # Small periodic load variations accompany a gradually worsening scenario.
    load = math.sin(step * math.tau / 30)
    temperature = 45 + 16 * degradation + 0.6 * load + rng.uniform(-0.4, 0.4)
    vibration = 2.1 + 4.5 * degradation + 0.12 * load + rng.uniform(-0.08, 0.08)
    flow = 85 - 30 * degradation + 1.5 * load + rng.uniform(-0.8, 0.8)
    return (round(temperature, 3), round(vibration, 3), round(flow, 3))


def generate(samples=720, seed=42, start=DEFAULT_START):
    """Yield one row per reported point, in deterministic simulated arrival order."""
    start = _validate(samples, start)
    rng = random.Random(seed)
    delayed = []
    for step in range(samples):
        phase, degradation = _phase(step, samples)
        observed = (start + timedelta(minutes=step)).isoformat().replace("+00:00", "Z")
        held = []
        for (point, name, unit), value in zip(POINTS, pump_values(step, degradation, rng)):
            # Missing samples are absent. Reported quality failures retain finite
            # placeholder values that a subsequent cleaner should disregard.
            if point == "1003" and step % 41 == 7:
                continue
            quality, artifact = "NORMAL", "clean"
            if point == "1001" and step % 73 == 19:
                quality, value, artifact = "LOST", 0.0, "quality_lost"
            elif point == "1002" and step % 59 == 12:
                quality, value, artifact = "ERROR", 0.0, "quality_error"
            elif point == "1003" and step % 79 == 31:
                value, artifact = 160.0, "outlier"
            elif point == "1001" and step % 67 == 28 and step < samples - 1:
                artifact = "late"
            row = {
                "telemetry": {
                    "spec_version": "1.0",
                    "device_id": "101",
                    "point_id": point,
                    "name": name,
                    "value": value,
                    "quality": quality,
                    "unit": unit,
                    "observed_at": observed,
                },
                "truth": {"step": step, "phase": phase, "artifact": artifact},
            }
            if artifact == "late":
                held.append(row)
            else:
                yield row
                if point == "1002" and step % 47 == 17 and artifact == "clean":
                    yield {"telemetry": row["telemetry"].copy(),
                           "truth": {**row["truth"], "artifact": "duplicate"}}
        # Publish the previous step's delayed sample after the current step.
        yield from delayed
        delayed = held
    yield from delayed


def write_dataset(output: Path, *, samples=720, seed=42, start=DEFAULT_START):
    """Stream JSON Lines to a new file and return its actual row count."""
    start = _validate(samples, start)
    # Fail fast on existing destinations, including symlinks to an existing file.
    output.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with output.open("x", encoding="utf-8", newline="\n") as target:
        for row in generate(samples, seed, start):
            target.write(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
            count += 1
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new JSON Lines (.jsonl) file")
    parser.add_argument("--seed", type=int, default=42, help="deterministic random seed")
    parser.add_argument("--samples", type=int, default=720, help="one-minute time steps (minimum 60)")
    parser.add_argument("--start", default="2026-01-01T00:00:00Z", help="ISO-8601 timestamp with timezone")
    args = parser.parse_args(argv)
    try:
        start = datetime.fromisoformat(args.start)
        count = write_dataset(args.output, samples=args.samples, seed=args.seed, start=start)
    except (ValueError, OSError, OverflowError) as error:
        parser.error(str(error))
    print(f"Wrote {count} synthetic telemetry rows over {args.samples} one-minute time steps.")


if __name__ == "__main__":
    main()
