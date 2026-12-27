#!/usr/bin/env python3
"""多轮存量迭代评测脚本（Iterative Suite Runner）。

特点：
- 每轮以 persist=True 运行 run_agent_task（成功则 agent 自身写回 base）
- 每轮后验：在 base 上再跑一次 pytest 做外部验证；失败则回滚 base
- 跨轮回归检测：本轮 pytest 失败但上一轮通过 → regression_introduced=True
- 逐轮 JSONL + 汇总 JSON/MD 输出（可直接用于面试 / Benchmark 报表）
- stop_on_failure=True（默认）：某轮失败后停掉该项目后续轮次

用法：
    python scripts/run_iterative_suite.py \
        --suite scripts/iterative_suite.example.json \
        --out-dir /tmp/iter_run1

前置条件：
- MCP Server + Celery worker 已启动（run_agent_task.apply 会同步跑 worker 侧状态机）
- Redis db=1 可用
- 3 个项目的 base 目录已准备（见 scripts/setup_iterative_projects.py）
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tasks import (  # noqa: E402
    HOST_WORKSPACES_ROOT,
    _compute_files_hash,
    _rollback_base_from_snapshot,
    load_base_files,
    redis_client,
    run_agent_task,
)


# ----------------------------------------------------------- 辅助
def _cleanup_idem_keys(rc):
    for pat in ("idem:*", "task_result:*"):
        try:
            keys = list(rc.scan_iter(pat))
            if keys:
                rc.delete(*keys)
        except Exception:
            pass


def _backup_base(base_dir: str, backup_dir: str) -> None:
    if os.path.isdir(backup_dir):
        shutil.rmtree(backup_dir)
    if not os.path.isdir(base_dir):
        return
    shutil.copytree(
        base_dir, backup_dir, symlinks=True,
        ignore=shutil.ignore_patterns(".git", ".snapshots", "__pycache__", ".pytest_cache"),
    )


def _restore_base(base_dir: str, backup_dir: str) -> None:
    if not os.path.isdir(backup_dir):
        return
    if os.path.isdir(base_dir):
        shutil.rmtree(base_dir)
    shutil.copytree(backup_dir, base_dir, symlinks=True)


def _run_pytest_in_base(base_dir: str, timeout: int = 180):
    """在 base 上跑 pytest，返回 (passed, rc, out_tail)。"""
    env = os.environ.copy()
    env["PYTHONPATH"] = base_dir + os.pathsep + env.get("PYTHONPATH", "")
    try:
        p = subprocess.run(
            [sys.executable, "-m", "pytest", ".", "-q", "-p", "no:cacheprovider"],
            cwd=base_dir, env=env, text=True, capture_output=True, timeout=timeout,
        )
        out = (p.stdout or "") + (p.stderr or "")
        passed = p.returncode in (0, 5)  # 5 = collected 0 items
        return passed, p.returncode, out[-1500:]
    except subprocess.TimeoutExpired:
        return False, 124, f"pytest timeout after {timeout}s"
    except Exception as e:
        return False, 1, str(e)


def _load_trace(traces_dir: str, task_id: str) -> dict:
    path = os.path.join(traces_dir, f"{task_id}.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _extract_error_counts(error_log: str) -> dict:
    counts = {"ruff_errors": 0, "mypy_errors": 0, "pytest_failures": 0}
    if not error_log:
        return counts
    m = re.search(r"Found (\d+) errors?", error_log)
    if m:
        counts["mypy_errors"] = int(m.group(1))
    m = re.search(r"(\d+) failed", error_log)
    if m:
        counts["pytest_failures"] = int(m.group(1))
    return counts


# ----------------------------------------------------------- 单轮
def run_round(proj: dict, round_spec: dict, base_dir: str, traces_dir: str,
              base_hash_before: str, prev_pytest_passed: bool) -> tuple[dict, bool]:
    _cleanup_idem_keys(redis_client)

    requirement = round_spec["requirement"]
    enable_decomposer = round_spec.get("enable_decomposer")
    if enable_decomposer is None:
        enable_decomposer = proj.get("enable_decomposer")
    project_id = proj["project_id"]

    t0 = time.time()
    try:
        async_result = run_agent_task.apply(
            args=(requirement, project_id, True, None, True, enable_decomposer)
        )
        task_id = getattr(async_result, "id", None) or f"iter_{uuid.uuid4().hex[:8]}"
        result = async_result.get()
    except Exception as e:
        task_id = f"iter_{uuid.uuid4().hex[:8]}"
        result = {"status": "FAILED", "error": f"runner exception: {e}", "patch": ""}
    duration_ms = int((time.time() - t0) * 1000)

    result = result or {}
    status = result.get("status", "FAILED")
    trace = _load_trace(traces_dir, task_id)
    extra = trace.get("extra") or {}

    error_type = extra.get("error_type") or result.get("error_type")
    if status == "SUCCESS" and not error_type:
        error_type = None
    if status != "SUCCESS" and not error_type:
        error_type = "UNKNOWN"

    pytest_passed = False
    pytest_rc = None
    pytest_out = ""
    regression_introduced = False

    if status == "SUCCESS":
        pytest_passed, pytest_rc, pytest_out = _run_pytest_in_base(base_dir)
        if not pytest_passed and prev_pytest_passed:
            regression_introduced = True
        if not pytest_passed:
            ok_rb, msg_rb = _rollback_base_from_snapshot(project_id, task_id)
            print(f"   ↻ rollback base: {ok_rb} ({msg_rb})")

    base_hash_after = base_hash_before
    if status == "SUCCESS" and pytest_passed:
        try:
            base_hash_after = _compute_files_hash(load_base_files(project_id))
        except Exception:
            base_hash_after = base_hash_before

    error_log = (result.get("error") or extra.get("error") or "")
    err_counts = _extract_error_counts(error_log)

    # 🌟 stage2: subtask 指标
    _sub_dag = trace.get("subtask_dag") or {}
    _sub_res = trace.get("subtask_results") or {}
    subtasks_total = len(_sub_dag.get("subtasks") or [])
    subtasks_succeeded = sum(1 for v in _sub_res.values() if v == "SUCCESS")
    subtasks_failed = sum(1 for v in _sub_res.values() if v == "FAILED")
    subtasks_skipped = sum(1 for v in _sub_res.values() if v == "SKIPPED")
    subtask_mode = bool(trace.get("subtask_mode", False))
    decomposition_fallback_reason = trace.get("decomposition_fallback_reason") or ""

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "suite_id": proj.get("suite_id"),
        "project_id": project_id,
        "round": int(round_spec.get("round", 0)),
        "task_id": task_id,
        "requirement_hash": hashlib.sha256(requirement.encode("utf-8")).hexdigest()[:16],
        "requirement_preview": requirement[:200],
        "status": status,
        "phase": trace.get("phase"),
        "attempt": int(trace.get("attempt") or 1),
        "error_type": error_type,
        "same_error_count": int(trace.get("same_error_count") or 0),
        "fixer_hallucination_count": int(trace.get("fixer_hallucination_count") or 0),
        "baseline_tests_generated": bool(trace.get("baseline_tests_generated", False)),
        "baseline_signatures_count": int(trace.get("baseline_signatures_count") or 0),
        "total_ms": int(trace.get("total_ms") or duration_ms),
        "total_input_tokens": int(trace.get("total_input_tokens") or 0),
        "total_output_tokens": int(trace.get("total_output_tokens") or 0),
        "per_model_tokens": trace.get("per_model_tokens") or {},
        "per_role_tokens": trace.get("per_role_tokens") or {},
        "spans_count": len(trace.get("spans") or []),
        "changed_files_count": len(result.get("files") or {}),
        "committed": bool(result.get("committed", False)),
        "patch_length": len(result.get("patch") or ""),
        "pytest_passed": pytest_passed,
        "pytest_rc": pytest_rc,
        "pytest_out_tail": pytest_out[-500:] if pytest_out else "",
        "regression_introduced": regression_introduced,
        "base_hash_before": base_hash_before,
        "base_hash_after": base_hash_after,
        "ruff_errors": err_counts["ruff_errors"],
        "mypy_errors": err_counts["mypy_errors"],
        "pytest_failures": err_counts["pytest_failures"],
        "error_log_preview": (error_log or "")[:600],
        "plan_length": int(trace.get("plan_length") or 0),
        # 🌟 stage2: subtask 指标
        "enable_decomposer": enable_decomposer,
        "subtask_mode": subtask_mode,
        "subtasks_total": subtasks_total,
        "subtasks_succeeded": subtasks_succeeded,
        "subtasks_failed": subtasks_failed,
        "subtasks_skipped": subtasks_skipped,
        "decomposition_fallback_reason": decomposition_fallback_reason,
    }
    return record, pytest_passed


# ----------------------------------------------------------- 汇总
def _summarize(records: list[dict], proj_summaries: list[dict], run_id: str, out_dir: str):
    total = len(records)
    subtask_mode_rounds = sum(1 for r in records if r.get("subtask_mode"))
    subtask_fallback_rounds = sum(1 for r in records if r.get("decomposition_fallback_reason"))
    subtasks_total_sum = sum(int(r.get("subtasks_total") or 0) for r in records)
    subtasks_succeeded_sum = sum(int(r.get("subtasks_succeeded") or 0) for r in records)
    subtasks_failed_sum = sum(int(r.get("subtasks_failed") or 0) for r in records)
    subtasks_skipped_sum = sum(int(r.get("subtasks_skipped") or 0) for r in records)
    succeeded = sum(1 for r in records if r["status"] == "SUCCESS")
    pytest_passed_cnt = sum(1 for r in records if r["pytest_passed"])
    regressions = sum(1 for r in records if r["regression_introduced"])
    total_in = sum(r["total_input_tokens"] for r in records)
    total_out = sum(r["total_output_tokens"] for r in records)
    avg_attempts = (sum(r["attempt"] for r in records) / total) if total else 0.0
    avg_ms = (sum(r["total_ms"] for r in records) / total) if total else 0.0

    error_type_counts: dict[str, int] = {}
    for r in records:
        if r["status"] != "SUCCESS":
            et = r.get("error_type") or "UNKNOWN"
            error_type_counts[et] = error_type_counts.get(et, 0) + 1

    # 每角色 token 汇总
    role_tokens: dict[str, dict[str, int]] = {}
    for r in records:
        for role, tok in (r.get("per_role_tokens") or {}).items():
            if not isinstance(tok, dict):
                continue
            d = role_tokens.setdefault(str(role), {"in": 0, "out": 0})
            d["in"] += int(tok.get("in") or 0)
            d["out"] += int(tok.get("out") or 0)

    summary = {
        "run_id": run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "totals": {
            "rounds_total": total,
            "rounds_success": succeeded,
            "rounds_pytest_passed": pytest_passed_cnt,
            "round_success_rate": (succeeded / total) if total else 0.0,
            "round_pytest_pass_rate": (pytest_passed_cnt / total) if total else 0.0,
            "regressions_introduced": regressions,
            "total_tokens_in": total_in,
            "total_tokens_out": total_out,
            "avg_attempts": avg_attempts,
            "avg_ms": avg_ms,
            "error_type_counts": error_type_counts,
            "subtask_mode_rounds": subtask_mode_rounds,
            "subtask_fallback_rounds": subtask_fallback_rounds,
            "subtasks_total": subtasks_total_sum,
            "subtasks_succeeded": subtasks_succeeded_sum,
            "subtasks_failed": subtasks_failed_sum,
            "subtasks_skipped": subtasks_skipped_sum,
        },
        "per_role_tokens": role_tokens,
        "projects": proj_summaries,
        "outputs": {
            "iterations_jsonl": os.path.join(out_dir, "_iterations.jsonl"),
            "summary_json": os.path.join(out_dir, "summary.json"),
            "summary_md": os.path.join(out_dir, "summary.md"),
        },
    }
    return summary


def _write_summary(summary: dict) -> None:
    with open(summary["outputs"]["summary_json"], "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    with open(summary["outputs"]["summary_md"], "w", encoding="utf-8") as f:
        t = summary["totals"]
        f.write(f"# Iterative Benchmark `{summary['run_id']}`\n\n")
        f.write(f"- rounds_total: {t['rounds_total']}\n")
        f.write(f"- rounds_success: {t['rounds_success']} ({t['round_success_rate']*100:.1f}%)\n")
        f.write(f"- rounds_pytest_passed: {t['rounds_pytest_passed']} ({t['round_pytest_pass_rate']*100:.1f}%)\n")
        f.write(f"- regressions_introduced: {t['regressions_introduced']}\n")
        f.write(f"- tokens: in={t['total_tokens_in']} out={t['total_tokens_out']}\n")
        f.write(f"- avg_attempts: {t['avg_attempts']:.2f}\n")
        f.write(f"- avg_ms: {t['avg_ms']:.0f}\n")
        f.write(f"- subtask_mode_rounds: {t.get('subtask_mode_rounds', 0)}\n")
        f.write(f"- subtask_fallback_rounds: {t.get('subtask_fallback_rounds', 0)}\n")
        f.write(
            f"- subtasks: total={t.get('subtasks_total', 0)} "
            f"succeeded={t.get('subtasks_succeeded', 0)} "
            f"failed={t.get('subtasks_failed', 0)} "
            f"skipped={t.get('subtasks_skipped', 0)}\n"
        )
        f.write("\n## Error types\n")
        for et, cnt in sorted(t["error_type_counts"].items()):
            f.write(f"- {et}: {cnt}\n")
        f.write("\n## Projects\n")
        for p in summary["projects"]:
            f.write(f"- {p['project_id']}: {p['rounds_success']}/{p['rounds_run']} rounds OK\n")
        f.write("\n## Per-role tokens\n")
        for role, tok in sorted(summary["per_role_tokens"].items()):
            f.write(f"- {role}: in={tok['in']} out={tok['out']}\n")


# ----------------------------------------------------------- 主流程
def run_suite(suite_specs: list[dict], run_id: str | None = None,
              traces_dir: str | None = None, out_dir: str | None = None,
              stop_on_failure: bool = True) -> dict:
    run_id = run_id or f"iter_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    traces_dir = traces_dir or os.path.join(
        os.path.expanduser("~/.coding_agent_cache"), "traces"
    )
    out_dir = out_dir or os.path.join(
        os.path.expanduser("~/.coding_agent_cache"), "iterative_benchmarks", run_id
    )
    os.makedirs(out_dir, exist_ok=True)
    jsonl_path = os.path.join(out_dir, "_iterations.jsonl")

    all_records: list[dict] = []
    project_summaries: list[dict] = []

    for proj in suite_specs:
        project_id = proj["project_id"]
        proj["suite_id"] = run_id
        base_dir = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")

        if not os.path.isdir(base_dir):
            print(f"⚠️ 跳过 {project_id}：base 目录不存在 {base_dir}")
            continue

        # 备份 initial base
        backup_dir = os.path.join(out_dir, f"backup_{project_id}")
        _backup_base(base_dir, backup_dir)

        try:
            base_hash = _compute_files_hash(load_base_files(project_id))
        except Exception:
            base_hash = ""

        prev_pytest_passed, _, _ = _run_pytest_in_base(base_dir)

        proj_records: list[dict] = []
        for round_spec in proj["rounds"]:
            rn = int(round_spec.get("round", 0))
            print(f"\n=== [{project_id}] Round {rn} ===")

            record, cur_pytest_passed = run_round(
                proj, round_spec, base_dir, traces_dir,
                base_hash, prev_pytest_passed,
            )
            proj_records.append(record)
            all_records.append(record)

            with open(jsonl_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

            if record["status"] == "SUCCESS" and cur_pytest_passed:
                base_hash = record["base_hash_after"] or base_hash
                prev_pytest_passed = True
                print(f"✅ Round {rn} 成功 (attempt={record['attempt']}, "
                      f"tokens={record['total_input_tokens']}/{record['total_output_tokens']})")
            else:
                print(f"❌ Round {rn} 失败 (error_type={record['error_type']}, "
                      f"attempt={record['attempt']})")
                if stop_on_failure:
                    print("⛔ stop_on_failure=True，跳过该项目后续轮次")
                    break
                # 继续下一轮时恢复 base 到 initial 备份（安全网）
                _restore_base(base_dir, backup_dir)
                try:
                    base_hash = _compute_files_hash(load_base_files(project_id))
                except Exception:
                    base_hash = ""
                prev_pytest_passed = True  # 恢复后状态为 initial（假设 initial 通过）

        project_summaries.append({
            "project_id": project_id,
            "rounds_total": len(proj["rounds"]),
            "rounds_run": len(proj_records),
            "rounds_success": sum(
                1 for r in proj_records if r["status"] == "SUCCESS" and r["pytest_passed"]
            ),
            "avg_attempts": (
                sum(r["attempt"] for r in proj_records) / len(proj_records)
                if proj_records else 0.0
            ),
        })

    summary = _summarize(all_records, project_summaries, run_id, out_dir)
    _write_summary(summary)

    print("\n" + "=" * 50)
    print("📊 Iterative Suite Summary")
    print("=" * 50)
    print(json.dumps(summary["totals"], ensure_ascii=False, indent=2))
    print("\n📁 输出:")
    for k, v in summary["outputs"].items():
        print(f"  {k}: {v}")
    return summary


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--suite", required=True, help="iterative suite JSON 文件")
    p.add_argument("--run-id", default=None)
    p.add_argument("--traces-dir", default=None)
    p.add_argument("--out-dir", default=None)
    p.add_argument("--continue-on-failure", action="store_true",
                   help="某轮失败后继续跑下一轮（默认 stop，跳过该项目后续轮次）")
    args = p.parse_args()

    with open(args.suite, "r", encoding="utf-8") as f:
        specs = json.load(f)

    run_suite(
        specs,
        run_id=args.run_id,
        traces_dir=args.traces_dir,
        out_dir=args.out_dir,
        stop_on_failure=not args.continue_on_failure,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())