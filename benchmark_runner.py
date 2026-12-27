# benchmark_runner.py
"""Benchmark Runner：固定任务集回放 + 确定性评分。

评分维度：
- task_success: 任务状态 SUCCESS
- patch_applied: git apply patch 成功
- regression_passed: 应用 patch 后 pytest 通过（无回归）
- attempts / tokens_in / tokens_out / duration_ms / error_type
- circuit_breaker: 是否命中幻觉/相同错误熔断
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from metrics_aggregator import DEFAULT_TRACES_DIR, aggregate_metrics, to_prometheus_text


def _parse_requirement_names(reqs) -> list[str]:
    """从 requirements 列表过滤出合法 PyPI 包名（忽略自然语言 / 反引号 / 版本约束）。"""
    import re as _re
    if not reqs:
        return []
    out: list[str] = []
    for r in reqs:
        if not isinstance(r, str):
            continue
        r = r.strip()
        if not r:
            continue
        if not _re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', r):
            continue
        out.append(r)
    return out


def _install_requirements_to_dir(
    requirements,
    target_dir: str,
    timeout: int = 180,
) -> tuple[bool, str]:
    """把 requirements 装到隔离目录（--target），不污染宿主机 venv。
    返回 (ok, msg)。空 requirements 直接 ok。
    """
    reqs = _parse_requirement_names(requirements)
    if not reqs:
        return True, ""
    os.makedirs(target_dir, exist_ok=True)
    cmd = [
        sys.executable, "-m", "pip", "install",
        "--quiet", "--disable-pip-version-check",
        "--target", target_dir,
        *reqs,
    ]
    code, out = _run(cmd, cwd=target_dir, timeout=timeout)
    if code != 0:
        return False, f"pip install failed (exit={code}): {out[-800:]}"
    return True, ""

def _run(cmd, cwd, env=None, timeout=120):
    try:
        p = subprocess.run(
            cmd, cwd=cwd, env=env, text=True,
            capture_output=True, timeout=timeout,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"
    except Exception as e:
        return 1, str(e)


def evaluate_patch_on_repo(
    base_dir: str | None,
    patch_str: str,
    test_cmd: list[str] | None = None,
    timeout: int = 120,
    requirements: list | None = None,
) -> dict:
    """在临时仓库副本上应用 patch 并跑 pytest。

    - base_dir=None 时按 greenfield 空仓库处理
    - requirements：Agent 声明的第三方依赖，会装到隔离目录并加到 PYTHONPATH
      解决"Agent 沙箱里装了 pandas 但宿主机没有 → 复测 collection error"问题
    - 返回 {patch_applied, regression_passed, error, pytest_output_tail}
    """
    result = {
        "patch_applied": False,
        "regression_passed": False,
        "error": "",
        "pytest_output_tail": "",
    }
    if not patch_str or not patch_str.strip():
        result["error"] = "empty patch"
        return result

    tmp = tempfile.mkdtemp(prefix="agent_bench_")
    repo = os.path.join(tmp, "repo")
    deps_dir = os.path.join(tmp, "deps")
    try:
        if base_dir and os.path.isdir(base_dir):
            shutil.copytree(
                base_dir, repo,
                symlinks=True,
                ignore=shutil.ignore_patterns(
                    ".git", ".pytest_cache", ".mypy_cache",
                    "__pycache__", ".ruff_cache", ".snapshots",
                ),
            )
        else:
            os.makedirs(repo, exist_ok=True)

        # 🌟 修复：把 requirements 装到隔离目录（不污染宿主机 venv）
        dep_ok, dep_msg = _install_requirements_to_dir(requirements, deps_dir)
        if not dep_ok:
            result["error"] = f"requirements install failed: {dep_msg[:300]}"
            return result

        # 初始化 git 并提交 base
        _run(["git", "init", "-q"], repo)
        _run(["git", "add", "-A"], repo)
        _run(
            ["git", "-c", "user.email=bench@local",
             "-c", "user.name=bench", "commit", "-q", "--allow-empty", "-m", "base"],
            repo,
        )

        patch_path = os.path.join(tmp, "agent.patch")
        with open(patch_path, "w", encoding="utf-8") as f:
            f.write(patch_str)

        code, out = _run(["git", "apply", patch_path], repo)
        if code != 0:
            result["error"] = f"git apply failed: {out[-1000:]}"
            return result
        result["patch_applied"] = True

        if test_cmd is None:
            test_cmd = [sys.executable, "-m", "pytest", ".", "-q"]

        env = os.environ.copy()
        # 🌟 deps_dir 放最前：优先使用隔离目录装的依赖（避免宿主机 venv 版本干扰）
        env["PYTHONPATH"] = deps_dir + os.pathsep + repo + os.pathsep + env.get("PYTHONPATH", "")
        tcode, tout = _run(test_cmd, repo, env=env, timeout=timeout)
        result["pytest_output_tail"] = tout[-2000:]
        result["regression_passed"] = (tcode == 0)
        if tcode == 5:
            result["error"] = "pytest collected 0 items (exit=5)"
        elif tcode != 0:
            result["error"] = f"tests failed (exit={tcode})"
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _default_runner(spec: dict) -> tuple[str, dict]:
    """默认执行器：调用 Celery 任务（同步 apply）。返回 (task_id, result)。"""
    from tasks import run_agent_task

    requirement = spec["requirement"]
    project_id = spec.get("project_id")
    persist = bool(spec.get("persist", False))
    executor_name = spec.get("executor_name")
    force_rerun = bool(spec.get("force_rerun", True))

    enable_decomposer = spec.get("enable_decomposer", None)
    async_result = run_agent_task.apply(
        args=(requirement, project_id, persist, executor_name, force_rerun, enable_decomposer)
    )
    task_id = getattr(async_result, "id", None) or str(uuid.uuid4())
    result = async_result.get()
    return task_id, result


def _load_trace(traces_dir: str, task_id: str) -> dict:
    path = os.path.join(traces_dir, f"{task_id}.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def run_benchmark_suite(
    specs: list[dict],
    run_id: str | None = None,
    traces_dir: str | None = None,
    out_dir: str | None = None,
    runner_fn=None,
    evaluate_patch: bool = True,
) -> dict:
    """运行 benchmark suite 并输出报告。

    spec 字段：
      - id / name: 任务标识
      - requirement: 需求字符串
      - project_id: 存量项目（None=greenfield）
      - base_dir: 评分用的 base 目录（存量通常为 ~/.coding_agent_cache/workspaces/<project_id>/base）
      - persist: 是否持久化（benchmark 默认 False，避免改 base）
      - test_cmd: 可选自定义评分命令
    """
    run_id = run_id or f"bench_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    traces_dir = traces_dir or DEFAULT_TRACES_DIR
    out_dir = out_dir or os.path.join(
        os.path.expanduser("~/.coding_agent_cache"), "benchmarks", run_id
    )
    os.makedirs(out_dir, exist_ok=True)
    runner = runner_fn or _default_runner

    task_records: list[dict] = []
    task_details: list[dict] = []

    for spec in specs:
        spec_id = spec.get("id") or spec.get("name") or uuid.uuid4().hex[:8]
        t0 = time.time()
        try:
            task_id, result = runner(spec)
        except Exception as e:
            task_id, result = "", {
                "status": "FAILED",
                "error": f"runner exception: {e}",
                "patch": "",
            }
        duration_ms = int((time.time() - t0) * 1000)

        result = result or {}
        status = result.get("status", "FAILED")
        patch = result.get("patch") or ""
        trace = _load_trace(traces_dir, task_id) if task_id else {}
        extra = trace.get("extra") or {}

        error_type = (
            extra.get("error_type")
            or result.get("error_type")
            or (None if status == "SUCCESS" else "UNKNOWN")
        )

        eval_res = {
            "patch_applied": False,
            "regression_passed": False,
            "error": "",
            "pytest_output_tail": "",
        }
        if evaluate_patch and status == "SUCCESS" and patch:
            # 🌟 修复：从 trace 取 requirements 传给评分环境
            # trace 里有 state.requirements；缺失时 fallback 到 spec 配置
            _reqs = trace.get("requirements") or spec.get("requirements") or []
            eval_res = evaluate_patch_on_repo(
                spec.get("base_dir"),
                patch,
                test_cmd=spec.get("test_cmd"),
                timeout=int(spec.get("eval_timeout", 120)),
                requirements=_reqs,
            )
            if not eval_res["patch_applied"]:
                error_type = error_type or "PATCH_APPLY_FAILED"
            elif not eval_res["regression_passed"]:
                error_type = error_type or "REGRESSION_FAILED"

        _sub_dag = trace.get("subtask_dag") or {}
        _sub_res = trace.get("subtask_results") or {}
        subtasks_total = len(_sub_dag.get("subtasks") or [])
        subtasks_succeeded = sum(1 for v in _sub_res.values() if v == "SUCCESS")
        subtasks_failed = sum(1 for v in _sub_res.values() if v == "FAILED")
        subtasks_skipped = sum(1 for v in _sub_res.values() if v == "SKIPPED")
        subtask_mode = bool(trace.get("subtask_mode", False))
        decomposition_fallback_reason = trace.get("decomposition_fallback_reason") or ""
        _enable_decomposer = spec.get("enable_decomposer", None)

        rec = {
            "spec_id": spec_id,        # 🌟 补上
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "task_id": task_id or f"{run_id}:{spec_id}",
            "status": status,
            "mode": "existing" if spec.get("project_id") else "greenfield",
            "project_id": spec.get("project_id"),
            "phase": trace.get("phase"),
            "attempt": int(trace.get("attempt") or 1),
            "total_ms": int(trace.get("total_ms") or duration_ms),
            "total_input_tokens": int(trace.get("total_input_tokens") or 0),
            "total_output_tokens": int(trace.get("total_output_tokens") or 0),
            "per_model_tokens": trace.get("per_model_tokens") or {},
            "per_role_tokens": trace.get("per_role_tokens") or {},
            "error_type": error_type,
            "committed": bool(result.get("committed", False)),
            "patch_length": len(patch or ""),
            "fixer_hallucination_count": int(
                trace.get("fixer_hallucination_count") or 0
            ),
            "baseline_tests_generated": bool(
                trace.get("baseline_tests_generated", False)
            ),
            "changed_files_count": len(result.get("files") or {}),
            # benchmark 评分字段
            "patch_applied": bool(eval_res["patch_applied"]),
            "regression_passed": bool(eval_res["regression_passed"]),
            "eval_error": eval_res["error"],
            "eval_pytest_tail": eval_res["pytest_output_tail"][-500:],  # 🌟 新增
            # 🌟 stage2: subtask 指标
            "enable_decomposer": _enable_decomposer,
            "subtask_mode": subtask_mode,
            "subtasks_total": subtasks_total,
            "subtasks_succeeded": subtasks_succeeded,
            "subtasks_failed": subtasks_failed,
            "subtasks_skipped": subtasks_skipped,
            "decomposition_fallback_reason": decomposition_fallback_reason,
        }
        task_records.append(rec)
        task_details.append({
            "spec_id": spec_id,
            "task_id": task_id,
            "record": rec,
            "pytest_output_tail": eval_res["pytest_output_tail"][-1000:],
        })

    agg = aggregate_metrics(task_records)
    subtask_mode_tasks = sum(1 for r in task_records if r.get("subtask_mode"))
    subtask_fallback_tasks = sum(1 for r in task_records if r.get("decomposition_fallback_reason"))
    subtasks_total_sum = sum(int(r.get("subtasks_total") or 0) for r in task_records)
    subtasks_succeeded_sum = sum(int(r.get("subtasks_succeeded") or 0) for r in task_records)
    subtasks_failed_sum = sum(int(r.get("subtasks_failed") or 0) for r in task_records)
    subtasks_skipped_sum = sum(int(r.get("subtasks_skipped") or 0) for r in task_records)
    total = len(task_records)
    patch_applied_count = sum(1 for r in task_records if r["patch_applied"])
    regression_passed_count = sum(1 for r in task_records if r["regression_passed"])
    circuit_breaker_count = sum(
        1 for r in task_records
        if int(r.get("fixer_hallucination_count") or 0) > 0 or int(r.get("attempt") or 1) >= 5
    )

    report = {
        "run_id": run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": {
            "total": total,
            "success": agg["success_tasks"],
            "failed": agg["failed_tasks"],
            "success_rate": agg["success_rate"],
            "patch_apply_rate": (patch_applied_count / total) if total else 0,
            "regression_free_rate": (regression_passed_count / total) if total else 0,
            "avg_attempts": agg["attempts"]["avg"],
            "total_tokens_in": agg["tokens"]["total_in"],
            "total_tokens_out": agg["tokens"]["total_out"],
            "avg_ms": agg["latency"]["avg_ms"],
            "p95_ms": agg["latency"]["p95_ms"],
            "hallucination_tasks": agg["hallucination_tasks"],
            "circuit_breaker_tasks": circuit_breaker_count,
            "error_type_counts": agg["by_error_type"],
            "subtask_mode_tasks": subtask_mode_tasks,
            "subtask_fallback_tasks": subtask_fallback_tasks,
            "subtasks_total": subtasks_total_sum,
            "subtasks_succeeded": subtasks_succeeded_sum,
            "subtasks_failed": subtasks_failed_sum,
            "subtasks_skipped": subtasks_skipped_sum,
        },
        "aggregate": agg,
        "tasks": task_records,
    }

    report_path = os.path.join(out_dir, "report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    # Prometheus 文本
    prom_path = os.path.join(out_dir, "metrics.prom")
    with open(prom_path, "w", encoding="utf-8") as f:
        f.write(to_prometheus_text(agg))

    # 轻量 JSONL 追加（跨 run 聚合用）
    jsonl_path = os.path.join(out_dir, "_tasks.jsonl")
    with open(jsonl_path, "w", encoding="utf-8") as f:
        for rec in task_records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # Markdown 摘要
    md_path = os.path.join(out_dir, "summary.md")
    with open(md_path, "w", encoding="utf-8") as f:
        s = report["summary"]
        f.write(f"# Benchmark Report `{run_id}`\n\n")
        f.write(f"- total: {s['total']}\n")
        f.write(f"- success: {s['success']} ({s['success_rate']*100:.1f}%)\n")
        f.write(f"- patch_apply_rate: {s['patch_apply_rate']*100:.1f}%\n")
        f.write(f"- regression_free_rate: {s['regression_free_rate']*100:.1f}%\n")
        f.write(f"- avg_attempts: {s['avg_attempts']:.2f}\n")
        f.write(f"- tokens: in={s['total_tokens_in']} out={s['total_tokens_out']}\n")
        f.write(f"- latency: avg={s['avg_ms']:.0f}ms p95={s['p95_ms']}ms\n")
        f.write(f"- hallucination_tasks: {s['hallucination_tasks']}\n")
        f.write(f"- circuit_breaker_tasks: {s['circuit_breaker_tasks']}\n")
        f.write(f"- subtask_mode_tasks: {s.get('subtask_mode_tasks', 0)}\n")
        f.write(f"- subtask_fallback_tasks: {s.get('subtask_fallback_tasks', 0)}\n")
        f.write(
            f"- subtasks: total={s.get('subtasks_total', 0)} "
            f"succeeded={s.get('subtasks_succeeded', 0)} "
            f"failed={s.get('subtasks_failed', 0)} "
            f"skipped={s.get('subtasks_skipped', 0)}\n"
        )
        f.write("\n## Error types\n")
        for et, cnt in sorted(s["error_type_counts"].items()):
            f.write(f"- {et}: {cnt}\n")

    report["paths"] = {
        "report_json": report_path,
        "summary_md": md_path,
        "metrics_prom": prom_path,
        "tasks_jsonl": jsonl_path,
    }
    return report