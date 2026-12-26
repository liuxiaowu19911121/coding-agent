# tasks.py
import os
import sys
import re
import hashlib
import json
import redis

from celery import Celery
from file_store import LazyFileStore
from repo_index import RepoIndex
from dotenv import load_dotenv


load_dotenv()

# ---- Day 1: runtime paths / state ----
from runtime.paths import HOST_WORKSPACES_ROOT, TRACES_DIR
from runtime.state import AgentState
from runtime.handlers import (
    _diagnose_coder_output,
    _generate_baseline_tests,
    _handle_planning_existing,
    _handle_planning_greenfield,
    handle_analyzing,
    handle_evaluating,
    handle_fixing,
    handle_planning,
    handle_reviewing,
)

# ---- Day 1: tools 模块 ----
from tools import llm as _llm_mod
from tools import sandbox as _sandbox_mod
from tools import error_signature as _error_sig_mod
from tools import patching as _patching_mod
from tools import context as _context_mod
from tools import hallucination as _hallucination_mod
from tools import repo_tools as _repo_tools_mod
from tools import stitch as _stitch_mod
from tools import trace as _trace_mod

# ---- Day 1: 兼容 re-export（tests / scripts / executors/native 仍从 tasks import）----
LIGHT_MODEL = _llm_mod.LIGHT_MODEL
HEAVY_MODEL = _llm_mod.HEAVY_MODEL
client = _llm_mod.client
_FALLBACK_ELIGIBLE_ERRORS = _llm_mod._FALLBACK_ELIGIBLE_ERRORS
_select_model = _llm_mod._select_model
_is_fallback_eligible = _llm_mod._is_fallback_eligible
_select_fallback = _llm_mod._select_fallback


def call_llm(system_prompt, user_content, trace, span_name, model=None, max_tokens=4096):
    """兼容 wrapper：把 tasks 模块全局传入 tools.llm.call_llm，
    保证 monkeypatch tasks._select_model / tasks.client 仍生效。"""
    return _llm_mod.call_llm(
        system_prompt, user_content, trace, span_name,
        model=model, max_tokens=max_tokens,
        _client=client,
        _select_model_fn=_select_model,
        _is_fallback_eligible_fn=_is_fallback_eligible,
        _select_fallback_fn=_select_fallback,
    )


MCPAsyncExecutor = _sandbox_mod.MCPAsyncExecutor
mcp_executor = _sandbox_mod.mcp_executor
call_mcp_sandbox = _sandbox_mod.call_mcp_sandbox

extract_error_trace = _error_sig_mod.extract_error_trace
_sig_to_str = _error_sig_mod._sig_to_str
_extract_error_signatures = _error_sig_mod._extract_error_signatures
_filter_error_log = _error_sig_mod._filter_error_log

parse_multi_files = _patching_mod.parse_multi_files
_parse_requirements_from_output = _patching_mod._parse_requirements_from_output
_generate_unified_diff = _patching_mod._generate_unified_diff
_build_review_diff = _patching_mod._build_review_diff

_skeletonize = _context_mod._skeletonize
_build_planner_context = _context_mod._build_planner_context
_files_to_str = _context_mod._files_to_str
_list_test_files = _context_mod._list_test_files

_detect_fixer_hallucination = _hallucination_mod._detect_fixer_hallucination

IMPORT_NAME_TO_PYPI = _repo_tools_mod.IMPORT_NAME_TO_PYPI
_extract_pkg_name_from_req = _repo_tools_mod._extract_pkg_name_from_req
_base_has_tests = _repo_tools_mod._base_has_tests
_compute_files_hash = _repo_tools_mod._compute_files_hash
_compute_affected_tests_from_index = _repo_tools_mod._compute_affected_tests_from_index
_compute_affected_tests = _repo_tools_mod._compute_affected_tests
_build_final_patch = _repo_tools_mod._build_final_patch


def load_base_files(project_id):
    return _repo_tools_mod.load_base_files(project_id, host_root=HOST_WORKSPACES_ROOT)


def _detect_base_dependencies(base_files, project_id):
    return _repo_tools_mod._detect_base_dependencies(
        base_files, project_id, host_root=HOST_WORKSPACES_ROOT
    )


def _commit_state_to_base(state, task_id):
    return _repo_tools_mod._commit_state_to_base(
        state, task_id, host_root=HOST_WORKSPACES_ROOT
    )


def _rollback_base_from_snapshot(project_id, task_id):
    return _repo_tools_mod._rollback_base_from_snapshot(
        project_id, task_id, host_root=HOST_WORKSPACES_ROOT
    )


_stitch_and_apply = _stitch_mod._stitch_and_apply

_parse_tokens_attr = _trace_mod._parse_tokens_attr
_span_role = _trace_mod._span_role
_extract_spans = _trace_mod._extract_spans
_trace_to_dict = _trace_mod._trace_to_dict


def _export_trace(trace, state, status, task_id, extra=None):
    return _trace_mod._export_trace(
        trace, state, status, task_id, extra=extra, traces_dir=TRACES_DIR
    )


# 🌟 修复：Celery Worker 延迟导入 executors 时找不到项目根目录
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
app = Celery('agent_tasks', broker='redis://localhost:6379/0', backend='redis://localhost:6379/0')
app.conf.update(
    worker_concurrency=2,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    worker_reject_on_worker_lost=True,
)
app.conf.broker_transport_options = {
    # 🌟 修复: 单任务可能跑 3~5 分钟（多次 EVALUATING/FIXING 循环 + 复杂 greenfield）
    # visibility_timeout 120s 太小，会导致 Celery 重投消息 → 双 worker 竞态
    # 建议 600s（10 分钟），配合 ack_late 保证长期运行不重投
    'visibility_timeout': 600,
    'on_message_resume': True,
}


# ================= Celery 任务入口 =================
redis_client = redis.Redis(host='localhost', port=6379, db=1, decode_responses=True)

from locks import LockTimeoutError, RedisProjectLock
from idempotency import (
    check_idempotency,
    compute_idempotency_key,
    get_task_result,
    keep_idempotency,
    register_idempotency,
    release_idempotency,
    save_task_result,
)


@app.task(bind=True, max_retries=3)
def run_agent_task(
    self,
    requirement: str,
    project_id: str | None = None,
    persist: bool = False,
    executor_name: str | None = None,   # 🌟 Step 9a
    force_rerun: bool = False,          # 🌟 Step 9a
):
    """控制面任务入口（瘦身版）：
    - 幂等检查 → 项目锁 → 路由 Executor → 执行 → 结果落盘
    - 具体执行逻辑全部在 Executor 内（NativePipelineExecutor 等）
    """
    task_id = self.request.id
    mode = "existing" if project_id else "greenfield"

    # 延迟 import：避免 tasks <-> executors 循环
    import sys, os
    _root = os.path.dirname(os.path.abspath(__file__))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from executors import select_executor
    from executors.base import Budget, TaskContext

    ctx = TaskContext(
        task_id=task_id,
        requirement=requirement,
        mode=mode,
        project_id=project_id,
        workspace_dir=f"{project_id}/{task_id}" if project_id else None,
        persist=persist,
        budget=Budget.from_env(),
    )

    idem_key = compute_idempotency_key(requirement, project_id, mode)

    # ── 幂等检查 ──
    if not force_rerun:
        existing_task_id = check_idempotency(redis_client, idem_key)
        if existing_task_id:
            # 🌟 修复: 幂等键存在即视为"有任务在执行/已完成"，
            #    不管是否同 task_id（celery visibility_timeout 重投时 task_id 相同）
            cached_result = get_task_result(redis_client, existing_task_id)
            if cached_result is not None:
                print(f"♻️ 幂等命中（已完成）：{existing_task_id}")
                return cached_result
            print(f"♻️ 幂等命中（执行中）：{existing_task_id}，返回 PENDING")
            return {"status": "PENDING", "task_id": existing_task_id}

    # ── 项目级分布式锁（仅 existing 模式）────────────────────────
    lock = RedisProjectLock(redis_client, project_id) if project_id else None
    idem_registered = False

    try:
        if lock:
            try:
                lock.acquire()
            except LockTimeoutError as e:
                print(f"🚨 获取项目锁失败: {e}")
                return {"status": "FAILED", "error": str(e)}

        if not force_rerun:
            register_idempotency(redis_client, idem_key, task_id, ttl=3600)
            idem_registered = True

        executor = select_executor(executor_name, redis_client)
        print(f"\n[Worker] 执行器: {executor.name} | task_id: {task_id}")

        result = executor.run(ctx)

        task_result = {
            "status": result.status,
            "files": result.files,
            "patch": result.patch,
            "committed": result.committed,
        }
        if result.error:
            task_result["error"] = result.error
        if result.metadata.get("commit_error"):
            task_result["commit_error"] = result.metadata["commit_error"]

        save_task_result(redis_client, task_id, task_result, ttl=3600)

        if result.status == "SUCCESS":
            keep_idempotency(redis_client, idem_key, ttl=3600)
            idem_registered = False
        else:
            release_idempotency(redis_client, idem_key)
            idem_registered = False

        return task_result

    except BaseException:
        # 捕获 KeyboardInterrupt/SystemExit/任何异常，避免 Ctrl+C 后幂等键残留锁死重试
        if idem_registered:
            try:
                release_idempotency(redis_client, idem_key)
            except Exception:
                pass
        raise
    finally:
        if lock:
            lock.release()