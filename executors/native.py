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
from budget import BudgetExceededError, BudgetTracker
from file_store import LazyFileStore
from repo_index import RepoIndex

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

from runtime.handlers import (
    handle_aggregating,
    handle_decomposing,
    handle_executing_subtasks,
)


class NativePipelineExecutor:
    name = "native_pipeline"

    def __init__(self, redis_client: redis.Redis):
        self.redis = redis_client

    # ------------------------------------------------------------------ run
    def run(self, ctx: TaskContext) -> ExecResult:
        t0 = time.time()
        trace = Trace(task_id=ctx.task_id)
        # 🌟 9c-1: 挂载预算追踪器（每次 run 用本次 ctx.budget）
        trace.budget_tracker = BudgetTracker(ctx.budget)
        redis_key = f"agent_state:{ctx.task_id}"
        cached_state = self.redis.get(redis_key)
        pipeline_error: Exception | None = None   # 🌟 9c-1-fix

        if cached_state:
            print("\n[Worker] 发现历史断点记录，正在恢复任务状态...")
            try:
                state = AgentState.from_dict(json.loads(cached_state))
            except (json.JSONDecodeError, KeyError) as e:
                print(f"⚠️ 断点数据解析失败，忽略并重新开始: {e}")
                state = None
            if (
                state is not None
                and state.mode == "existing"
                and state.repo_index is None
                and isinstance(state.files, LazyFileStore)
            ):
                state.repo_index = RepoIndex.build_from_files(state.files)
            if state is not None and state.phase in ["SUCCESS", "FAILED"]:
                return self._finalize(state, trace, t0, redis_key, pipeline_error=pipeline_error)
                        # 🌟 stage2: 恢复时若在 subtask 执行中途，v1 不支持 → 回滚 base + FAILED
            if state is not None and state.phase in ("EXECUTING_SUBTASKS", "AGGREGATING"):
                orig_phase = state.phase
                print(f"⚠️ 恢复时 phase={orig_phase}，subtask DAG 中断恢复暂不支持，回滚 base 并标记 FAILED")
                try:
                    if state.workspace_dir and "/" in state.workspace_dir:
                        project_id, parent_tid = state.workspace_dir.split("/", 1)
                        from tools import repo_tools as _repo_tools
                        ok_rb, msg_rb = _repo_tools._restore_base_from_full_snapshot(
                            project_id, parent_tid, host_root=HOST_WORKSPACES_ROOT
                        )
                        print(f"↻ rollback base: ok={ok_rb}, msg={msg_rb}")
                except Exception as e:
                    print(f"⚠️ rollback base 失败: {e}")
                state.phase = "FAILED"
                state.error_log = (
                    f"subtask DAG interrupted at phase={orig_phase}; resume not supported in v1"
                )
                return self._finalize(
                    state, trace, t0, redis_key,
                    budget_exceeded=False, pipeline_error=None,
                )
            if state is None:
                cached_state = None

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
                    base_dir = os.path.join(HOST_WORKSPACES_ROOT, ctx.project_id, "base")
                    if not os.path.isdir(base_dir):
                        err = (
                            f"base 目录 {ctx.project_id}/base 不存在: {base_dir}\n"
                            f"（请先在 host 上准备 {base_dir}/）"
                        )
                        print(f"🚨 {err}")
                        _export_trace(trace, state, "FAILED", ctx.task_id,
                                      extra={"status": "FAILED", "error": err,
                                             "error_type": "ENV_ERROR"})
                        return ExecResult(status="FAILED", error=err,
                                          error_type="ENV_ERROR",
                                          duration_ms=int((time.time() - t0) * 1000))

                    # 🌟 9c-2a: 用 LazyFileStore（背靠磁盘）替代全量 dict
                    base_store = LazyFileStore(base_dir)
                    if len(base_store) == 0:
                        err = f"base 目录 {ctx.project_id}/base 为空或不存在"
                        print(f"🚨 {err}")
                        _export_trace(trace, state, "FAILED", ctx.task_id,
                                      extra={"status": "FAILED", "error": err,
                                             "error_type": "ENV_ERROR"})
                        return ExecResult(status="FAILED", error=err,
                                          error_type="ENV_ERROR",
                                          duration_ms=int((time.time() - t0) * 1000))

                    state.files = base_store
                    t_idx = time.time()
                    state.repo_index = RepoIndex.build_from_files(base_store)
                    print(
                        f"🧭 构建 RepoIndex: "
                        f"{len(state.repo_index.file_to_module)} 文件, "
                        f"{int((time.time() - t_idx) * 1000)} ms"
                    )
                    state.original_files = LazyFileStore(base_dir)  # 独立实例
                    state.base_hash = _compute_files_hash(base_store)
                    state.requirements = _detect_base_dependencies(base_store, ctx.project_id)
                    print(
                        f"📚 已从 base 加载 {len(base_store)} 个文件"
                        f"（LazyFileStore, base_dir={base_dir}, "
                        f"requirements={state.requirements}）"
                    )
                except RuntimeError as e:
                    print(f"🚨 {e}")
                    _export_trace(trace, state, "FAILED", ctx.task_id,
                                  extra={"status": "FAILED", "error": str(e),
                                         "error_type": "ENV_ERROR"})
                    return ExecResult(status="FAILED", error=str(e),
                                      error_type="ENV_ERROR",
                                      duration_ms=int((time.time() - t0) * 1000))

                if ctx.enable_decomposer and ctx.mode == "existing":
                    state.phase = "DECOMPOSING"
                    print("🧭 启用 subtask DAG 模式：初始 phase=DECOMPOSING")

        # ---------------------------------------------------- 状态机循环
        budget_exceeded = False
        while state.phase not in ["SUCCESS", "FAILED"]:
            # 🌟 9c-1: 每轮迭代前检查耗时预算
            try:
                trace.budget_tracker.check_duration()
            except BudgetExceededError as e:
                print(f"🚨 {e}")
                state.phase = "FAILED"
                state.error_log = str(e)
                budget_exceeded = True
                break

            # 🔑 Checkpoint 写入走 CAS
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
                        state = latest
                    except (json.JSONDecodeError, KeyError):
                        pass

            try:
                if state.phase == "ANALYZING":
                    handle_analyzing(state, trace)
                elif state.phase == "PLANNING":
                    handle_planning(state, trace)
                elif state.phase == "DECOMPOSING":
                    handle_decomposing(state, trace)
                elif state.phase == "EXECUTING_SUBTASKS":
                    handle_executing_subtasks(state, trace, executor=self)
                elif state.phase == "AGGREGATING":
                    handle_aggregating(state, trace)
                elif state.phase == "EVALUATING":
                    handle_evaluating(state, trace)
                elif state.phase == "REVIEWING":
                    handle_reviewing(state, trace)
                elif state.phase == "FIXING":
                    handle_fixing(state, trace)
                else:
                    print(f"未知状态: {state.phase}")
                    state.phase = "FAILED"
            except BudgetExceededError as e:
                print(f"🚨 {e}")
                state.phase = "FAILED"
                state.error_log = str(e)
                budget_exceeded = True
                break
            except Exception as e:
                # 🌟 9c-1-fix: LLM 层异常（认证/限流/网络/超时）不应让 Celery 任务崩成 FAILURE。
                # 转成结构化 ExecResult(status=FAILED, error_type=...)，供上层做策略决策。
                print(f"🚨 状态机捕获异常 ({type(e).__name__}): {e}")
                state.phase = "FAILED"
                state.error_log = f"[{type(e).__name__}] {e}"
                pipeline_error = e
                break

        return self._finalize(state, trace, t0, redis_key,
                              budget_exceeded=budget_exceeded,
                              pipeline_error=pipeline_error)

    # -------------------------------------------------------------- _finalize
    def _finalize(
        self,
        state: AgentState,
        trace: Trace,
        t0: float,
        redis_key: str,
        budget_exceeded: bool = False,
        pipeline_error: Exception | None = None,   # 🌟 9c-1-fix
    ) -> ExecResult:
        duration_ms = int((time.time() - t0) * 1000)
        tokens_in = trace.total_prompt_tokens
        tokens_out = trace.total_completion_tokens
        task_id = trace.task_id

        if state.phase == "SUCCESS":
            self.redis.delete(redis_key)
            # 🌟 stage2: DAG 模式特判（子任务已逐个 persist 到 base，父任务不再 commit）
            if state.subtask_mode:
                if state.mode == "existing" and state.workspace_dir and state.persist:
                    session_dir = os.path.join(HOST_WORKSPACES_ROOT, state.workspace_dir)
                    try:
                        shutil.rmtree(session_dir, ignore_errors=True)
                    except Exception as e:
                        print(f"⚠️ session 清理失败: {e}")
                trace.print_report()
                meta = {
                    "subtask_mode": True,
                    "subtask_results": dict(state.subtask_results),
                    "subtask_task_ids": dict(state.subtask_task_ids),
                }
                if getattr(state, "attempt_summaries", None):
                    meta["attempt_summaries_count"] = len(state.attempt_summaries)
                    meta["attempt_summaries_tail"] = state.attempt_summaries[-3:]

                _export_trace(trace, state, "SUCCESS", task_id, extra={
                    "committed": True,
                    "commit_error": "",
                    "patch_length": 0,
                    "subtask_mode": True,
                    "subtask_results": dict(state.subtask_results),
                })
                return ExecResult(
                    status="SUCCESS",
                    files={},
                    patch="",
                    committed=True,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    duration_ms=duration_ms,
                    metadata=meta,
                )
            patch_str = _build_final_patch(state)

            committed = False
            commit_error = ""
            if state.committed:
                committed = True
            elif state.mode == "existing" and state.persist:
                committed, commit_msg = _commit_state_to_base(state, task_id)
                if committed:
                    print(f"💾 已持久化到 base: {commit_msg}")
                else:
                    commit_error = commit_msg
                    print(f"⚠️ 持久化到 base 失败: {commit_msg}")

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
            # 🌟 9c-2a: 存量 LazyFileStore 只返回变更内容（overlay），
            # 避免 ExecResult.files 全量膨胀 / JSON 序列化失败
            if isinstance(state.files, LazyFileStore):
                exec_files = dict(state.files._overlay)
            else:
                exec_files = state.files
            return ExecResult(
                status="SUCCESS",
                files=exec_files,
                patch=patch_str,
                committed=committed,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                duration_ms=duration_ms,
                metadata=meta,
            )
        else:
            trace.print_report()
            # 🌟 9c-1: 错误归因分类
            error_type = (
                "BUDGET_EXCEEDED" if budget_exceeded
                else self._classify_error(state, exc=pipeline_error)
            )
            err_msg = state.error_log or f"在状态 {state.phase} 时任务失败或熔断"
            _export_trace(trace, state, "FAILED", task_id, extra={
                "status": "FAILED",
                "error": err_msg,
                "error_type": error_type,
                "subtask_mode": state.subtask_mode,
                "subtask_results": dict(state.subtask_results),
            })
            _meta = {}
            if getattr(state, "attempt_summaries", None):
                _meta["attempt_summaries_count"] = len(state.attempt_summaries)
                _meta["attempt_summaries_tail"] = state.attempt_summaries[-3:]
                
            # 🌟 9c-1: 熔断不清理 session、不提交 persist，checkpoint 保留供排查
            return ExecResult(
                status="FAILED",
                error=err_msg,
                error_type=error_type,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                duration_ms=duration_ms,
                metadata=_meta,
            )

    # ------------------------------------------------------- _classify_error
    def _classify_error(
        self,
        state: AgentState,
        exc: Exception | None = None,
    ) -> str:
        """基于异常类型 + state.error_log 做错误归因分类。

        优先级：
        1. 异常类型（LLM 层精确分类，用 MRO 遍历，不依赖具体 SDK 类层次）
        2. state 计数器（幻觉熔断）
        3. error_log 文本特征（沙箱/环境/Reviewer）
        """
        # ── 1. 异常类型分类（LLM 层）──
        if exc is not None:
            mro = {c.__name__ for c in type(exc).__mro__}
            if mro & {"AuthenticationError", "PermissionDeniedError"}:
                return "LLM_AUTH_ERROR"
            if "RateLimitError" in mro:
                return "LLM_RATE_LIMITED"
            if mro & {"APITimeoutError", "APIConnectionError"}:
                return "LLM_NETWORK"
            if "InternalServerError" in mro or "ServiceUnavailableError" in mro:
                return "LLM_SERVER_ERROR"
            if "BadRequestError" in mro:
                return "LLM_BAD_REQUEST"

        # ── 2. state 计数器 ──
        if state.same_error_count >= 2 or state.fixer_hallucination_count >= 2:
            return "LLM_HALLUCINATION"

        # ── 3. error_log 文本特征 ──
        err = (state.error_log or "").lower()
        if any(k in err for k in ("mcp", "沙箱", "sandbox", "docker")):
            return "SANDBOX_FAIL"
        if any(k in err for k in ("base 目录", "env_error", "环境")):
            return "ENV_ERROR"
        if "review" in err or "代码审查" in err:
            return "REVIEW_REJECTED"
        # 兜底：异常被包装过（如 RuntimeError("[AuthenticationError] ...")）
        if "authentication" in err or "401" in err:
            return "LLM_AUTH_ERROR"
        if "rate limit" in err or "429" in err:
            return "LLM_RATE_LIMITED"
        return "PIPELINE_FAILED"