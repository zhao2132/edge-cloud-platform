from datetime import datetime, timedelta, timezone
import json
from statistics import median

import pytest

from analytics.dataset import DEFAULT_START, generate, main, write_dataset
from app.contract import TelemetryV1


def test_generated_rows_are_valid_telemetry_with_labels_and_reproducible():
    rows = list(generate(60, 42))
    assert rows == list(generate(60, 42))
    assert rows != list(generate(60, 43))
    assert {row["truth"]["phase"] for row in rows} == {"normal", "degrading", "high_risk"}
    for row in rows:
        assert set(row) == {"telemetry", "truth"}
        sample = TelemetryV1.model_validate(row["telemetry"])
        assert sample.device_id == "101"
        assert type(sample.value) is float
        assert sample.observed_at.utcoffset() == timedelta(0)
        assert sample.observed_at == DEFAULT_START + timedelta(minutes=row["truth"]["step"])
        units = {"1001": "°C", "1002": "mm/s", "1003": "L/min"}
        assert sample.unit == units[sample.point_id]


def test_degradation_shows_in_all_three_points():
    rows = list(generate())

    def centre(phase, point):
        return median(row["telemetry"]["value"] for row in rows
                      if row["truth"]["phase"] == phase and row["truth"]["artifact"] == "clean"
                      and row["telemetry"]["point_id"] == point)

    for point in ("1001", "1002"):
        assert centre("normal", point) < centre("degrading", point) < centre("high_risk", point)
    assert centre("normal", "1003") > centre("degrading", "1003") > centre("high_risk", "1003")


def test_cleaning_artifacts_can_be_detected_in_arrival_order():
    rows = list(generate(60))
    expected = {"clean", "quality_error", "quality_lost", "duplicate", "late", "outlier"}
    assert {row["truth"]["artifact"] for row in rows} == expected
    assert len(rows) == 60 * 3 - 2 + 1
    assert {row["telemetry"]["quality"] for row in rows} == {"NORMAL", "ERROR", "LOST"}
    previous = []
    for row in rows:
        sample = row["telemetry"]
        step = row["truth"]["step"]
        artifact = row["truth"]["artifact"]
        if artifact == "duplicate":
            assert any(p["telemetry"] == sample for p in previous)
        if artifact == "late":
            assert any(p["truth"]["step"] > step for p in previous)
        if artifact.startswith("quality_"):
            assert sample["quality"] != "NORMAL" and sample["value"] == 0.0
        assert not (sample["point_id"] == "1003" and step % 41 == 7)
        previous.append(row)


def test_cli_writes_utf8_jsonl_and_refuses_overwrite(tmp_path):
    path = tmp_path / "samples" / "dataset.jsonl"
    main(["--output", str(path), "--samples", "60", "--seed", "9",
          "--start", "2026-01-01T08:00:00+08:00"])
    assert [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] == list(generate(60, 9))
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_dataset(path, samples=60)
    assert path.read_bytes() == original


@pytest.mark.parametrize("samples,start", [
    (59, DEFAULT_START),
    (60, datetime(2026, 1, 1)),
    (60, datetime(9999, 12, 31, 23, 59, tzinfo=timezone.utc)),
])
def test_invalid_parameters_do_not_create_file(tmp_path, samples, start):
    path = tmp_path / "invalid.jsonl"
    with pytest.raises(ValueError):
        write_dataset(path, samples=samples, start=start)
    assert not path.exists()
