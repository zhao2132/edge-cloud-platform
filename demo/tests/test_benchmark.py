"""Exercise the benchmark through its actual loopback HTTP server."""

import json

import pytest

from demo.benchmark import run_suite, validate_config


@pytest.mark.parametrize("counts,samples,page_size", [
    ([], 5, 2),
    ([0], 5, 2),
    ([129], 5, 2),
    ([8, 8], 5, 2),
    ([1], 0, 2),
    ([1], 10_001, 2),
    ([21], 10_000, 2),
    ([1], 1, 0),
    ([1], 1, 1001),
])
def test_invalid_workload(counts, samples, page_size):
    with pytest.raises(ValueError):
        validate_config(counts, samples, page_size)


def test_fresh_cloud_concurrent_round_trip():
    report = run_suite([1, 3], 3, 2)
    assert report["passed"]
    assert [case["expected"] for case in report["scenarios"]] == [3, 9]
    for case in report["scenarios"]:
        assert case["passed"]
        assert case["ingestion"]["attempted"] == case["ingestion"]["acknowledged"] == case["expected"]
        assert case["ingestion"]["acknowledged_per_second"] > 0
        assert case["storage"]["stored"] == case["expected"]
        assert case["history"]["retrieved"] == case["expected"]
        assert case["history"]["pages_succeeded"] == case["nodes"] * 2
    encoded = json.dumps(report, allow_nan=False)
    for private_field in ('"node_token"', '"api_key"', '"acknowledgements"', '"admin_token"'):
        assert private_field not in encoded
