import json
import os
from scripts.compare_baseline import compare_greenfield, compare_iterative


def test_compare_greenfield_delta(tmp_path):
    bench = tmp_path / "bench_x"
    bench.mkdir()
    (bench / "report.json").write_text(json.dumps({
        "summary": {
            "total": 13, "success": 12, "failed": 1,
            "success_rate": 12/13, "patch_apply_rate": 12/13,
            "regression_free_rate": 12/13, "avg_attempts": 1.7,
            "total_tokens_in": 160000, "total_tokens_out": 250000,
            "avg_ms": 75000, "p95_ms": 118000,
            "error_type_counts": {"PIPELINE_FAILED": 1},
        }
    }), encoding="utf-8")
    baseline = {
        "greenfield_benchmark_13": {
            "success_rate": 11/13, "patch_apply_rate": 11/13,
            "regression_free_rate": 11/13, "avg_attempts": 1.85,
            "tokens_in": 159354, "tokens_out": 255804,
            "avg_ms": 77307, "p95_ms": 120392,
            "error_type_counts": {"PIPELINE_FAILED": 2},
        }
    }
    r = compare_greenfield(baseline, str(bench))
    assert r is not None
    assert r["success_rate"]["delta"] is not None
    assert r["success_rate"]["latest"] == 12/13