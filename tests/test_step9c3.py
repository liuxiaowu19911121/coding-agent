# tests/test_step9c3.py
import json
import os

from benchmark_runner import evaluate_patch_on_repo, run_benchmark_suite
from metrics_aggregator import (
    aggregate_metrics,
    load_task_metrics,
    to_prometheus_text,
)
from otel_exporter import export_otel_jsonl, trace_json_to_otel


def _write_traces(tmp_path):
    traces = tmp_path / "traces"
    traces.mkdir()

    # 任务 1：成功
    t1 = {
        "task_id": "t1",
        "status": "SUCCESS",
        "mode": "existing",
        "project_id": "p1",
        "phase": "SUCCESS",
        "attempt": 1,
        "total_ms": 1000,
        "total_input_tokens": 100,
        "total_output_tokens": 50,
        "per_model_tokens": {"deepseek-flash": {"in": 100, "out": 50}},
        "per_role_tokens": {"Coder": {"in": 60, "out": 30}},
        "committed": False,
        "fixer_hallucination_count": 0,
        "extra": {"error_type": None, "patch_length": 123},
        "spans": [
            {"name": "Coder_Init", "role": "Coder", "duration_ms": 500,
             "attributes": {"model": "deepseek-flash", "tokens": "in:60, out:30"}}
        ],
    }
    (traces / "t1.json").write_text(json.dumps(t1), encoding="utf-8")

    # 任务 2：失败（预算超限）
    t2 = {
        "task_id": "t2",
        "status": "FAILED",
        "mode": "existing",
        "project_id": "p1",
        "phase": "FAILED",
        "attempt": 3,
        "total_ms": 2000,
        "total_input_tokens": 200,
        "total_output_tokens": 80,
        "per_model_tokens": {"deepseek-flash": {"in": 200, "out": 80}},
        "per_role_tokens": {"Analyzer": {"in": 20, "out": 10}},
        "committed": False,
        "fixer_hallucination_count": 1,
        "extra": {"error_type": "BUDGET_EXCEEDED", "patch_length": 0},
        "spans": [
            {"name": "Analyzer", "role": "Analyzer", "duration_ms": 300,
             "attributes": {"model": "deepseek-flash"}}
        ],
    }
    (traces / "t2.json").write_text(json.dumps(t2), encoding="utf-8")

    # _metrics.jsonl（故意缺 error_type 部分，测试补全逻辑）
    with open(traces / "_metrics.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({
            "ts": "2026-01-01T00:00:00",
            "task_id": "t1",
            "status": "SUCCESS",
            "mode": "existing",
            "project_id": "p1",
            "attempt": 1,
            "total_ms": 1000,
            "total_input_tokens": 100,
            "total_output_tokens": 50,
            "per_model_tokens": {"deepseek-flash": {"in": 100, "out": 50}},
            "per_role_tokens": {"Coder": {"in": 60, "out": 30}},
        }) + "\n")
        f.write(json.dumps({
            "ts": "2026-01-01T00:01:00",
            "task_id": "t2",
            "status": "FAILED",
            "mode": "existing",
            "project_id": "p1",
            "attempt": 3,
            "total_ms": 2000,
            "total_input_tokens": 200,
            "total_output_tokens": 80,
            "per_model_tokens": {"deepseek-flash": {"in": 200, "out": 80}},
            "per_role_tokens": {"Analyzer": {"in": 20, "out": 10}},
        }) + "\n")
    return str(traces)


def test_load_and_aggregate_metrics(tmp_path):
    traces = _write_traces(tmp_path)
    recs = load_task_metrics(traces)
    assert len(recs) == 2
    by_id = {r["task_id"]: r for r in recs}
    assert by_id["t2"]["error_type"] == "BUDGET_EXCEEDED"

    agg = aggregate_metrics(recs)
    assert agg["total_tasks"] == 2
    assert agg["success_tasks"] == 1
    assert agg["failed_tasks"] == 1
    assert agg["by_error_type"]["BUDGET_EXCEEDED"] == 1
    assert agg["tokens"]["total_in"] == 300
    assert agg["tokens"]["total_out"] == 130
    assert agg["hallucination_tasks"] == 1


def test_prometheus_text_contains_expected_metrics(tmp_path):
    traces = _write_traces(tmp_path)
    recs = load_task_metrics(traces)
    text = to_prometheus_text(aggregate_metrics(recs))

    assert "agent_tasks_total" in text
    assert 'status="SUCCESS"' in text
    assert "agent_errors_total" in text
    assert 'error_type="BUDGET_EXCEEDED"' in text
    assert "agent_tokens_total" in text
    assert 'direction="input"' in text
    assert "agent_task_duration_ms_sum" in text
    assert "agent_hallucination_tasks_total" in text


def test_otel_exporter(tmp_path):
    traces = _write_traces(tmp_path)
    out = tmp_path / "out.otel.jsonl"
    n = export_otel_jsonl(traces, str(out))
    assert n == 2
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    payload = json.loads(lines[0])
    assert "resourceSpans" in payload
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) >= 1
    assert spans[0]["traceId"]
    assert spans[0]["spanId"]


def test_evaluate_patch_on_repo_ok_and_fail(tmp_path):
    base = tmp_path / "base"
    (base / "src").mkdir(parents=True)
    (base / "tests").mkdir(parents=True)
    (base / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (base / "tests" / "test_a.py").write_text(
        "from src.a import f\n\ndef test_f():\n    assert f() == 1\n",
        encoding="utf-8",
    )

    # 成功 patch：新增函数并加测试
    ok_patch = (
        "--- /dev/null\n"
        "+++ b/src/b.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def g():\n"
        "+    return 2\n"
        "--- /dev/null\n"
        "+++ b/tests/test_b.py\n"
        "@@ -0,0 +1,4 @@\n"
        "+from src.b import g\n"
        "+\n"
        "+def test_g():\n"
        "+    assert g() == 2\n"
    )
    res = evaluate_patch_on_repo(str(base), ok_patch)
    assert res["patch_applied"] is True
    assert res["regression_passed"] is True

    # 失败 patch：新增一个断言失败的测试（pytest 会 collect 到 test_bad.py）
    bad_patch = (
        "--- /dev/null\n"
        "+++ b/tests/test_bad.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_bad():\n"
        "+    assert False\n"
    )
    res2 = evaluate_patch_on_repo(str(base), bad_patch)
    assert res2["patch_applied"] is True
    assert res2["regression_passed"] is False

    # 空 patch
    res3 = evaluate_patch_on_repo(str(base), "")
    assert res3["patch_applied"] is False


def test_benchmark_suite_with_fake_runner(tmp_path):
    base = tmp_path / "base"
    (base / "src").mkdir(parents=True)
    (base / "tests").mkdir(parents=True)
    (base / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (base / "tests" / "test_a.py").write_text(
        "from src.a import f\n\ndef test_f():\n    assert f() == 1\n",
        encoding="utf-8",
    )

    # 修复：hunk 行数 +1,2（实际 2 行）
    patch = (
        "--- /dev/null\n"
        "+++ b/tests/test_extra.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_extra():\n"
        "+    assert 1 + 1 == 2\n"
    )

    def fake_runner(spec):
        return "fake_tid", {
            "status": "SUCCESS",
            "files": {
                "tests/test_extra.py": "def test_extra():\n    assert 1 + 1 == 2\n"
            },
            "patch": patch,
            "committed": False,
        }

    specs = [{
        "id": "t_ok",
        "requirement": "add extra test",
        "project_id": "p1",
        "base_dir": str(base),
    }]
    report = run_benchmark_suite(
        specs,
        run_id="unit_test_run",
        traces_dir=str(tmp_path / "empty_traces"),
        out_dir=str(tmp_path / "bench_out"),
        runner_fn=fake_runner,
    )
    assert report["summary"]["total"] == 1
    assert report["summary"]["success"] == 1
    assert report["summary"]["patch_apply_rate"] == 1.0
    assert report["summary"]["regression_free_rate"] == 1.0
    assert os.path.isfile(report["paths"]["report_json"])
    assert os.path.isfile(report["paths"]["metrics_prom"])
    assert os.path.isfile(report["paths"]["summary_md"])