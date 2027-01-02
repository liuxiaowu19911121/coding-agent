# tools/trace.py
from __future__ import annotations
import os
import re
import json

from runtime.paths import TRACES_DIR
from runtime.state import AgentState


# ================= 🌟 新增：可观测性导出（Step 8c） =================
def _parse_tokens_attr(val) -> tuple[int, int]:
    """解析 span 的 tokens 属性：支持 'in:470, out:88' 或 dict。"""
    if val is None:
        return 0, 0
    if isinstance(val, dict):
        return int(val.get("in", 0) or 0), int(val.get("out", 0) or 0)
    if isinstance(val, str):
        m = re.search(r"in\s*:\s*(\d+).*?out\s*:\s*(\d+)", val)
        if m:
            return int(m.group(1)), int(m.group(2))
    return 0, 0


def _span_role(span_name: str) -> str:
    """将 span 名称归一到角色桶，用于按角色统计 token。"""
    if span_name.startswith("Analyzer"):
        return "Analyzer"
    if span_name.startswith("Planner"):
        return "Planner"
    if span_name.startswith("Coder"):
        return "Coder"
    if span_name.startswith("Tester"):
        return "Tester"
    if span_name.startswith("Fixer_Code"):
        return "Fixer_Code"
    if span_name.startswith("Fixer_Test"):
        return "Fixer_Test"
    if span_name.startswith("Reviewer"):
        return "Reviewer"
    if span_name.startswith("Baseline"):
        return "Baseline"
    if span_name.startswith("Sandbox"):
        return "Sandbox"
    return span_name.split("_")[0] if span_name else "Unknown"


def _extract_spans(trace) -> list:
    for attr in ("spans", "_spans", "records"):
        v = getattr(trace, attr, None)
        if isinstance(v, list):
            return v
    return []


def _trace_to_dict(
    trace,
    state: AgentState,
    status: str,
    task_id: str,
    extra: dict | None = None,
) -> dict:
    """将 Trace + AgentState 转为结构化 JSON 字典（兼容 tracer.py 现有属性名）。"""
    spans_raw = _extract_spans(trace)
    spans_out: list[dict] = []

    per_model_tokens: dict[str, dict[str, int]] = {}
    per_role_tokens: dict[str, dict[str, int]] = {}
    summed_in = 0
    summed_out = 0
    summed_dur = 0

    for sp in spans_raw:
        name = (
            getattr(sp, "name", None)
            or getattr(sp, "span_name", None)
            or getattr(sp, "label", None)
            or "unknown"
        )
        duration_ms = (
            getattr(sp, "duration_ms", None)
            if getattr(sp, "duration_ms", None) is not None
            else getattr(sp, "elapsed_ms", None)
        )
        if duration_ms is None:
            st = getattr(sp, "start_time", None)
            en = getattr(sp, "end_time", None)
            if st is not None and en is not None:
                duration_ms = int((en - st) * 1000) if isinstance(en, float) else int(en - st)
        duration_ms = int(duration_ms or 0)
        summed_dur += duration_ms

        attrs = getattr(sp, "attributes", None)
        if attrs is None:
            attrs = getattr(sp, "attrs", None)
        attrs = dict(attrs) if isinstance(attrs, dict) else {}

        in_tok, out_tok = _parse_tokens_attr(attrs.get("tokens"))
        if in_tok == 0 and out_tok == 0:
            # 兼容 span 直接存 prompt_tokens / completion_tokens 的情况
            in_tok = int(getattr(sp, "prompt_tokens", 0) or 0)
            out_tok = int(getattr(sp, "completion_tokens", 0) or 0)

        summed_in += in_tok
        summed_out += out_tok

        model = attrs.get("model") or "unknown"
        role = _span_role(str(name))

        if in_tok or out_tok:
            pm = per_model_tokens.setdefault(model, {"in": 0, "out": 0})
            pm["in"] += in_tok
            pm["out"] += out_tok

            pr = per_role_tokens.setdefault(role, {"in": 0, "out": 0})
            pr["in"] += in_tok
            pr["out"] += out_tok

        spans_out.append({
            "name": name,
            "role": role,
            "duration_ms": duration_ms,
            "attributes": attrs,
        })

    # 总 token：优先用 trace 自带，否则用 span 汇总
    total_in = (
        getattr(trace, "total_prompt_tokens", None)
        or getattr(trace, "prompt_tokens", None)
        or getattr(trace, "input_tokens", None)
        or summed_in
    )
    total_out = (
        getattr(trace, "total_completion_tokens", None)
        or getattr(trace, "completion_tokens", None)
        or getattr(trace, "output_tokens", None)
        or summed_out
    )
    total_in = int(total_in or 0)
    total_out = int(total_out or 0)

    total_ms = (
        getattr(trace, "total_ms", None)
        or getattr(trace, "duration_ms", None)
        or getattr(trace, "elapsed_ms", None)
        or summed_dur
    )
    total_ms = int(total_ms or 0)

    project_id = None
    if state.workspace_dir:
        project_id = state.workspace_dir.split("/", 1)[0]

    payload = {
        "task_id": task_id,
        "status": status,
        "mode": state.mode,
        "project_id": project_id,
        "workspace_dir": state.workspace_dir,
        "phase": state.phase,
        "attempt": state.attempt,
        "max_attempts": state.max_attempts,
        "is_success": state.is_success,
        "committed": state.committed,
        "total_ms": total_ms,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "per_model_tokens": per_model_tokens,
        "per_role_tokens": per_role_tokens,
        "changed_files": sorted(state.changed_files),
        "target_files": state.target_files,
        "context_files": state.context_files,
        "requirements": state.requirements,
        "baseline_signatures_count": len(state.baseline_signatures),
        "baseline_tests_generated": state.baseline_tests_generated,
        "fixer_hallucination_count": state.fixer_hallucination_count,
        # 🌟 9c-4-fix: 补全可观测字段（之前 run_iterative_suite 读不到导致误报 0）
        "same_error_count": state.same_error_count,
        "plan_length": len(state.plan or ""),
        # 🌟 stage3-3c: 轨迹摘要审计
        "attempt_summaries": list(getattr(state, "attempt_summaries", []) or []),
        "attempt_summaries_count": len(getattr(state, "attempt_summaries", []) or []),
        # 🌟 stage3-3a day4: context_provider 审计
        "context_provider_stats": list(getattr(state, "context_provider_stats", []) or []),
        # 🌟 stage2: subtask 指标
        "subtask_mode": bool(getattr(state, "subtask_mode", False)),
        "subtask_dag": getattr(state, "subtask_dag", None),
        "subtask_results": dict(getattr(state, "subtask_results", {}) or {}),
        "subtask_task_ids": dict(getattr(state, "subtask_task_ids", {}) or {}),
        "parent_acceptance": getattr(state, "parent_acceptance", "") or "",
        "decomposition_fallback_reason": getattr(state, "decomposition_fallback_reason", "") or "",
        "spans": spans_out,
        "extra": extra or {},
    }
    return payload


def _export_trace(
    trace,
    state: AgentState,
    status: str,
    task_id: str,
    extra: dict | None = None,
    traces_dir: str | None = None,
) -> None:
    """
    导出结构化 trace JSON 到 ~/.coding_agent_cache/traces/<task_id>.json，
    并追加一行摘要到 _metrics.jsonl。
    导出失败不影响主流程。
    """
    try:
        from datetime import datetime, timezone

        dir_ = traces_dir if traces_dir is not None else TRACES_DIR
        os.makedirs(dir_, exist_ok=True)
        payload = _trace_to_dict(trace, state, status, task_id, extra=extra)
        payload["exported_at"] = datetime.now(timezone.utc).isoformat()

        # 1. 单任务完整 JSON（原子写）
        trace_path = os.path.join(dir_, f"{task_id}.json")
        tmp_path = trace_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, trace_path)

        # 2. 轻量指标摘要（JSONL，方便后续 Prometheus / 离线聚合）
        summary = {
            "ts": payload["exported_at"],
            "task_id": task_id,
            "status": status,
            "mode": state.mode,
            "project_id": payload.get("project_id"),
            "phase": state.phase,
            "attempt": state.attempt,
            "total_ms": payload["total_ms"],
            "total_input_tokens": payload["total_input_tokens"],
            "total_output_tokens": payload["total_output_tokens"],
            "per_model_tokens": payload["per_model_tokens"],
            "per_role_tokens": payload["per_role_tokens"],
            "spans_count": len(payload["spans"]),
            # 🌟 9c-3: 错误归因 / 评分摘要
            "error_type": (extra or {}).get("error_type"),
            "committed": state.committed,
            "patch_length": (extra or {}).get("patch_length", 0),
            "fixer_hallucination_count": state.fixer_hallucination_count,
            "same_error_count": state.same_error_count,
            "baseline_tests_generated": state.baseline_tests_generated,
            "changed_files_count": len(state.changed_files),
            # 🌟 stage3-3c
            "attempt_summaries_count": len(getattr(state, "attempt_summaries", []) or []),
            # 🌟 stage3-3a day4
            "context_provider_calls": len(getattr(state, "context_provider_stats", []) or []),
            "context_provider_hits": sum(
                sum((s.get("hits_by_provider") or {}).values())
                for s in (getattr(state, "context_provider_stats", []) or [])
            ),
            "context_provider_tokens_estimated": sum(
                int(s.get("tokens_estimated") or 0)
                for s in (getattr(state, "context_provider_stats", []) or [])
            ),
            # 🌟 stage2: subtask 摘要
            "subtask_mode": bool(getattr(state, "subtask_mode", False)),
            "subtasks_total": len((getattr(state, "subtask_dag", None) or {}).get("subtasks") or []),
            "subtasks_succeeded": sum(
                1 for v in (getattr(state, "subtask_results", {}) or {}).values()
                if v == "SUCCESS"
            ),
            "subtasks_failed": sum(
                1 for v in (getattr(state, "subtask_results", {}) or {}).values()
                if v == "FAILED"
            ),
            "subtasks_skipped": sum(
                1 for v in (getattr(state, "subtask_results", {}) or {}).values()
                if v == "SKIPPED"
            ),
            "decomposition_fallback_reason": getattr(state, "decomposition_fallback_reason", "") or "",
        }
        metrics_path = os.path.join(dir_, "_metrics.jsonl")
        with open(metrics_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, ensure_ascii=False) + "\n")

        print(f"📈 Trace 已导出: {trace_path}")
        print(f"📈 指标摘要已追加: {metrics_path}")
    except Exception as e:
        print(f"⚠️ Trace 导出失败（不影响任务结果）: {e}")