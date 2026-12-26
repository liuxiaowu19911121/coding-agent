# tasks.py
import os
import sys
import re
import hashlib
import ast
import json
import redis
import prompts


from celery import Celery
from tracer import Trace, Span
from ast_compressor import extract_multi_file_call_chains, compress_multi_files, stitch_multi_files
from repo_mapper import RepoMapper
from file_store import LazyFileStore
from repo_index import RepoIndex
from dotenv import load_dotenv


load_dotenv()

# ---- Day 1: runtime paths / state ----
from runtime.paths import HOST_WORKSPACES_ROOT, TRACES_DIR
from runtime.state import AgentState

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


def _generate_baseline_tests(state: AgentState, trace: Trace) -> bool:
    """
    base 无测试时尝试生成基线测试。
    - 生成 → 缝合到 state.files → 沙箱验证
    - 验证通过：保留，state.baseline_tests_generated = True
    - 验证失败：回滚（state.files / changed_files 恢复原样），返回 False
    """
    print("🔧 尝试为无测试 base 生成基线测试...")

    # 1. 输入：src/ 全部源码 + 符号清单
    repo_map = RepoMapper(state.files, repo_index=state.repo_index)
    inventory_lines = []
    for mod_name, symbols in repo_map.module_symbols.items():
        if not symbols:
            continue
        file_path = mod_name.replace(".", "/") + ".py"
        inventory_lines.append(f"- {file_path}: {', '.join(symbols.keys())}")
    inventory_str = "\n".join(inventory_lines)

    src_files = {k: v for k, v in state.files.items() if k.startswith("src/")}
    src_code_str = _files_to_str(src_files)

    baseline_input = (
        f"【现有代码库（src/）】\n{src_code_str}\n\n"
        f"【符号清单】\n{inventory_str}"
    )

    # 2. LLM 生成
    baseline_out = call_llm(
        prompts.BASELINE_TESTER_PROMPT,
        baseline_input,
        trace,
        "Baseline_Tester",
        max_tokens=6144,
    )

    baseline_files = parse_multi_files(baseline_out)
    baseline_files = {
        k: v for k, v in baseline_files.items()
        if k.startswith("tests/") and k.endswith(".py") and not k.endswith("__init__.py")
    }

    if not baseline_files:
        print("⚠️ 基线测试生成失败：LLM 未输出有效 tests/ 文件")
        return False

    print(f"📝 生成 {len(baseline_files)} 个基线测试文件：{list(baseline_files.keys())}")

    # 3. 备份（用于失败回滚）
    old_files = dict(state.files)
    old_changed = set(state.changed_files)

    # 4. 暂存到 state
    _stitch_and_apply(state, baseline_files)
    state.changed_files.update(baseline_files.keys())

    # 5. 沙箱验证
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
    print("\n[Phase 0] Analyzing existing codebase...")

    repo_map = RepoMapper(state.files, repo_index=state.repo_index)

    inventory_lines = []
    for mod_name, symbols in repo_map.module_symbols.items():
        if not symbols:
            continue
        file_path = mod_name.replace(".", "/") + ".py"
        inventory_lines.append(f"- {file_path}: {', '.join(symbols.keys())}")
    inventory_str = "\n".join(inventory_lines)

    analyzer_out = call_llm(
        prompts.ANALYZER_PROMPT,
        f"【增量需求】\n{state.requirement}\n\n【现有项目符号清单】\n{inventory_str}",
        trace,
        "Analyzer",
        max_tokens=6144,
    )

    json_str = None
    m = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', analyzer_out)
    if m:
        json_str = m.group(1)
    else:
        m2 = re.search(r'\{[\s\S]*\}', analyzer_out)
        if m2:
            json_str = m2.group(0)

    analysis = {"target_files": [], "context_files": [], "reasoning": ""}
    if json_str:
        try:
            analysis = json.loads(json_str)
        except json.JSONDecodeError:
            print("Analyzer 输出 JSON 解析失败，降级为全量上下文")
            analysis = {
                "target_files": list(state.files.keys()),
                "context_files": [],
                "reasoning": "JSON 解析失败降级",
            }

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

    # 🌟 Baseline 采集：在 session 上（= base 副本）跑一次 Mypy + Pytest
    print("📊 采集 baseline（在未改动的 base 上跑 Mypy + Pytest）...")
    with Span("Baseline_Eval") as s_base:
        b_success, b_error, _ = call_mcp_sandbox(
            {},  # 空变更 → session 是 base 副本，Mypy/Pytest 结果即 base 基线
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

    state.phase = "PLANNING"


# ================= PLANNING =================
def handle_planning(state: AgentState, trace: Trace):
    print(f"\n[Phase 1 & 2] Planning & Coding ({state.mode})...")
    if state.mode == "existing":
        _handle_planning_existing(state, trace)
    else:
        _handle_planning_greenfield(state, trace)


def _diagnose_coder_output(text: str, out_tokens: int, max_tokens: int) -> tuple[str, str]:
    """返回 (kind, detail)。
    kind ∈ {"ok", "truncated", "format_broken", "tail_outside_block"}
    """
    if out_tokens >= max_tokens - 10:
        return "truncated", f"out={out_tokens}/{max_tokens} 打满上限"

    n_fences = text.count("```")
    # 🌟 新增：输出含 ### FILE: 但完全没有 ``` 围栏 → 判 format_broken
    # 目的：让 Coder_Init / Tester_Init 触发格式重试，避免污染 path
    if n_fences == 0 and "### FILE:" in text:
        return "format_broken", "输出包含 ### FILE: 但无任何 markdown ``` 围栏"

    if n_fences % 2 == 1:
        return "format_broken", f"``` 计数为奇数({n_fences})，markdown 未闭合"

    tail = (text or "").rstrip()
    if tail and not tail.endswith("```"):
        if not tail.endswith("---END_REQUIREMENTS---"):
            return "tail_outside_block", f"末尾不在代码块内: {tail[-60:]!r}"

    return "ok", ""


def _handle_planning_greenfield(state: AgentState, trace: Trace):
    state.plan = call_llm(
        prompts.PLANNER_PROMPT, state.requirement, trace, "Planner",
        max_tokens=8192,
    )

    coder_out = call_llm(
        prompts.CODER_PROMPT,
        f"规划如下：\n{state.plan}",
        trace,
        "Coder_Init",
        max_tokens=8192,
    )

    # 🌟 B-1: 严格解析 Coder_Init 输出的 REQUIREMENTS 块
    _parsed_reqs = _parse_requirements_from_output(coder_out)
    if _parsed_reqs:
        state.requirements = _parsed_reqs
        print(f"📦 Coder_Init 依赖: {state.requirements}")

    # 从 trace 读 Coder_Init 的 out_tokens
    _last_span = trace.spans[-1] if trace.spans else None
    _out_tokens = 0
    if _last_span and "tokens" in (_last_span.attributes or {}):
        try:
            _tok = _last_span.attributes["tokens"]
            _m = re.search(r'out:(\d+)', _tok)
            if _m:
                _out_tokens = int(_m.group(1))
        except Exception:
            pass

    kind, detail = _diagnose_coder_output(coder_out, _out_tokens, 8192)

    if kind == "truncated":
        print(f"⚠️ Coder_Init 真截断（{detail}），精简重试")
        retry_suffix = (
            "\n\n【紧急约束 - 精简版输出】\n"
            "1. 只输出 1 个 src/ 主文件\n"
            "2. 不输出 tests/\n"
            "3. 每个 ### FILE 块严格闭合三个反引号\n"
        )
    elif kind == "format_broken":
        print(f"⚠️ Coder_Init markdown 未闭合（{detail}），格式重试")
        retry_suffix = (
            "\n\n【格式要求】\n"
            "你的上一次输出中 markdown 代码块未闭合。请重新输出，"
            "确保每个 ### FILE: 块以三个反引号开始、以三个反引号结束。\n"
            "格式示例：\n"
            "### FILE: src/xxx.py\n"
            "```python\n"
            "...代码...\n"
            "```\n"
        )
    elif kind == "tail_outside_block":
        print(f"⚠️ Coder_Init 尾部疑似不完整（{detail}），保留当前输出继续")
        retry_suffix = None
    else:
        retry_suffix = None

    state.files = parse_multi_files(coder_out)

    # parse 为空才重试；否则保留本次输出
    if not state.files and retry_suffix:
        retry_out = call_llm(
            prompts.CODER_PROMPT,
            f"规划如下：\n{state.plan}" + retry_suffix,
            trace, "Coder_Init_Retry", max_tokens=8192,
        )
        state.files = parse_multi_files(retry_out)

        # 🌟 B-1: retry_out 也解析 REQUIREMENTS（合并去重）
        _retry_reqs = _parse_requirements_from_output(retry_out)
        if _retry_reqs:
            state.requirements = sorted(set(state.requirements) | set(_retry_reqs))
            print(f"📦 Coder_Init_Retry 依赖: {state.requirements}")

    if not state.files:
        state.error_log = (
            "Coder 未输出任何有效文件"
            "（两次尝试均失败：Coder_Init + Coder_Init_Retry）"
        )
        state.phase = "FAILED"
        return

    tester_out = call_llm(
        prompts.TESTER_PROMPT,
        f"主逻辑代码：\n{state.files}\n依赖库：{state.requirements}",
        trace,
        "Tester_Init",
        max_tokens=8192,
    )
    test_files = parse_multi_files(tester_out)

    # 🌟 同步修复: Tester 改用 _diagnose_coder_output（替代已废弃的 _looks_truncated）
    # 从 trace 读 Tester_Init 的 out_tokens
    _last_span_t = trace.spans[-1] if trace.spans else None
    _out_tokens_tester = 0
    if _last_span_t and "tokens" in (_last_span_t.attributes or {}):
        try:
            _tok_t = _last_span_t.attributes["tokens"]
            _m_t = re.search(r'out:(\d+)', _tok_t)
            if _m_t:
                _out_tokens_tester = int(_m_t.group(1))
        except Exception:
            pass

    _t_kind, _t_detail = _diagnose_coder_output(
        tester_out, _out_tokens_tester, 8192
    )

    # 只在明确需要重试的类型上重试（truncated / format_broken）
    if not test_files and _t_kind in ("truncated", "format_broken"):
        print(f"⚠️ Tester_Init 输出异常（{_t_kind}: {_t_detail}），尝试精简重试（只补关键测试）")
        retry_tester = call_llm(
            prompts.TESTER_PROMPT,
            f"主逻辑代码：\n{state.files}\n依赖库：{state.requirements}\n\n"
            f"【紧急约束 - 精简版测试】\n"
            f"1. 只输出 1 个 tests/test_core.py 文件\n"
            f"2. 测试用例总数 ≤ 6 个（覆盖核心行为即可）\n"
            f"3. 每个文件严格用 `### FILE: tests/test_core.py` 开头\n"
            f"4. 输出完整闭合的代码块",
            trace,
            "Tester_Init_Retry",
            max_tokens=8192,
        )
        test_files = parse_multi_files(retry_tester)

    state.files.update(test_files)
    state.phase = "EVALUATING"


def _handle_planning_existing(state: AgentState, trace: Trace):
    planner_input = (
        f"【增量需求】\n{state.requirement}\n\n"
        f"【目标文件清单】\n{state.target_files}\n\n"
        f"【相关上下文代码】\n{_build_planner_context(state)}"
    )
    state.plan = call_llm(
        prompts.PLANNER_PROMPT_EXISTING,
        planner_input,
        trace,
        "Planner_Existing",
    )
    print(f"规划完成（长度 {len(state.plan)} 字符）")

    coder_input = (
        f"【增量规划】\n{state.plan}\n\n"
        f"【当前 target 文件完整代码 + 上下文骨架】\n{_build_planner_context(state)}\n\n"
        f"【要求】\n"
        f"- 只输出需要修改的 target_files（完整文件内容，不要 diff）\n"
        f"- 严禁修改 contracts.py\n"
        f"- 若确实需要新增辅助文件，可以在 src/ 下自由创建（会作为新文件加入）\n"
    )

    # 🌟 修复 B: Coder_Existing max_tokens 6144 → 8192 + 截断检测重试
    coder_out = call_llm(
        prompts.CODER_PROMPT_EXISTING,
        coder_input,
        trace,
        "Coder_Existing",
        max_tokens=8192,
    )

    # 从 trace 拿 out_tokens（最近一个 Span 是 Coder_Existing）
    _last_span = trace.spans[-1] if trace.spans else None
    _out_tokens = 0
    if _last_span and "tokens" in (_last_span.attributes or {}):
        try:
            _tok = _last_span.attributes["tokens"]
            _m = re.search(r'out:(\d+)', _tok)
            if _m:
                _out_tokens = int(_m.group(1))
        except Exception:
            pass

    _kind, _detail = _diagnose_coder_output(coder_out, _out_tokens, 8192)

    # 首次解析 REQUIREMENTS（严格解析）
    _new_reqs = _parse_requirements_from_output(coder_out)
    if _new_reqs:
        state.requirements = sorted(set(state.requirements) | set(_new_reqs))
        print(f"📦 Coder_Existing 更新依赖: {state.requirements}")

    coder_files = parse_multi_files(coder_out)

    # 🌟 修复 B: parse 空 + 截断/格式错 → 精简重试（一次）
    if not coder_files and _kind in ("truncated", "format_broken"):
        print(f"⚠️ Coder_Existing 输出异常（{_kind}: {_detail}），精简重试")
        if _kind == "truncated":
            _retry_suffix = (
                "\n\n【紧急约束 - 精简版输出】\n"
                "1. 只输出【需要修改的 target 文件】，输出完整文件内容（不要 diff）\n"
                "2. 不要重复输出未修改的文件\n"
                "3. 不要写长注释/docstring，注释量 ≤ 代码量 15%\n"
                "4. 每个 ### FILE 块严格闭合三个反引号\n"
            )
        else:  # format_broken
            _retry_suffix = (
                "\n\n【格式要求】\n"
                "你的上一次输出中 markdown 代码块未闭合。请重新输出，"
                "确保每个 ### FILE: 块以三个反引号开始、以三个反引号结束。\n"
                "格式示例：\n"
                "### FILE: src/xxx.py\n"
                "```python\n"
                "...代码...\n"
                "```\n"
            )
        retry_out = call_llm(
            prompts.CODER_PROMPT_EXISTING,
            coder_input + _retry_suffix,
            trace,
            "Coder_Existing_Retry",
            max_tokens=8192,
        )
        coder_files = parse_multi_files(retry_out)

        # retry_out 也解析 REQUIREMENTS
        _retry_reqs = _parse_requirements_from_output(retry_out)
        if _retry_reqs:
            state.requirements = sorted(set(state.requirements) | set(_retry_reqs))
            print(f"📦 Coder_Existing_Retry 更新依赖: {state.requirements}")

    if not coder_files:
        print("Coder 未输出任何文件，失败")
        state.error_log = (
            "Coder 未输出任何文件（两次尝试均失败：Coder_Existing + Coder_Existing_Retry）"
            if _kind in ("truncated", "format_broken")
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

    tester_input = (
        f"【增量规划】\n{state.plan}\n\n"
        f"【已修改的主代码】\n{_files_to_str(filtered)}\n\n"
        f"【现有测试文件清单】\n{_list_test_files(state.files)}\n\n"
        f"【要求】\n"
        f"- 为新增功能补充测试，不要重复已有测试\n"
        f"- 不要改动已存在且通过的老测试（除非规划里说明了 breaking change）\n"
    )
    tester_out = call_llm(prompts.TESTER_PROMPT_EXISTING, tester_input, trace, "Tester_Existing")
    test_files = parse_multi_files(tester_out)

    if test_files:
        valid_tests = {k: v for k, v in test_files.items() if k.startswith("tests/")}
        _stitch_and_apply(state, valid_tests)
        state.changed_files.update(valid_tests.keys())
        print(f"已缝合 {len(valid_tests)} 个测试文件")

    state.phase = "EVALUATING"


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

    state.last_error_hash = current_error_hash
    state.phase = "FIXING"


# ================= REVIEWING =================
def handle_reviewing(state: AgentState, trace: Trace):
    print("✅ 测试通过！正在唤醒 Reviewer Agent 进行深度代码审查...")

    if state.mode == "existing" and state.original_files:
        # ── 存量模式 + 有 base 快照：走 diff 模式 ──────────────
        diff_str, truncated = _build_review_diff(state)
        if truncated:
            print(f"⚠️ diff 超过长度限制被截断: {truncated}")
        print(f"📏 Reviewer 输入 diff 长度: {len(diff_str)} 字符")

        # 变更文件完整代码（参考上下文）
        review_files = {
            k: state.files[k]
            for k in state.changed_files
            if k in state.files
        }
        full_code_str = _files_to_str(review_files)

        reviewer_input = (
            f"【增量需求】\n{state.requirement}\n\n"
            f"【本次变更 diff（重点审查）】\n{diff_str}\n\n"
            f"【变更文件完整代码（仅供参考上下文）】\n{full_code_str}\n\n"
            f"【审查指令】只审查 diff 中的新增(+)行；"
            f"不要对未出现在 diff 中的老代码提意见。"
        )
        reviewer_out = call_llm(
            prompts.REVIEWER_PROMPT_EXISTING,
            reviewer_input,
            trace,
            f"Reviewer_Existing_Try{state.attempt}",
            max_tokens=8192,
        )

    elif state.mode == "existing":
        # ── 存量模式但 original_files 为空（旧版本 Redis 恢复）→ 降级 ──
        print("⚠️ original_files 为空（可能是旧版本 Redis 状态），降级为完整代码审查")
        review_files = {
            k: state.files[k]
            for k in state.changed_files
            if k in state.files
        }
        full_code_str = _files_to_str(review_files)
        reviewer_out = call_llm(
            prompts.REVIEWER_PROMPT,
            f"原始需求：\n{state.requirement}\n\n当前代码：\n{full_code_str}",
            trace,
            f"Reviewer_Try{state.attempt}",
            max_tokens=6144,
        )

    else:
        # ── 绿地模式：保持原样 ─────────────────────
        full_code_str = _files_to_str(state.files)
        reviewer_out = call_llm(
            prompts.REVIEWER_PROMPT,
            f"原始需求：\n{state.requirement}\n\n当前代码：\n{full_code_str}",
            trace,
            f"Reviewer_Try{state.attempt}",
            max_tokens=6144,
        )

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
        fixed_code_out = call_llm(
            prompts.FIXER_CODER_PROMPT, fix_code_prompt, trace,
            f"Fixer_Code_Try{state.attempt}",
            max_tokens=8192,
        )

        # 🌟 Step 6b: last_fixer_output_hash 熔断（只在真正调了 Fixer_Code 时检查）
        _fixer_hash = hashlib.md5(fixed_code_out.encode('utf-8')).hexdigest()
        if _fixer_hash == state.last_fixer_output_hash:
            print("🚨 Fixer 输出与上次完全相同（零进展），熔断")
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
                print(f"已缝合 {len(coder_patch)} 个主代码修复")

    # ================= Fixer_Test（无论是否跳过 Fixer_Code 都要跑）=================
    fix_test_prompt = (
        f"报错信息：\n{compressed_error}\n\n"
        f"当前项目文件树：{file_tree_str}\n\n"
        f"当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n"
        f"【Infra 修复死命令】请仔细核对已修正的底层契约和实现，同步修改测试用例。"
    )
    fixed_test_out = call_llm(
        prompts.FIXER_TESTER_PROMPT, fix_test_prompt, trace,
        f"Fixer_Test_Try{state.attempt}",
        max_tokens=8192,
    )
    fixed_test_files = parse_multi_files(fixed_test_out)

    if fixed_test_files:
        tester_patch = {k: v for k, v in fixed_test_files.items() if k.startswith("tests/")}
        if tester_patch:
            _stitch_and_apply(state, tester_patch)
            state.changed_files.update(tester_patch.keys())
            print(f"已缝合 {len(tester_patch)} 个测试修复")

    state.attempt += 1
    if state.attempt > state.max_attempts:
        print("达到最大重试次数，任务失败。")
        state.phase = "FAILED"
    else:
        state.phase = "EVALUATING"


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