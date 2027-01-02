# runtime/subtask_runner.py
from __future__ import annotations

import os

from executors.base import Budget, ExecResult, TaskContext
from tracer import Span
from tools.dag import split_budget, topo_sort
from tools import repo_tools as _repo_tools


def _budget_from_dict(d: dict) -> Budget:
    return Budget(
        max_input_tokens=int(d.get("max_input_tokens", 0) or 0),
        max_output_tokens=int(d.get("max_output_tokens", 0) or 0),
        max_duration_ms=int(d.get("max_duration_ms", 0) or 0),
        max_sandbox_seconds=int(d.get("max_sandbox_seconds", 0) or 0),
    )


def _split_parent_workspace(state) -> tuple[str | None, str | None]:
    if not state.workspace_dir or "/" not in state.workspace_dir:
        return None, None
    project_id, parent_task_id = state.workspace_dir.split("/", 1)
    return project_id or None, parent_task_id or None


def run_dag(
    state,
    dag: dict,
    executor,
    trace,
    parent_budget: dict,
    snapshot_fn=None,
    restore_fn=None,
) -> tuple[bool, str]:
    """串行执行子任务 DAG。失败时回滚 base 到 parent snapshot。

    参数：
      - state: 父任务 AgentState（必须带 workspace_dir="project_id/parent_task_id"）
      - dag: SubtaskDAG.to_dict() 输出
      - executor: 任何有 .run(ctx: TaskContext) -> ExecResult 的 Executor
      - trace: 父 Trace（审计用）
      - parent_budget: dict，父任务 Budget 的 4 个字段
      - snapshot_fn / restore_fn: 可注入用于测试；默认用 tools.repo_tools 实现

    返回 (ok, error)：
      - (True, "")：所有子任务 SUCCESS（已 persist 到 base）
      - (False, error)：某子任务失败，已回滚 base 到 parent snapshot
    """
    snapshot_fn = snapshot_fn or _repo_tools._snapshot_base
    restore_fn = restore_fn or _repo_tools._restore_base_from_full_snapshot

    project_id, parent_task_id = _split_parent_workspace(state)
    if not project_id or not parent_task_id:
        return False, "parent state.workspace_dir 缺失或不合法"

    subtasks_raw = dag.get("subtasks") or []
    if not subtasks_raw:
        return False, "empty dag"

    subtasks_by_id = {st["id"]: st for st in subtasks_raw}

    order = topo_sort(dag)
    if order is None:
        return False, "invalid DAG: topo_sort returned None"

    budget_map = split_budget(parent_budget, order)
    if budget_map is None:
        return False, "budget split failed (per-subtask budget too small)"

    # 1. 打父级快照（仅备份 base，不改 base）
    ok_snap, msg_snap = snapshot_fn(project_id, parent_task_id)
    if not ok_snap:
        return False, f"parent snapshot failed: {msg_snap}"
    print(f"📦 父级快照: {msg_snap}")

    # 2. 串行执行
    for st_id in order:
        st = subtasks_by_id[st_id]
        deps = st.get("depends_on") or []
        if any(state.subtask_results.get(dep) != "SUCCESS" for dep in deps):
            state.subtask_results[st_id] = "SKIPPED"
            print(f"⏭️ Subtask {st_id} SKIPPED（依赖未 SUCCESS）")
            continue

        sub_task_id = f"{parent_task_id}::{st_id}"
        requirement = st["description"]
        if st.get("acceptance"):
            requirement += f"\n\n【验收标准】\n{st['acceptance']}"

        sub_ctx = TaskContext(
            task_id=sub_task_id,
            requirement=requirement,
            mode="existing",
            project_id=project_id,
            workspace_dir=f"{project_id}/{sub_task_id}",
            persist=True,
            budget=_budget_from_dict(budget_map[st_id]),
            enable_decomposer=False,
        )

        print(f"\n[Subtask {st_id}] {st['description'][:100]}")
        try:
            sub_result: ExecResult = executor.run(sub_ctx)
        except Exception as e:
            state.subtask_results[st_id] = "FAILED"
            state.subtask_summaries[st_id] = {
                "status": "FAILED",
                "attempt_summaries_count": 0,
                "attempt_summaries_tail": [],
                "error": str(e)[:200],
            }
            state.subtask_task_ids[st_id] = sub_task_id
            err = f"subtask {st_id} raised: {e}"
            print(f"❌ {err}")
            _rollback_and_report(project_id, parent_task_id, restore_fn)
            return False, err

        state.subtask_task_ids[st_id] = sub_task_id
        state.subtask_results[st_id] = sub_result.status
        _sub_meta = getattr(sub_result, "metadata", {}) or {}
        state.subtask_summaries[st_id] = {
            "status": sub_result.status,
            "attempt_summaries_count": int(_sub_meta.get("attempt_summaries_count", 0) or 0),
            "attempt_summaries_tail": list(_sub_meta.get("attempt_summaries_tail") or []),
        }

        # 🌟 汇总子任务 token 到父 trace（不设 span.duration_ms / tokens 字符串，避免 total_ms 重复与 per_model 污染）
        _tin = int(getattr(sub_result, "tokens_in", 0) or 0)
        _tout = int(getattr(sub_result, "tokens_out", 0) or 0)
        try:
            trace.record_tokens(_tin, _tout)
        except Exception:
            pass
        sp = Span(f"Subtask_{st_id}")
        sp.set_attribute("subtask_id", st_id)
        sp.set_attribute("child_task_id", sub_task_id)
        sp.set_attribute("status", sub_result.status)
        sp.set_attribute("tokens_in", _tin)
        sp.set_attribute("tokens_out", _tout)
        sp.set_attribute("duration_ms", int(getattr(sub_result, "duration_ms", 0) or 0))
        trace.add_span(sp)

        if sub_result.status != "SUCCESS":
            err_preview = (sub_result.error or "")[:500]
            err = f"subtask {st_id} FAILED (error_type={sub_result.error_type}): {err_preview}"
            print(f"❌ {err}")
            _rollback_and_report(project_id, parent_task_id, restore_fn)
            return False, err

        print(f"✅ Subtask {st_id} SUCCESS")

    return True, ""


def _rollback_and_report(project_id: str, snapshot_task_id: str, restore_fn) -> None:
    ok, msg = restore_fn(project_id, snapshot_task_id)
    print(f"↻ Rollback base to parent snapshot ({snapshot_task_id}): ok={ok}, msg={msg}")