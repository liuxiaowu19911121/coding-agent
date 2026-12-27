# metrics_aggregator.py
"""错误归因聚合 + Prometheus 文本导出。

输入：
- <traces_dir>/_metrics.jsonl（每个任务一行摘要）
- <traces_dir>/<task_id>.json（完整 trace，按需补全 error_type 等字段）

输出：
- 结构化聚合 dict（可 JSON 落盘）
- Prometheus 文本格式（/metrics 可直接暴露）
"""
import json
import os
from collections import defaultdict

DEFAULT_TRACES_DIR = os.path.join(
    os.path.expanduser("~/.coding_agent_cache"), "traces"
)


def _safe_load_json(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def load_task_metrics(traces_dir: str | None = None) -> list[dict]:
    """读 _metrics.jsonl，按 task_id 去重（保留最新 ts），并尝试从完整 trace 补全字段。"""
    traces_dir = traces_dir or DEFAULT_TRACES_DIR
    metrics_path = os.path.join(traces_dir, "_metrics.jsonl")
    by_task: dict[str, dict] = {}

    if os.path.isfile(metrics_path):
        try:
            with open(metrics_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    tid = rec.get("task_id")
                    if not tid:
                        continue
                    prev = by_task.get(tid)
                    if prev is None or str(rec.get("ts", "")) >= str(prev.get("ts", "")):
                        by_task[tid] = rec
        except OSError:
            pass

    # 兜底：目录里有 trace JSON 但 _metrics.jsonl 缺失时，从完整 trace 造记录
    try:
        for fname in os.listdir(traces_dir):
            if not fname.endswith(".json") or fname.startswith("_"):
                continue
            tid = fname[:-5]
            if tid in by_task:
                continue
            payload = _safe_load_json(os.path.join(traces_dir, fname))
            if not isinstance(payload, dict):
                continue
            extra = payload.get("extra") or {}
            by_task[tid] = {
                "ts": payload.get("exported_at", ""),
                "task_id": tid,
                "status": payload.get("status"),
                "mode": payload.get("mode"),
                "project_id": payload.get("project_id"),
                "phase": payload.get("phase"),
                "attempt": payload.get("attempt", 1),
                "total_ms": payload.get("total_ms", 0),
                "total_input_tokens": payload.get("total_input_tokens", 0),
                "total_output_tokens": payload.get("total_output_tokens", 0),
                "per_model_tokens": payload.get("per_model_tokens", {}),
                "per_role_tokens": payload.get("per_role_tokens", {}),
                "spans_count": len(payload.get("spans", []) or []),
                "error_type": extra.get("error_type"),
                "committed": payload.get("committed", False),
                "patch_length": extra.get("patch_length", 0),
                "fixer_hallucination_count": payload.get("fixer_hallucination_count", 0),
            }
    except OSError:
        pass

    # 若某条记录缺 error_type，尝试从完整 trace 补
    for tid, rec in list(by_task.items()):
        if rec.get("error_type") is None:
            tpath = os.path.join(traces_dir, f"{tid}.json")
            if os.path.isfile(tpath):
                payload = _safe_load_json(tpath)
                if isinstance(payload, dict):
                    extra = payload.get("extra") or {}
                    rec["error_type"] = extra.get("error_type")
                    rec.setdefault("committed", payload.get("committed", False))
                    rec.setdefault("patch_length", extra.get("patch_length", 0))
                    rec.setdefault(
                        "fixer_hallucination_count",
                        payload.get("fixer_hallucination_count", 0),
                    )
                    rec.setdefault(
                        "per_model_tokens", payload.get("per_model_tokens", {}) or {}
                    )
                    rec.setdefault(
                        "per_role_tokens", payload.get("per_role_tokens", {}) or {}
                    )
                    rec.setdefault("attempt", payload.get("attempt", 1))
                    rec.setdefault("total_ms", payload.get("total_ms", 0))
                    rec.setdefault(
                        "total_input_tokens", payload.get("total_input_tokens", 0)
                    )
                    rec.setdefault(
                        "total_output_tokens", payload.get("total_output_tokens", 0)
                    )

    return list(by_task.values())


def aggregate_metrics(task_records: list[dict]) -> dict:
    """按状态 / 错误类型 / 模型 / 角色 / 模式 / 项目 聚合。"""
    total = len(task_records)
    by_status: dict[str, int] = defaultdict(int)
    by_error_type: dict[str, int] = defaultdict(int)
    by_mode: dict[str, int] = defaultdict(int)
    by_project: dict[str, int] = defaultdict(int)
    by_model_tokens: dict[str, dict[str, int]] = defaultdict(
        lambda: {"in": 0, "out": 0}
    )
    by_role_tokens: dict[str, dict[str, int]] = defaultdict(
        lambda: {"in": 0, "out": 0}
    )

    subtask_mode_tasks = 0
    subtask_fallback_tasks = 0
    subtasks_total_sum = 0
    subtasks_succeeded_sum = 0
    subtasks_failed_sum = 0
    subtasks_skipped_sum = 0

    total_in = 0
    total_out = 0
    total_ms = 0
    durations: list[int] = []
    attempts: list[int] = []
    hallucination_tasks = 0
    committed_count = 0

    for rec in task_records:
        status = str(rec.get("status") or "UNKNOWN")
        by_status[status] += 1
        mode = str(rec.get("mode") or "unknown")
        by_mode[mode] += 1
        proj = rec.get("project_id")
        if proj:
            by_project[str(proj)] += 1

        if status != "SUCCESS":
            et = rec.get("error_type") or "UNKNOWN"
            by_error_type[str(et)] += 1

        tin = int(rec.get("total_input_tokens") or 0)
        tout = int(rec.get("total_output_tokens") or 0)
        total_in += tin
        total_out += tout

        dur = int(rec.get("total_ms") or 0)
        total_ms += dur
        durations.append(dur)

        att = int(rec.get("attempt") or 1)
        attempts.append(att)

        if int(rec.get("fixer_hallucination_count") or 0) > 0:
            hallucination_tasks += 1
        if rec.get("committed"):
            committed_count += 1

        if rec.get("subtask_mode"):
            subtask_mode_tasks += 1
        if rec.get("decomposition_fallback_reason"):
            subtask_fallback_tasks += 1
        subtasks_total_sum += int(rec.get("subtasks_total") or 0)
        subtasks_succeeded_sum += int(rec.get("subtasks_succeeded") or 0)
        subtasks_failed_sum += int(rec.get("subtasks_failed") or 0)
        subtasks_skipped_sum += int(rec.get("subtasks_skipped") or 0)

        pm = rec.get("per_model_tokens") or {}
        if isinstance(pm, dict):
            for model, tok in pm.items():
                if isinstance(tok, dict):
                    by_model_tokens[str(model)]["in"] += int(tok.get("in") or 0)
                    by_model_tokens[str(model)]["out"] += int(tok.get("out") or 0)

        pr = rec.get("per_role_tokens") or {}
        if isinstance(pr, dict):
            for role, tok in pr.items():
                if isinstance(tok, dict):
                    by_role_tokens[str(role)]["in"] += int(tok.get("in") or 0)
                    by_role_tokens[str(role)]["out"] += int(tok.get("out") or 0)

    durations_sorted = sorted(durations)

    def pct(p: float) -> int:
        if not durations_sorted:
            return 0
        idx = int(round((len(durations_sorted) - 1) * p))
        return durations_sorted[max(0, min(idx, len(durations_sorted) - 1))]

    successes = by_status.get("SUCCESS", 0)

    return {
        "total_tasks": total,
        "success_tasks": successes,
        "failed_tasks": total - successes,
        "success_rate": (successes / total) if total else 0.0,
        "by_status": dict(by_status),
        "by_error_type": dict(by_error_type),
        "by_mode": dict(by_mode),
        "by_project": dict(by_project),
        "tokens": {
            "total_in": total_in,
            "total_out": total_out,
            "by_model": dict(by_model_tokens),
            "by_role": dict(by_role_tokens),
        },
        "latency": {
            "total_ms": total_ms,
            "avg_ms": (total_ms / total) if total else 0,
            "p50_ms": pct(0.50),
            "p95_ms": pct(0.95),
            "max_ms": durations_sorted[-1] if durations_sorted else 0,
        },
        "attempts": {
            "avg": (sum(attempts) / len(attempts)) if attempts else 0,
            "max": max(attempts) if attempts else 0,
        },
        "hallucination_tasks": hallucination_tasks,
        "committed_tasks": committed_count,
        "subtask": {
            "mode_tasks": subtask_mode_tasks,
            "fallback_tasks": subtask_fallback_tasks,
            "total": subtasks_total_sum,
            "succeeded": subtasks_succeeded_sum,
            "failed": subtasks_failed_sum,
            "skipped": subtasks_skipped_sum,
        },
    }


def _esc_label(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _prom_sample(name: str, labels: dict[str, str] | None, value) -> str:
    if labels:
        label_str = ",".join(f'{k}="{_esc_label(v)}"' for k, v in sorted(labels.items()))
        return f"{name}{{{label_str}}} {value}"
    return f"{name} {value}"


def to_prometheus_text(agg: dict, prefix: str = "agent") -> str:
    """把聚合 dict 转成 Prometheus 文本格式。"""
    lines: list[str] = []

    def add_header(metric: str, mtype: str, help_text: str):
        lines.append(f"# HELP {metric} {help_text}")
        lines.append(f"# TYPE {metric} {mtype}")

    # 任务计数
    add_header(
        f"{prefix}_tasks_total",
        "counter",
        "Total number of agent tasks by status and mode.",
    )
    # by_status 与 by_mode 不是笛卡尔积，单独输出 by_status 和 by_mode 细分
    for status, cnt in sorted(agg["by_status"].items()):
        lines.append(_prom_sample(f"{prefix}_tasks_total", {"status": status}, cnt))
    add_header(
        f"{prefix}_tasks_by_mode_total",
        "counter",
        "Total number of agent tasks by mode.",
    )
    for mode, cnt in sorted(agg["by_mode"].items()):
        lines.append(_prom_sample(f"{prefix}_tasks_by_mode_total", {"mode": mode}, cnt))

    # 错误归因
    add_header(
        f"{prefix}_errors_total",
        "counter",
        "Total number of failed agent tasks by error_type.",
    )
    for et, cnt in sorted(agg["by_error_type"].items()):
        lines.append(_prom_sample(f"{prefix}_errors_total", {"error_type": et}, cnt))

    # Token
    add_header(
        f"{prefix}_tokens_total",
        "counter",
        "Total LLM tokens by model, role and direction.",
    )
    for model, tok in sorted(agg["tokens"]["by_model"].items()):
        lines.append(
            _prom_sample(
                f"{prefix}_tokens_total",
                {"model": model, "direction": "input"},
                tok["in"],
            )
        )
        lines.append(
            _prom_sample(
                f"{prefix}_tokens_total",
                {"model": model, "direction": "output"},
                tok["out"],
            )
        )
    for role, tok in sorted(agg["tokens"]["by_role"].items()):
        lines.append(
            _prom_sample(
                f"{prefix}_tokens_total",
                {"role": role, "direction": "input"},
                tok["in"],
            )
        )
        lines.append(
            _prom_sample(
                f"{prefix}_tokens_total",
                {"role": role, "direction": "output"},
                tok["out"],
            )
        )

    # 延迟 summary
    add_header(
        f"{prefix}_task_duration_ms",
        "summary",
        "Agent task duration in milliseconds.",
    )
    lines.append(f"{prefix}_task_duration_ms_sum {agg['latency']['total_ms']}")
    lines.append(f"{prefix}_task_duration_ms_count {agg['total_tasks']}")
    lines.append(
        _prom_sample(
            f"{prefix}_task_duration_ms",
            {"quantile": "0.5"},
            agg["latency"]["p50_ms"],
        )
    )
    lines.append(
        _prom_sample(
            f"{prefix}_task_duration_ms",
            {"quantile": "0.95"},
            agg["latency"]["p95_ms"],
        )
    )
    lines.append(
        _prom_sample(
            f"{prefix}_task_duration_ms",
            {"quantile": "1.0"},
            agg["latency"]["max_ms"],
        )
    )

    # attempts / 熔断 / 提交
    add_header(
        f"{prefix}_task_attempts",
        "summary",
        "Agent task attempt count.",
    )
    lines.append(
        f"{prefix}_task_attempts_sum "
        f"{agg['attempts']['avg'] * agg['total_tasks']:.0f}"
    )
    lines.append(f"{prefix}_task_attempts_count {agg['total_tasks']}")

    add_header(
        f"{prefix}_hallucination_tasks_total",
        "counter",
        "Tasks that hit Fixer hallucination detector.",
    )
    lines.append(
        f"{prefix}_hallucination_tasks_total {agg['hallucination_tasks']}"
    )

    add_header(
        f"{prefix}_committed_tasks_total",
        "counter",
        "Tasks that successfully persisted to base.",
    )

    sub = agg.get("subtask") or {}
    if sub:
        add_header(
            f"{prefix}_subtask_mode_tasks_total",
            "counter",
            "Tasks that ran in subtask DAG mode.",
        )
        lines.append(f"{prefix}_subtask_mode_tasks_total {sub.get('mode_tasks', 0)}")
        add_header(
            f"{prefix}_subtask_fallback_tasks_total",
            "counter",
            "Tasks where decomposer fell back to single pipeline.",
        )
        lines.append(f"{prefix}_subtask_fallback_tasks_total {sub.get('fallback_tasks', 0)}")
        add_header(
            f"{prefix}_subtasks_total",
            "counter",
            "Total subtasks declared by decomposer.",
        )
        lines.append(f"{prefix}_subtasks_total {sub.get('total', 0)}")
        lines.append(
            f'{prefix}_subtasks_total{{state="succeeded"}} {sub.get("succeeded", 0)}'
        )
        lines.append(
            f'{prefix}_subtasks_total{{state="failed"}} {sub.get("failed", 0)}'
        )
        lines.append(
            f'{prefix}_subtasks_total{{state="skipped"}} {sub.get("skipped", 0)}'
        )
    lines.append(f"{prefix}_committed_tasks_total {agg['committed_tasks']}")

    return "\n".join(lines) + "\n"


def export_metrics(
    traces_dir: str | None = None,
    out_prom_path: str | None = None,
    out_json_path: str | None = None,
) -> dict:
    """一站式聚合导出。返回聚合 dict。"""
    records = load_task_metrics(traces_dir)
    agg = aggregate_metrics(records)

    if out_json_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_json_path)), exist_ok=True)
        with open(out_json_path, "w", encoding="utf-8") as f:
            json.dump(agg, f, ensure_ascii=False, indent=2)

    if out_prom_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_prom_path)), exist_ok=True)
        with open(out_prom_path, "w", encoding="utf-8") as f:
            f.write(to_prometheus_text(agg))

    return agg