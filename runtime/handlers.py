# runtime/handlers.py
from __future__ import annotations

import ast
import hashlib
import json
import re
import prompts

from tracer import Span, Trace
from ast_compressor import compress_multi_files, extract_multi_file_call_chains
from repo_mapper import RepoMapper

from tools.llm import call_llm
from tools.sandbox import call_mcp_sandbox
from tools.error_signature import (
    _extract_error_signatures,
    _filter_error_log,
    _sig_to_str,
    extract_error_trace,
)
from tools.patching import (
    _build_review_diff,
    _parse_requirements_from_output,
    parse_multi_files,
)
from tools.context import _build_planner_context, _files_to_str, _list_test_files
from tools.hallucination import _detect_fixer_hallucination
from tools.repo_tools import _base_has_tests, _compute_affected_tests
from tools.stitch import _stitch_and_apply
from runtime.state import AgentState

from agents.analyzer import analyze
from agents.planner import plan_greenfield, plan_existing
from agents.coder import _diagnose_coder_output, code_greenfield, code_existing
from agents.tester import test_greenfield, test_existing
from agents.reviewer import review_greenfield, review_existing
from agents.fixer import fix_code, fix_test
from agents.baseline_tester import generate_baseline_files

from agents.decomposer import decompose
from runtime.subtask_runner import run_dag

from runtime.trajectory_compressor import (
    compress_trajectory,
    is_trajectory_compression_enabled,
    summarize_attempt,
)

from context_providers.registry import is_context_providers_enabled, get_top_k


def _generate_baseline_tests(state: AgentState, trace: Trace) -> bool:
    print("🔧 尝试为无测试 base 生成基线测试...")
    baseline_files = generate_baseline_files(state, trace)
    if not baseline_files:
        print("⚠️ 基线测试生成失败：LLM 未输出有效 tests/ 文件")
        return False
    print(f"📝 生成 {len(baseline_files)} 个基线测试文件：{list(baseline_files.keys())}")

    old_files = dict(state.files)
    old_changed = set(state.changed_files)

    _stitch_and_apply(state, baseline_files)
    state.changed_files.update(baseline_files.keys())

    with Span("Baseline_Test_Verify") as s:
        success, err, _ = call_mcp_sandbox(
            baseline_files,
            state.requirements,
            workspace_dir=state.workspace_dir,
        )
        s.set_attribute("success", success)
        s.set_attribute("num_files", len(baseline_files))
    trace.add_span(s)

    if success:
        print("✅ 基线测试验证通过（保留）")
        state.baseline_tests_generated = True
        return True
    else:
        print(f"⚠️ 基线测试验证失败，回滚。错误摘要：\n{err[:500]}")
        state.files = old_files
        state.changed_files = old_changed
        return False


# ================= ANALYZING phase =================
def handle_analyzing(state: AgentState, trace: Trace):
    analysis = analyze(state, trace)

    raw_targets = analysis.get("target_files", []) or []
    raw_contexts = analysis.get("context_files", []) or []

    targets: list[str] = []
    for f in raw_targets:
        if "contracts.py" in f:
            print(f"拦截 Planner 试图修改契约文件: {f}（已自动降级为 context_files）")
            if f not in raw_contexts:
                raw_contexts.append(f)
        else:
            targets.append(f)

    state.target_files = targets
    context_set = set(raw_contexts)

    for tf in state.target_files:
        if tf not in state.files:
            continue
        try:
            tree = ast.parse(state.files[tf])
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    mod_path = node.module.replace(".", "/") + ".py"
                    if mod_path in state.files:
                        context_set.add(mod_path)
                    for alias in node.names:
                        full_mod = f"{node.module}.{alias.name}".replace(".", "/") + ".py"
                        if full_mod in state.files:
                            context_set.add(full_mod)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        mod_path = alias.name.replace(".", "/") + ".py"
                        if mod_path in state.files:
                            context_set.add(mod_path)
        except SyntaxError:
            pass

    context_set -= set(state.target_files)
    state.context_files = sorted(context_set)

    print(f"Target files ({len(state.target_files)}): {state.target_files}")
    print(f"Context files ({len(state.context_files)}): {state.context_files}")
    print(f"Reasoning: {analysis.get('reasoning', '')[:200]}")

    if not state.target_files:
        print("🚨 Analyzer 未能识别出任何 target_file，任务中止")
        state.phase = "FAILED"
        return

    # 🌟 Step 7b: 如果 base 无有效测试，尝试生成基线测试
    if not _base_has_tests(state.files):
        print("📋 检测到 base 无有效测试，尝试自动生成基线测试")
        _generate_baseline_tests(state, trace)
    else:
        print("📋 base 已有测试，跳过基线测试生成")

    _collect_baseline(state, trace)

    state.phase = "PLANNING"


# ================= PLANNING =================
def handle_planning(state: AgentState, trace: Trace):
    print(f"\n[Phase 1 & 2] Planning & Coding ({state.mode})...")
    if state.mode == "existing":
        _handle_planning_existing(state, trace)
    else:
        _handle_planning_greenfield(state, trace)


def _handle_planning_greenfield(state: AgentState, trace: Trace):
    context_text, _ = _retrieve_context_for_llm(
        state, error_log="", phase="planning_greenfield"
    )
    state.plan = plan_greenfield(state, trace, context_text=context_text)

    coder_files, reqs, _kind = code_greenfield(state, trace)
    if reqs is not None:
        state.requirements = reqs
    state.files = coder_files

    if not state.files:
        state.error_log = (
            "Coder 未输出任何有效文件"
            "（两次尝试均失败：Coder_Init + Coder_Init_Retry）"
        )
        state.phase = "FAILED"
        return

    test_files = test_greenfield(state, trace)
    state.files.update(test_files)
    state.phase = "EVALUATING"


def _handle_planning_existing(state: AgentState, trace: Trace):
    context_text, _ = _retrieve_context_for_llm(
        state, error_log="", phase="planning_existing"
    )
    state.plan = plan_existing(state, trace, context_text=context_text)
    print(f"规划完成（长度 {len(state.plan)} 字符）")

    coder_files, reqs, kind = code_existing(state, trace)
    if reqs is not None:
        state.requirements = reqs

    if not coder_files:
        print("Coder 未输出任何文件，失败")
        state.error_log = (
            "Coder 未输出任何文件（两次尝试均失败：Coder_Existing + Coder_Existing_Retry）"
            if kind in ("truncated", "format_broken")
            else "Coder 未输出任何文件（parse_multi_files 返回空）"
        )
        state.phase = "FAILED"
        return

    allowed_existing = set(state.target_files)
    filtered: dict[str, str] = {}
    for k, v in coder_files.items():
        if "contracts.py" in k:
            print(f"拦截：Coder 试图修改契约文件 {k}")
            continue
        if k in allowed_existing or k not in state.files:
            filtered[k] = v
            if k not in state.target_files:
                state.target_files.append(k)
                print(f"新增文件纳入 target_files: {k}")
        else:
            print(f"拦截：Coder 试图修改非 target 的现有文件 {k}")

    if not filtered:
        print("Coder 输出全部被拦截，无法继续")
        state.error_log = "Coder 输出全部被拦截（contracts.py 或非 target 文件）"
        state.phase = "FAILED"
        return

    _stitch_and_apply(state, filtered)
    state.changed_files.update(filtered.keys())
    print(f"已缝合 {len(filtered)} 个主代码文件")

    test_files = test_existing(state, trace, filtered)
    if test_files:
        valid_tests = {k: v for k, v in test_files.items() if k.startswith("tests/")}
        _stitch_and_apply(state, valid_tests)
        state.changed_files.update(valid_tests.keys())
        print(f"已缝合 {len(valid_tests)} 个测试文件")

    state.phase = "EVALUATING"


# ================= SUBTASK DAG handlers（stage2） =================
def handle_decomposing(state, trace):
    print("\n[Phase 2-sub] Decomposing requirement into subtask DAG...")
    dag_dict, reason = decompose(state, trace)
    if dag_dict is None:
        print(f"ℹ️ Decomposer 未拆分（{reason}），fallback 单流程 ANALYZING")
        state.decomposition_fallback_reason = reason
        state.subtask_mode = False
        state.phase = "ANALYZING"
        return

    state.subtask_dag = dag_dict
    state.parent_acceptance = dag_dict.get("parent_acceptance", "")
    state.subtask_mode = True

    # 走 DAG 才需要父级 baseline（fallback 时 handle_analyzing 会自己采）
    _collect_baseline(state, trace)

    n = len(dag_dict.get("subtasks") or [])
    print(f"🧭 Decomposer 生成 {n} 个子任务，进入 EXECUTING_SUBTASKS")
    state.phase = "EXECUTING_SUBTASKS"


def handle_executing_subtasks(state, trace, executor):
    print("\n[Phase 4] Executing subtask DAG (serial)...")
    if not state.subtask_dag:
        state.error_log = "subtask_dag 为空"
        state.phase = "FAILED"
        return

    parent_budget = {}
    tracker = getattr(trace, "budget_tracker", None)
    if tracker and getattr(tracker, "budget", None):
        b = tracker.budget
        parent_budget = {
            "max_input_tokens": int(getattr(b, "max_input_tokens", 0) or 0),
            "max_output_tokens": int(getattr(b, "max_output_tokens", 0) or 0),
            "max_duration_ms": int(getattr(b, "max_duration_ms", 0) or 0),
            "max_sandbox_seconds": int(getattr(b, "max_sandbox_seconds", 0) or 0),
        }

    total = len(state.subtask_dag.get("subtasks") or [])
    with Span("Subtask_DAG_Execute") as s:
        ok, err = run_dag(state, state.subtask_dag, executor, trace, parent_budget)
        s.set_attribute("success", ok)
        s.set_attribute("subtasks_total", total)
        succeeded = sum(1 for v in state.subtask_results.values() if v == "SUCCESS")
        s.set_attribute("subtasks_succeeded", succeeded)
    trace.add_span(s)

    if not ok:
        state.error_log = err
        state.phase = "FAILED"
        return

    state.phase = "AGGREGATING"


def handle_aggregating(state, trace):
    print("\n[Phase 5] Aggregating subtask results & final verification...")
    _tracker = getattr(trace, "budget_tracker", None)
    _sb_timeout = (
        _tracker.budget.max_sandbox_seconds
        if _tracker and _tracker.budget.max_sandbox_seconds
        else None
    )

    with Span("Parent_Aggregate_Verify") as s:
        success, err, _ = call_mcp_sandbox(
            {},
            state.requirements,
            workspace_dir=state.workspace_dir,
            sandbox_timeout=_sb_timeout,
        )
        s.set_attribute("success", success)
    trace.add_span(s)

    if success:
        print("✅ 父任务整体验收通过")
        state.is_success = True
        state.phase = "SUCCESS"
        return

    # baseline 过滤：若失败全为 base 既有错误 → 视为通过
    if state.baseline_signatures and err:
        current_sigs = _extract_error_signatures(err)
        if current_sigs:
            new_sigs = {
                sig for sig in current_sigs
                if _sig_to_str(sig) not in state.baseline_signatures
            }
            if not new_sigs:
                print(
                    f"✅ 所有错误均为 baseline 既有（共 {len(current_sigs)} 个），"
                    f"无新增失败，视为通过"
                )
                state.is_success = True
                state.phase = "SUCCESS"
                return

    print(f"❌ 父任务整体验收失败：\n{(err or '')[:500]}")
    state.error_log = f"parent aggregation failed: {(err or '')[:2000]}"
    state.phase = "FAILED"


# ================= EVALUATING =================
def handle_evaluating(state: AgentState, trace: Trace):
    print(f"\n[Phase 3] 执行沙箱测试 (第 {state.attempt} 次)  mode={state.mode}")

    if state.mode == "existing":
        changed_only = {k: state.files[k] for k in state.changed_files if k in state.files}
        if not changed_only:
            print("🚨 存量模式但 changed_files 为空，直接失败")
            state.phase = "FAILED"
            return

        # 🌟 Step 7c: 计算受影响测试目标（None 表示全量）
        test_targets, target_reason = _compute_affected_tests(state)
        if test_targets is None:
            print(f"🧪 回退全量 pytest：{target_reason}")
        else:
            print(f"🎯 增量验证目标（{target_reason}）：{test_targets}")

        # 🌟 9c-1: 从预算取 sandbox timeout（0/None 用默认 15s）
        _tracker = getattr(trace, "budget_tracker", None)
        _sb_timeout = (
            _tracker.budget.max_sandbox_seconds
            if _tracker and _tracker.budget.max_sandbox_seconds
            else None
        )
        with Span(f"Sandbox_Eval_Try{state.attempt}") as s_eval:
            success, state.error_log, updated_files = call_mcp_sandbox(
                changed_only,
                state.requirements,
                workspace_dir=state.workspace_dir,
                test_targets=test_targets,
                sandbox_timeout=_sb_timeout,
            )
            for k, v in updated_files.items():
                state.files[k] = v
            if state.repo_index is not None:
                for k, v in updated_files.items():
                    state.repo_index.update_file(k, v)
            s_eval.set_attribute("success", success)
            if test_targets is not None:
                s_eval.set_attribute("test_targets_count", len(test_targets))
        trace.add_span(s_eval)
    else:
        _tracker = getattr(trace, "budget_tracker", None)
        _sb_timeout = (
            _tracker.budget.max_sandbox_seconds
            if _tracker and _tracker.budget.max_sandbox_seconds
            else None
        )
        with Span(f"Sandbox_Eval_Try{state.attempt}") as s_eval:
            success, state.error_log, updated_files = call_mcp_sandbox(
                state.files, state.requirements,
                sandbox_timeout=_sb_timeout,
            )
            state.files = updated_files
            s_eval.set_attribute("success", success)
        trace.add_span(s_eval)

    if success:
        if state.attempt_summaries:
            state.attempt_summaries[-1]["last_eval_success"] = True
        state.phase = "REVIEWING"
        return

    # 🌟 9b-fix2: 沙箱基础设施异常（chmod/mkdir/put_archive/容器不可用）不是代码错误，
    # 交给 LLM Fixer 只会死循环烧 token，直接 FAILED 快速暴露
    # 🌟 9c-4-fix: 扩展短路条件——沙箱基础设施类错误送 Fixer 也修不好
    _sb_short_circuit_markers = (
        "沙箱执行异常",
        "沙箱准备失败",
        "MCP Server 网络调用失败",
        "MCP Server 返回了空内容",
    )
    if state.error_log and any(m in state.error_log for m in _sb_short_circuit_markers):
        print(f"🚨 沙箱基础设施异常，跳过 Fixer 直接失败：\n{state.error_log[:300]}")
        state.phase = "FAILED"
        return

    # 🌟 Step 7b: 存量无测试 base 的 "no tests ran" 视为通过（pytest exit_code=5）
    if state.mode == "existing" and state.error_log:
        err_lower = state.error_log.lower()
        if "no tests ran" in err_lower and "collected 0 items" in err_lower:
            print("✅ 存量无测试 base：pytest collected 0 items 视为通过")
            state.phase = "REVIEWING"
            return

    # 🌟 Baseline 过滤：如果失败但错误全是 baseline 已有的 → 视为通过
    if state.mode == "existing" and state.baseline_signatures and state.error_log:
        current_sigs = _extract_error_signatures(state.error_log)
        if current_sigs:
            new_sigs = {
                sig for sig in current_sigs
                if _sig_to_str(sig) not in state.baseline_signatures
            }
            if not new_sigs:
                # 全是 baseline 既有错误，无新增失败
                print(
                    f"✅ 所有错误均为 baseline 既有（共 {len(current_sigs)} 个），"
                    f"无新增失败，视为通过"
                )
                state.error_log = ""
                state.phase = "REVIEWING"
                return
            else:
                filtered = _filter_error_log(state.error_log, state.baseline_signatures)
                print(
                    f"⚠️ 新增 {len(new_sigs)} 个错误，"
                    f"已过滤 {len(current_sigs) - len(new_sigs)} 个 baseline 既有错误"
                )
                state.error_log = filtered

    compressed_error = extract_error_trace(state.error_log)
    state.error_log = compressed_error

    normalized_error = re.sub(r'\.py:\d+', '.py', compressed_error)
    current_error_hash = hashlib.md5(normalized_error.encode('utf-8')).hexdigest()

    if current_error_hash == state.last_error_hash:
        state.same_error_count += 1
        if state.same_error_count >= 2:
            print("连续两次报错完全一致，大模型已无计可施，强制中止！")
            state.phase = "FAILED"
            return
        state.error_log = f"你上一次的修复完全无效！请彻底推翻思路。\n报错：\n{compressed_error}"
    else:
        state.same_error_count = 0

    if state.attempt_summaries:
        state.attempt_summaries[-1]["last_eval_success"] = False
    state.last_error_hash = current_error_hash
    state.phase = "FIXING"


# ================= REVIEWING =================
def handle_reviewing(state: AgentState, trace: Trace):
    print("✅ 测试通过！正在唤醒 Reviewer Agent 进行深度代码审查...")

    _traj_text = ""
    if is_trajectory_compression_enabled():
        _traj_text = compress_trajectory(
            state.requirement,
            state.attempt_summaries,
            recent_error_logs=state.recent_error_logs,
            recent_n=2,
        )

    if state.mode == "existing":
        reviewer_out = review_existing(state, trace, trajectory_text=_traj_text)
    else:
        reviewer_out = review_greenfield(state, trace, trajectory_text=_traj_text)

    # 后续 FAIL/PASS 判定逻辑保持原样
    if "---REVIEW_FAIL---" in reviewer_out:
        print("❌ Reviewer 发现了严重漏洞，打回重写！")
        review_error = (
            reviewer_out.split("---REVIEW_FAIL---")[1]
            .split("---END_REVIEW_FAIL---")[0]
            .strip()
        )
        state.error_log = f"【代码审查未通过】\n{review_error}"
        state.phase = "FIXING"
    else:
        print("🎉 Reviewer 审查通过！代码达到生产级标准。")
        state.is_success = True
        state.phase = "SUCCESS"


# ================= FIXING =================
def handle_fixing(state: AgentState, trace: Trace):
    print("正在准备修复上下文...")

    # 🌟 stage3-3c: 记录本轮触发修复的 attempt 摘要 + 最近原始错误
    _fix_start_tin = int(getattr(trace, "total_prompt_tokens", 0) or 0)
    _fix_start_tout = int(getattr(trace, "total_completion_tokens", 0) or 0)
    _cur_error_log = state.error_log or ""
    _cur_summary = summarize_attempt(
        attempt=state.attempt,
        error_log=_cur_error_log,
        changed_files=list(state.changed_files),
        result="FAILED",
        same_error=(getattr(state, "same_error_count", 0) > 0),
        tokens_in=0,
        tokens_out=0,
    )
    state.attempt_summaries.append(_cur_summary)
    state.recent_error_logs.append(_cur_error_log[:1500])
    if len(state.recent_error_logs) > 3:
        state.recent_error_logs = state.recent_error_logs[-3:]

    _traj_enabled = is_trajectory_compression_enabled()
    _traj_text = ""
    if _traj_enabled:
        _traj_text = compress_trajectory(
            state.requirement,
            state.attempt_summaries[:-1],
            recent_error_logs=state.recent_error_logs[:-1],
            recent_n=2,
        )

    _fixer_files: set[str] = set()

    def _update_summary():
        _cur_summary["fixer_files"] = sorted(_fixer_files)
        _cur_summary["tokens_in"] = int(getattr(trace, "total_prompt_tokens", 0) or 0) - _fix_start_tin
        _cur_summary["tokens_out"] = int(getattr(trace, "total_completion_tokens", 0) or 0) - _fix_start_tout

    compressed_error = state.error_log
    if "has no attribute" in compressed_error:
        missing_matches = re.findall(r'Module "([^"]+)" has no attribute "([^"]+)"', compressed_error)
        hint = "\n【系统排障提示】检测到属性缺失报错。请排查以下可能：\n"
        hint += "1. 拼写是否一致？\n2. 是否导错了模块？该属性可能定义在其他文件中。\n3. 如果确实需要新功能，请在对应的源文件中补充定义。\n"
        for mod, attr in missing_matches:
            target_file = mod.replace(".", "/") + ".py"
            if target_file in state.files:
                try:
                    tree = ast.parse(state.files[target_file])
                    existing_classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
                    if existing_classes:
                        hint += f"4. 目标文件 {target_file} 中现存的类有：{', '.join(existing_classes)}。\n"
                except SyntaxError:
                    pass
        compressed_error = hint + "\n" + compressed_error

    if "ModuleNotFoundError" in compressed_error or "No module named" in compressed_error:
        _missing_pkgs = re.findall(r"No module named '([^']+)'", compressed_error)
        if _missing_pkgs:
            compressed_error = (
                "【系统提示 - 依赖缺失】\n"
                f"以下第三方包未安装: {', '.join(_missing_pkgs)}\n"
                "正确处理方式：\n"
                "1. **在 ---REQUIREMENTS--- 和 ---END_REQUIREMENTS--- 之间声明这些包名**\n"
                "2. **保持代码里对原包的 import 不变**（如 import requests）\n"
                "3. 绝对禁止用 urllib/typing 等标准库替代第三方包（会破坏需求）\n"
                "4. 如果 import 名与 PyPI 包名不同（如 PIL → Pillow），按 PyPI 包名声明\n\n"
            ) + compressed_error

    # 🌟 修复 C: 常量 vs 类提示区分
    if (
        "Undefined name" in compressed_error
        or "is not defined" in compressed_error
        or "NameError" in compressed_error
    ):
        missing_vars = re.findall(r"name '([^']+)' is not defined", compressed_error)
        if not missing_vars:
            missing_vars = re.findall(r"Undefined name `([^`]+)`", compressed_error)
        var_hint = ""
        for v in missing_vars:
            # 全大写（忽略前导下划线和内部下划线）→ 常量；其余首字母大写/下划线开头 → 类
            _v_clean = v.lstrip("_").replace("_", "")
            if _v_clean and _v_clean.isupper():
                var_hint += (
                    f"  - 【严重提示 - 缺失常量定义】系统检测到你使用了未定义的常量 `{v}`。\n"
                    f"    必须在当前文件顶部定义它：`{v} = ...`（**不是 class**）。\n"
                    f"    如果是在 tests/ 文件里，请把该常量定义也一并输出在同一文件顶层。\n\n"
                )
            elif v[0].isupper() or v.startswith("_"):
                var_hint += (
                    f"  - 【严重警告 - 缺失类定义】系统检测到你使用了未定义的类/类型 `{v}`。\n"
                    f"    必须立即在当前修复的文件底部（或顶部）写出这个类的完整定义！\n"
                    f"    绝对禁止只写 `import {v}`。\n\n"
                )
        compressed_error = var_hint + compressed_error

    if "contracts.py" in compressed_error:
        compressed_error = (
            "【严重警告】当前报错涉及 `src/contracts.py`。\n"
            "契约文件是不可变的！请修改上游业务代码去适配它。\n\n"
        ) + compressed_error

    if "[literal-required]" in compressed_error or "TypedDict key must be a string literal" in compressed_error:
        compressed_error = (
            "【Infra修复模板 - TypedDict动态索引】\n"
            "请严格按以下代码模式重写函数：\n"
            "result_dict: dict[str, dict[str, int]] = {}\n"
            "for line in logs: ...\n"
            "return cast(AggregatedLogs, result_dict)\n\n"
        ) + compressed_error

    if "代码审查未通过" in compressed_error and any(
        kw in compressed_error for kw in ("不存在", "未实现", "缺失", "Missing", "not exist")
    ):
        compressed_error = (
            "【重要提示 - 创建缺失文件】\n"
            "Reviewer 指出部分核心文件/函数完全不存在。这不是'修复'任务，"
            "是从零创建——你需要在输出中**完整写出这些文件**（包括 ### FILE: 头和全部代码），"
            "不要假设文件已存在只写 diff。\n\n"
        ) + compressed_error

    print(f"\n提取到的报错日志如下:\n{'='*30}\n{compressed_error}\n{'='*30}")

    _context_text, _ = _retrieve_context_for_llm(
        state,
        error_log=compressed_error,
        phase=f"fixing_attempt_{state.attempt}",
    )

    call_chains = extract_multi_file_call_chains(compressed_error)
    sliced_files = compress_multi_files(
        state.files, call_chains, compressed_error,
        repo_index=state.repo_index,
    )

    original_chars = sum(len(v) for v in state.files.values())
    sliced_chars = sum(len(v) for v in sliced_files.values())
    print(f"多文件 AST 压缩生效: {original_chars} -> {sliced_chars} 字符")
    if call_chains:
        print(f"命中报错文件: {list(call_chains.keys())}")

    file_tree_str = "\n".join(f"- {k}" for k in state.files.keys())

    adj_list = {f: set() for f in sliced_files.keys()}
    in_degree = {f: 0 for f in sliced_files.keys()}
    for f, code in sliced_files.items():
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    mod_path = node.module.replace(".", "/") + ".py"
                    if mod_path in sliced_files:
                        adj_list[mod_path].add(f)
                        in_degree[f] += 1
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        mod_path = alias.name.replace(".", "/") + ".py"
                        if mod_path in sliced_files:
                            adj_list[mod_path].add(f)
                            in_degree[f] += 1
        except SyntaxError:
            pass

    queue = [f for f in sliced_files.keys() if in_degree[f] == 0]
    queue.sort()
    sorted_files = []
    while queue:
        curr = queue.pop(0)
        sorted_files.append(curr)
        newly_added = []
        for dep in adj_list[curr]:
            in_degree[dep] -= 1
            if in_degree[dep] == 0:
                newly_added.append(dep)
        newly_added.sort()
        queue.extend(newly_added)
    if len(sorted_files) < len(sliced_files):
        remaining = set(sliced_files.keys()) - set(sorted_files)
        sorted_files.extend(sorted(remaining))
    print(f"拓扑排序完成，修复顺序: {sorted_files}")

    sliced_files_str = "".join(
        f"### FILE: {k}\n```python\n{sliced_files[k]}\n```\n\n" for k in sorted_files
    )

    # 🌟 修复 B: 判断纯测试报错——若是则跳过 Fixer_Code（避免 Fixer_Code 无作为 → hash 熔断）
    # 语义：报错文件全部在 tests/ 下 → Fixer_Code（不能改测试）没有可修的东西 → 只跑 Fixer_Test
    _only_tests = False
    if call_chains:
        _error_files = set(call_chains.keys())
        if _error_files and all(f.startswith("tests/") for f in _error_files):
            _only_tests = True
            print(f"🎯 纯测试报错（{sorted(_error_files)}），跳过 Fixer_Code")

    if _only_tests:
        # 跳过 Fixer_Code：不消耗 token、不参与 hash 熔断
        fixed_code_out = ""
        fixed_files: dict[str, str] = {}
    else:
        fix_code_prompt = (
            f"报错信息：\n{compressed_error}\n\n"
            f"当前项目文件树：{file_tree_str}\n\n"
            f"当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n"
            f"【Infra 修复死命令 - 拓扑自洽】1. 自上而下修复。2. 一次性输出所有需要同步修改的调用方文件。"
            f"3. 禁止震荡。4. 【属性缺失特判】：遇到 'has no attribute' 且已提供源文件时，立即补充定义。"
            f"5. 【严禁改名】：不要给已有函数/类加前导下划线。"
            f"6. 【严禁凭空新增】：error_log 未提到的符号不能瞎加。"
        )
        fixed_code_out = fix_code(
            state, trace, compressed_error, file_tree_str, sliced_files_str,
            trajectory_text=_traj_text,
            context_text=_context_text,
        )

        # 🌟 Step 6b: last_fixer_output_hash 熔断（只在真正调了 Fixer_Code 时检查）
        _fixer_hash = hashlib.md5(fixed_code_out.encode('utf-8')).hexdigest()
        if _fixer_hash == state.last_fixer_output_hash:
            print("🚨 Fixer 输出与上次完全相同（零进展），熔断")
            _update_summary()
            state.phase = "FAILED"
            return
        state.last_fixer_output_hash = _fixer_hash

        # 🌟 解析 Fixer 的 REQUIREMENTS 块
        _new_reqs = _parse_requirements_from_output(fixed_code_out)
        if _new_reqs:
            _existing = set(state.requirements)
            _added = [r for r in _new_reqs if r not in _existing]
            if _added:
                state.requirements = sorted(_existing | set(_added))
                print(f"📦 Fixer 更新依赖: {state.requirements}")
            else:
                print(f"📦 Fixer REQUIREMENTS 无新增（已有 {state.requirements}）")

        fixed_files = parse_multi_files(fixed_code_out)

        # 🌟 Step 6b: 幻觉检测（软警告 + 计数熔断）
        if fixed_files:
            suspicious = _detect_fixer_hallucination(state.files, fixed_files, compressed_error)
            if suspicious:
                print(f"⚠️ Fixer 幻觉迹象（第 {state.fixer_hallucination_count + 1} 次）：")
                for s in suspicious:
                    print(f"    {s}")
                state.fixer_hallucination_count += 1
                if state.fixer_hallucination_count >= 2:
                    print("🚨 连续 2 次 Fixer 输出含幻觉信号，熔断")
                    _update_summary()
                    state.phase = "FAILED"
                    return
            else:
                state.fixer_hallucination_count = 0

        if fixed_files:
            # 🌟 9c-4-fix: 标准库 typing 兼容报错（NotRequired / Self / override 等）属于
            # Python 版本差异，不是业务契约破坏 → 应允许 Fixer 改 contracts.py 的 import
            _stdlib_typing_compat = re.search(
                r'Module "(typing|typing_extensions|collections\.abc)" has no attribute',
                compressed_error,
            ) is not None

            contract_self_errors = [
                "empty-body", "Missing return statement", "syntax",
                "unused-ignore", "annotation-unchecked",
            ]
            contract_violation_errors = [
                "incompatible type", "has no attribute", "argument", "no overloads",
            ]

            is_contract_self_error = any(e in compressed_error for e in contract_self_errors)
            is_contract_violation = any(e in compressed_error for e in contract_violation_errors)

            if _stdlib_typing_compat:
                print("🔓 检测到标准库 typing 兼容错误（Python 版本差异），放行修改 contracts.py")
                is_contract_violation = False

            allow_modify_contracts = (
                re.search(r'contracts\.py:\d+: error:', compressed_error) is not None
                and (
                    (is_contract_self_error and not is_contract_violation)
                    or _stdlib_typing_compat
                )
            )

            coder_patch: dict[str, str] = {}
            for k, v in fixed_files.items():
                if k.startswith("src/"):
                    if "contracts.py" in k:
                        if state.files.get(k, "").strip() == v.strip():
                            continue
                        if not allow_modify_contracts:
                            print(f"拦截违规操作：大模型试图修改契约文件 {k}")
                            continue
                    coder_patch[k] = v

            if coder_patch:
                _stitch_and_apply(state, coder_patch)
                state.changed_files.update(coder_patch.keys())
                _fixer_files.update(coder_patch.keys())
                print(f"已缝合 {len(coder_patch)} 个主代码修复")

    # ================= Fixer_Test（无论是否跳过 Fixer_Code 都要跑）=================
    fix_test_prompt = (
        f"报错信息：\n{compressed_error}\n\n"
        f"当前项目文件树：{file_tree_str}\n\n"
        f"当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n"
        f"【Infra 修复死命令】请仔细核对已修正的底层契约和实现，同步修改测试用例。"
    )
    fixed_test_out = fix_test(
        state, trace, compressed_error, file_tree_str, sliced_files_str,
        trajectory_text=_traj_text,
        context_text=_context_text,
    )
    fixed_test_files = parse_multi_files(fixed_test_out)

    if fixed_test_files:
        tester_patch = {k: v for k, v in fixed_test_files.items() if k.startswith("tests/")}
        if tester_patch:
            _stitch_and_apply(state, tester_patch)
            state.changed_files.update(tester_patch.keys())
            _fixer_files.update(tester_patch.keys())
            print(f"已缝合 {len(tester_patch)} 个测试修复")

    _update_summary()
    state.attempt += 1
    if state.attempt > state.max_attempts:
        print("达到最大重试次数，任务失败。")
        state.phase = "FAILED"
    else:
        state.phase = "EVALUATING"


def _retrieve_context_for_llm(state, error_log: str = "", phase: str = "") -> tuple[str, dict]:
    """按需检索 ContextProvider（开关关闭时返回 ("", {})）。"""
    if not is_context_providers_enabled():
        return "", {}

    try:
        from context_providers import (
            SearchQuery,
            format_context_items,
            get_registry,
        )
        from tools.error_signature import _extract_error_signatures, _sig_to_str

        sigs: list[str] = []
        if error_log:
            raw_sigs = _extract_error_signatures(error_log)
            sigs = [_sig_to_str(s) for s in raw_sigs][:8]

        project_id = None
        if state.workspace_dir and "/" in state.workspace_dir:
            project_id = state.workspace_dir.split("/", 1)[0] or None

        query = SearchQuery(
            text=state.requirement or "",
            error_signatures=sigs,
            file_paths=list(state.target_files or []) + sorted(state.changed_files or []),
            project_id=project_id,
            mode=state.mode,
            top_k=get_top_k(),
        )

        reg = get_registry()
        items, stats = reg.search_all(query)
        text = format_context_items(items, max_chars=3000)

        stats = dict(stats or {})
        stats["phase"] = phase
        stats["query_signatures_count"] = len(sigs)
        stats["items_text_chars"] = len(text)
        state.context_provider_stats.append(stats)
        return text, stats
    except Exception as e:
        print(f"⚠️ ContextProvider 检索失败（忽略，不影响主流程）: {e}")
        return "", {}


def _collect_baseline(state, trace):
    """采集 base 既有 Mypy/Pytest 错误签名（供 EVALUATING / AGGREGATING 过滤）。"""
    print("📊 采集 baseline（在未改动的 base 上跑 Mypy + Pytest）...")
    with Span("Baseline_Eval") as s_base:
        b_success, b_error, _ = call_mcp_sandbox(
            {},
            state.requirements,
            workspace_dir=state.workspace_dir,
        )
        if b_success:
            s_base.set_attribute("baseline_status", "clean")
            print("📊 baseline 干净（base 无既有 Mypy/Pytest 错误）")
        else:
            sigs = _extract_error_signatures(b_error or "")
            state.baseline_signatures = {_sig_to_str(sig) for sig in sigs}
            s_base.set_attribute("baseline_status", f"dirty:{len(sigs)}")
            print(f"📊 baseline 检测到 {len(sigs)} 个既有错误（后续 EVALUATING 会自动过滤）")
            for sig_str in list(state.baseline_signatures)[:5]:
                print(f"    - {sig_str}")
            if len(state.baseline_signatures) > 5:
                print(f"    ... 还有 {len(state.baseline_signatures) - 5} 个")
    trace.add_span(s_base)