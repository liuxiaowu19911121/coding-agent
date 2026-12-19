# executors/native.py
"""NativePipelineExecutor：把现有 Planner/Coder/Tester/Fixer/Reviewer 状态机
包装成 Executor 实现，行为与旧版 run_agent_task 逐行等价。
"""
import json
import os
import shutil
import time

import redis

from executors.base import ExecResult, TaskContext
from state_store import cas_set_state
from tracer import Trace

# 延迟导入：避免与 tasks.py 形成顶层循环（tasks 会延迟 import 本模块）
from tasks import (
    AgentState,
    HOST_WORKSPACES_ROOT,
    _build_final_patch,
    _commit_state_to_base,
    _compute_files_hash,
    _detect_base_dependencies,
    _export_trace,
    handle_analyzing,
    handle_evaluating,
    handle_fixing,
    handle_planning,
    handle_reviewing,
    load_base_files,
)


class NativePipelineExecutor:
    name = "native_pipeline"

    def __init__(self, redis_client: redis.Redis):
        self.redis = redis_client

    # ------------------------------------------------------------------ run
    def run(self, ctx: TaskContext) -> ExecResult:
        t0 = time.time()
        trace = Trace(task_id=ctx.task_id)
        redis_key = f"agent_state:{ctx.task_id}"
        cached_state = self.redis.get(redis_key)

        if cached_state:
            print("\n[Worker] 发现历史断点记录，正在恢复任务状态...")
            try:
                state = AgentState.from_dict(json.loads(cached_state))
            except (json.JSONDecodeError, KeyError) as e:
                print(f"⚠️ 断点数据解析失败，忽略并重新开始: {e}")
                state = None
            if state is not None and state.phase in ["SUCCESS", "FAILED"]:
                return self._finalize(state, trace, t0, redis_key)
            if state is None:
                cached_state = None  # 强制走初始化

        if not cached_state:
            print(f"\n[Worker] 开始处理任务: {ctx.task_id}")
            state = AgentState(
                ctx.requirement,
                mode=ctx.mode,
                workspace_dir=ctx.workspace_dir,
                persist=ctx.persist,
            )
            if ctx.mode == "existing":
                try:
                    base_files = load_base_files(ctx.project_id)
                    if not base_files:
                        err = f"base 目录 {ctx.project_id}/base 为空或不存在"
                        print(f"🚨 {err}")
                        _export_trace(trace, state, "FAILED", ctx.task_id, extra={"error": err})
                        return ExecResult(
                            status="FAILED",
                            error=err,
                            error_type="ENV_ERROR",
                            duration_ms=int((time.time() - t0) * 1000),
                        )
                    state.files = base_files
                    state.original_files = dict(base_files)
                    state.base_hash = _compute_files_hash(base_files)
                    state.requirements = _detect_base_dependencies(base_files, ctx.project_id)
                    print(
                        f"📚 已从 base 加载 {len(base_files)} 个文件"
                        f"（已保存 base 快照，requirements={state.requirements}）"
                    )
                except RuntimeError as e:
                    print(f"🚨 {e}")
                    _export_trace(trace, state, "FAILED", ctx.task_id, extra={"error": str(e)})
                    return ExecResult(
                        status="FAILED",
                        error=str(e),
                        error_type="ENV_ERROR",
                        duration_ms=int((time.time() - t0) * 1000),
                    )

        # ---------------------------------------------------- 状态机循环
        while state.phase not in ["SUCCESS", "FAILED"]:
            # 🔑 唯一改动：Checkpoint 写入走 CAS（防 Celery 重试 / worker 异常恢复下脑裂）
            ok, new_version = cas_set_state(self.redis, redis_key, state.to_dict())
            if ok:
                state.version = new_version
            else:
                print("⚠️ Checkpoint CAS 冲突，重新读取最新状态继续")
                latest_raw = self.redis.get(redis_key)
                if latest_raw:
                    try:
                        latest = AgentState.from_dict(json.loads(latest_raw))
                        if latest.phase in ["SUCCESS", "FAILED"]:
                            state = latest
                            break
                        # 采用最新状态（另一个 worker 可能已推进）
                        state = latest
                    except (json.JSONDecodeError, KeyError):
                        pass

            if state.phase == "ANALYZING":
                handle_analyzing(state, trace)
            elif state.phase == "PLANNING":
                handle_planning(state, trace)
            elif state.phase == "EVALUATING":
                handle_evaluating(state, trace)
            elif state.phase == "REVIEWING":
                handle_reviewing(state, trace)
            elif state.phase == "FIXING":
                handle_fixing(state, trace)
            else:
                print(f"未知状态: {state.phase}")
                state.phase = "FAILED"

        return self._finalize(state, trace, t0, redis_key)

    # -------------------------------------------------------------- _finalize
    def _finalize(
        self,
        state: AgentState,
        trace: Trace,
        t0: float,
        redis_key: str,
    ) -> ExecResult:
        duration_ms = int((time.time() - t0) * 1000)
        tokens_in = trace.total_prompt_tokens
        tokens_out = trace.total_completion_tokens
        task_id = trace.task_id

        if state.phase == "SUCCESS":
            self.redis.delete(redis_key)
            patch_str = _build_final_patch(state)

            # 🌟 persist=True 时把结果写回 base
            committed = False
            commit_error = ""
            if state.committed:
                # 从 checkpoint 恢复且已提交过：跳过重复提交（避免乐观锁自冲突）
                committed = True
            elif state.mode == "existing" and state.persist:
                committed, commit_msg = _commit_state_to_base(state, task_id)
                if committed:
                    print(f"💾 已持久化到 base: {commit_msg}")
                else:
                    commit_error = commit_msg
                    print(f"⚠️ 持久化到 base 失败: {commit_msg}")

            # Session 清理策略：非持久化 SUCCESS 即清理；持久化需提交成功才清理
            should_clean_session = (
                state.mode == "existing"
                and state.workspace_dir
                and (not state.persist or committed)
            )
            if should_clean_session:
                session_dir = os.path.join(HOST_WORKSPACES_ROOT, state.workspace_dir)
                try:
                    shutil.rmtree(session_dir, ignore_errors=True)
                    print(f"🧹 已清理 session: {session_dir}")
                except Exception as e:
                    print(f"⚠️ session 清理失败: {e}")

            trace.print_report()
            meta = {"patch_length": len(patch_str or "")}
            if commit_error:
                meta["commit_error"] = commit_error
            _export_trace(trace, state, "SUCCESS", task_id, extra={
                "committed": committed,
                "commit_error": commit_error,
                "patch_length": len(patch_str or ""),
            })
            return ExecResult(
                status="SUCCESS",
                files=state.files,
                patch=patch_str,
                committed=committed,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                duration_ms=duration_ms,
                metadata=meta,
            )
        else:
            trace.print_report()
            err_msg = f"在状态 {state.phase} 时任务失败或熔断"
            _export_trace(trace, state, "FAILED", task_id, extra={
                "status": "FAILED",
                "error": err_msg,
            })
            return ExecResult(
                status="FAILED",
                error=err_msg,
                error_type="PIPELINE_FAILED",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                duration_ms=duration_ms,
            )