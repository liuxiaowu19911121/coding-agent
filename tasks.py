# tasks.py
import os
import sys
import re
import hashlib
from celery import Celery
from openai import OpenAI
from dotenv import load_dotenv

import asyncio
import json
import redis
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from mcp import Client
import ast
import difflib
import prompts
from tracer import Trace, Span
from ast_compressor import extract_multi_file_call_chains, compress_multi_files, stitch_multi_files
from repo_mapper import RepoMapper
from budget import BudgetExceededError
from file_store import LazyFileStore
from repo_index import RepoIndex

load_dotenv()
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
client = OpenAI(api_key=os.getenv("DEEPSEEK_API_KEY"), base_url="https://api.deepseek.com/v1")
# 🌟 Step 8b: 多模型路由配置（DeepSeek 旧别名已收敛至 deepseek-flash / v4.1）
# 保留 LIGHT / HEAVY 抽象，未来若需切重型模型只需改环境变量 LLM_MODEL_HEAVY
LIGHT_MODEL = os.getenv("LLM_MODEL_LIGHT", "deepseek-flash")
HEAVY_MODEL = os.getenv(
    "LLM_MODEL_HEAVY",
    os.getenv("LLM_MODEL_DEFAULT", "deepseek-flash"),
)


def _select_model(span_name: str) -> str:
    """
    按调用角色选择模型：
    - 轻量分析/审查类（Analyzer / Reviewer）：LIGHT_MODEL
    - 编码/规划/修复类（Planner / Coder / Tester / Fixer / Baseline_Tester）：HEAVY_MODEL
    """
    if span_name.startswith(("Analyzer", "Reviewer")):
        return LIGHT_MODEL
    return HEAVY_MODEL

HOST_WORKSPACES_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")


_FALLBACK_ELIGIBLE_ERRORS = (
    "RateLimitError",
    "APITimeoutError",
    "APIConnectionError",
    "InternalServerError",
    "ServiceUnavailableError",
)


def _is_fallback_eligible(e: Exception) -> bool:
    """仅对服务端/网络类错误 fallback；认证/参数错误不 fallback。"""
    name = type(e).__name__
    if name in _FALLBACK_ELIGIBLE_ERRORS:
        return True
    mro_names = {c.__name__ for c in type(e).__mro__}
    return bool(mro_names & set(_FALLBACK_ELIGIBLE_ERRORS))


def _select_fallback(primary: str) -> str | None:
    fb = os.getenv("LLM_MODEL_FALLBACK", "").strip()
    if fb and fb != primary:
        return fb
    return None


# ================= 存量 base 加载 =================
def load_base_files(project_id: str) -> dict[str, str]:
    base_dir = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")
    if not os.path.isdir(base_dir):
        raise RuntimeError(f"base 目录不存在: {base_dir}")

    files: dict[str, str] = {}
    skip_dirs = {'.pytest_cache', '.mypy_cache', '__pycache__', '.ruff_cache', '.git'}
    for root, dirs, filenames in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in filenames:
            if not fname.endswith('.py'):
                continue
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, base_dir)
            try:
                with open(full, 'r', encoding='utf-8') as f:
                    files[rel] = f.read()
            except OSError as e:
                print(f"读取 {rel} 失败: {e}")
    return files


# ================= AgentState（扩展） =================
class AgentState:
    def __init__(
        self,
        requirement: str,
        mode: str = "greenfield",
        workspace_dir: str | None = None,
        persist: bool = False,              # 🌟 Step 8a
    ):
        self.requirement = requirement
        self.mode = mode
        self.workspace_dir = workspace_dir
        self.persist = persist              # 🌟 Step 8a
        self.base_hash: str | None = None   # 🌟 Step 8a
        self.committed: bool = False        # 🌟 Step 8a
        self.plan = ""
        self.files: dict[str, str] = {}
        self.original_files: dict[str, str] = {}   # 🌟 新增：base 快照（diff 基准）
        self.context_files: list[str] = []
        self.target_files: list[str] = []
        self.changed_files: set[str] = set()
        self.requirements: list[str] = []
        self.phase = "ANALYZING" if mode == "existing" else "PLANNING"
        self.attempt = 1
        self.max_attempts = 5
        self.error_log = ""
        self.last_error_hash = None
        self.same_error_count = 0
        self.is_success = False
        self.baseline_signatures: set[str] = set()   # 🌟 新增
        # 🌟 Step 6b: Fixer 幻觉防御
        self.last_fixer_output_hash: str | None = None
        self.fixer_hallucination_count: int = 0
        # 🌟 Step 7b
        self.baseline_tests_generated: bool = False
        # 🌟 Step 9a: Checkpoint CAS 版本号（旧数据缺省 0）
        self.version: int = 0
        # 🌟 9c-2b: 轻量仓库索引（存量模式构建，随 checkpoint 持久化）
        self.repo_index = None

    def to_dict(self):
        d = {
            "requirement": self.requirement,
            "mode": self.mode,
            "workspace_dir": self.workspace_dir,
            "plan": self.plan,
            "context_files": self.context_files,
            "target_files": self.target_files,
            "changed_files": list(self.changed_files),
            "requirements": self.requirements,
            "phase": self.phase,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "error_log": self.error_log,
            "last_error_hash": self.last_error_hash,
            "same_error_count": self.same_error_count,
            "is_success": self.is_success,
            "baseline_signatures": list(self.baseline_signatures),
            "last_fixer_output_hash": self.last_fixer_output_hash,
            "fixer_hallucination_count": self.fixer_hallucination_count,
            "baseline_tests_generated": self.baseline_tests_generated,
            "persist": self.persist,
            "base_hash": self.base_hash,
            "committed": self.committed,
            "version": self.version,
            "repo_index": (
                self.repo_index.to_dict() if self.repo_index is not None else None
            ),
        }
        # 🌟 9c-2a: files 序列化分支（LazyFileStore → persist_dict；dict → 原样）
        if isinstance(self.files, LazyFileStore):
            d["files_kind"] = "lazy"
            d["files"] = None
            d["files_persist"] = self.files.to_persist_dict()
        else:
            d["files_kind"] = "dict"
            d["files"] = self.files
            d["files_persist"] = None

        if isinstance(self.original_files, LazyFileStore):
            d["original_files_kind"] = "lazy"
            d["original_files"] = None
            d["original_files_persist"] = self.original_files.to_persist_dict()
        else:
            d["original_files_kind"] = "dict"
            d["original_files"] = self.original_files
            d["original_files_persist"] = None

        return d

    @classmethod
    def from_dict(cls, data: dict):
        state = cls(
            requirement=data["requirement"],
            mode=data.get("mode", "greenfield"),
            workspace_dir=data.get("workspace_dir"),
        )
        state.plan = data.get("plan", "")

        # 🌟 9c-2a: files 反序列化
        files_kind = data.get("files_kind", "dict")
        if files_kind == "lazy":
            persist = data.get("files_persist")
            state.files = LazyFileStore.from_persist_dict(persist) if persist else {}
        else:
            state.files = data.get("files") or {}

        of_kind = data.get("original_files_kind", "dict")
        if of_kind == "lazy":
            persist = data.get("original_files_persist")
            state.original_files = LazyFileStore.from_persist_dict(persist) if persist else {}
        else:
            state.original_files = data.get("original_files") or {}

        state.context_files = data.get("context_files", [])
        state.target_files = data.get("target_files", [])
        state.changed_files = set(data.get("changed_files", []))
        state.requirements = data.get("requirements", [])
        state.phase = data.get("phase", "PLANNING")
        state.attempt = data.get("attempt", 1)
        state.max_attempts = data.get("max_attempts", 5)
        state.error_log = data.get("error_log", "")
        state.last_error_hash = data.get("last_error_hash")
        state.same_error_count = data.get("same_error_count", 0)
        state.is_success = data.get("is_success", False)
        state.baseline_signatures = set(data.get("baseline_signatures", []))
        state.last_fixer_output_hash = data.get("last_fixer_output_hash")
        state.fixer_hallucination_count = data.get("fixer_hallucination_count", 0)
        state.baseline_tests_generated = data.get("baseline_tests_generated", False)
        state.persist = data.get("persist", False)
        state.base_hash = data.get("base_hash")
        state.committed = data.get("committed", False)
        state.version = int(data.get("version", 0))
        ri = data.get("repo_index")
        state.repo_index = RepoIndex.from_dict(ri) if ri else None
        return state


# ================= 通用工具 =================
def parse_multi_files(text: str) -> dict:
    files = {}
    # 🌟 修复: 文件名必须单行 —— 用 [^\n]+? 替代 .+?
    # DOTALL 模式下 . 会匹配换行，导致 LLM 缺 ``` 围栏时 path 跨行吞并
    pattern = r'### FILE:\s*([^\n]+?)\n```(?:python)?\n(.*?)\n```'
    matches = re.findall(pattern, text, re.DOTALL)
    for path, content in matches:
        path = path.strip()
        # 🌟 严格过滤脏路径：换行 / 反引号 / 占位符 / 空
        if not path or "\n" in path or "`" in path or "<" in path or ">" in path:
            print(f"⚠️ 忽略非法文件名: {path[:80]!r}")
            continue
        if path.endswith("__init__.py"):
            continue
        if path.startswith("./"):
            path = path[2:]
        elif path.startswith("/"):
            path = path[1:]
        # 🌟 拒绝路径穿越
        if ".." in path.split("/"):
            print(f"⚠️ 拒绝路径穿越: {path!r}")
            continue
        files[path] = content.strip()
    return files


def _parse_requirements_from_output(text: str) -> list[str]:
    """严格解析 ---REQUIREMENTS--- 块。

    规则：
    - 整行匹配 ^---REQUIREMENTS---$ 到 ^---END_REQUIREMENTS---$
      （避免正文说明里引用标记时被误匹配）
    - 块内每个非空行必须是合法 PyPI 包名（[A-Za-z0-9][A-Za-z0-9._-]*）
    - 拒绝自然语言、反引号、中文、版本约束、冒号、空格
    """
    import re as _re

    # 严格行匹配：整行是 ---REQUIREMENTS--- 才开始，整行是 ---END_REQUIREMENTS--- 才结束
    m = _re.search(
        r'^[ \t]*---REQUIREMENTS---[ \t]*\n(.*?)\n[ \t]*---END_REQUIREMENTS---[ \t]*$',
        text,
        _re.DOTALL | _re.MULTILINE,
    )
    if not m:
        return []

    pkgs: list[str] = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line:
            continue
        # 严格包名：字母数字开头，仅允许 ASCII 字母/数字/._-
        if not _re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', line):
            print(f"⚠️ 忽略非法依赖行: {line[:80]!r}")
            continue
        pkgs.append(line)
    return pkgs


def _stitch_and_apply(state: AgentState, new_files: dict[str, str]):
    """把 new_files 缝合进 state.files（兼容 dict 和 LazyFileStore），
    并同步增量更新 state.repo_index。返回 state.files 防止误用赋值为 None。"""
    if not new_files:
        return state.files
    stitched = stitch_multi_files(
        state.files, new_files, repo_index=state.repo_index
    )
    if isinstance(state.files, LazyFileStore):
        for k in new_files.keys():
            if k in stitched:
                state.files[k] = stitched[k]
    else:
        state.files = stitched
    if state.repo_index is not None:
        for k in new_files.keys():
            if k in stitched:
                state.repo_index.update_file(k, stitched[k])
    return state.files


def extract_error_trace(error_log: str, max_chars: int = 3000) -> str:
    if not error_log:
        return "未知错误"
    lines = error_log.split('\n')
    critical_lines = []
    last_extracted_idx = -1
    for i, line in enumerate(lines):
        if (
            line.strip().startswith("E ")
            or "Traceback (most recent call last)" in line
            or re.search(r'(Error|Exception|Failed):', line)
            or re.search(r'\.py:\d+', line)
            or re.search(r'^[a-zA-Z]\d{3}', line.strip())
            or re.search(r'error:', line, re.IGNORECASE)
        ):
            start_idx = max(0, i - 2)
            end_idx = min(len(lines), i + 2)
            actual_start = max(start_idx, last_extracted_idx + 1)
            if actual_start < end_idx:
                critical_lines.extend(lines[actual_start:end_idx])
                last_extracted_idx = end_idx - 1
    if not critical_lines:
        fallback_lines = [
            line for line in lines
            if re.search(r'(error|failed|exception|fatal)', line, re.IGNORECASE)
        ]
        if fallback_lines:
            critical_lines = fallback_lines[-10:]
        else:
            critical_lines = ["[未找到明确异常关键字，展示日志尾部]"] + error_log[-1000:].split('\n')
    result = '\n'.join(critical_lines)
    return result[:max_chars] if len(result) > max_chars else result

# ================= 🌟 新增：Baseline 错误签名（回归门禁） =================

def _sig_to_str(sig: tuple) -> str:
    """把签名 tuple 转成可序列化的字符串，用于 set 存储和 JSON 持久化。"""
    return "|".join(str(x) for x in sig)


def _extract_error_signatures(error_log: str) -> set[tuple]:
    """
    从 error_log 提取归一化错误签名。**忽略行号**（代码改动会挪行号）。

    支持两类格式：
    - Mypy: "file.py:LINE: error: MESSAGE [code]"  →  ("mypy", file, code, message)
    - Pytest: "FAILED tests/test_x.py::test_y - ..."  →  ("pytest", test_id)

    Ruff 不在处理范围内（baseline 采集时 Ruff 被跳过，永远不会出现在 baseline 中）。
    """
    sigs: set[tuple] = set()
    if not error_log:
        return sigs

    for line in error_log.split('\n'):
        s = line.strip()
        # Mypy
        m = re.match(r'^([^:\s]+\.py):\d+: error: (.+?)\s+\[([\w-]+)\]$', s)
        if m:
            sigs.add(('mypy', m.group(1), m.group(3), m.group(2).strip()))
            continue
        # Pytest FAILED
        m = re.match(r'^FAILED\s+(\S+)\s+-', s)
        if m:
            sigs.add(('pytest', m.group(1)))
            continue

    return sigs


def _filter_error_log(error_log: str, baseline_sig_strs: set[str]) -> str:
    """
    从 error_log 中过滤掉所有 baseline 已有的错误行，只保留新增错误。
    仅处理 Mypy 和 Pytest 的错误摘要行（其余行原样保留）。
    """
    if not error_log or not baseline_sig_strs:
        return error_log

    kept = []
    for line in error_log.split('\n'):
        s = line.strip()
        # Mypy
        m = re.match(r'^([^:\s]+\.py):\d+: error: (.+?)\s+\[([\w-]+)\]$', s)
        if m:
            sig = ('mypy', m.group(1), m.group(3), m.group(2).strip())
            if _sig_to_str(sig) in baseline_sig_strs:
                continue
        # Pytest FAILED
        m = re.match(r'^FAILED\s+(\S+)\s+-', s)
        if m:
            sig = ('pytest', m.group(1))
            if _sig_to_str(sig) in baseline_sig_strs:
                continue
        kept.append(line)

    return '\n'.join(kept)


def call_llm(
    system_prompt,
    user_content,
    trace,
    span_name,
    model: str | None = None,
    max_tokens: int = 4096,   # 🌟 9c-4-fix: 支持按角色提额
):
    if model is None:
        model = _select_model(span_name)

    # 🌟 9c-1: 预算检查（调用前，快速失败）
    tracker = getattr(trace, "budget_tracker", None)
    if tracker is not None:
        tracker.check_tokens(trace.total_prompt_tokens, trace.total_completion_tokens)
        tracker.check_duration()

    # 🌟 9c-1: 候选模型列表（主 + 可选 fallback）
    candidates = [model]
    fb = _select_fallback(model)
    if fb:
        candidates.append(fb)

    last_error: Exception | None = None
    for i, m in enumerate(candidates):
        span = Span(span_name)
        span.set_attribute("model", m)
        if i > 0:
            span.set_attribute("fallback_from", model)
        try:
            with span:
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ]
                response = client.chat.completions.create(
                    model=m,
                    messages=messages,
                    temperature=0.1,
                    max_tokens=max_tokens
                )
                trace.record_tokens(
                    response.usage.prompt_tokens,
                    response.usage.completion_tokens,
                )
                span.set_attribute(
                    "tokens",
                    f"in:{response.usage.prompt_tokens}, out:{response.usage.completion_tokens}",
                )
            trace.add_span(span)

            if tracker is not None:
                tracker.check_tokens(
                    trace.total_prompt_tokens, trace.total_completion_tokens
                )

            return response.choices[0].message.content
        except BudgetExceededError:
            span.set_attribute("error", "BudgetExceededError")
            trace.add_span(span)
            raise
        except Exception as e:
            span.set_attribute("error", type(e).__name__)
            trace.add_span(span)   # 🌟 异常也记 span
            last_error = e
            if _is_fallback_eligible(e) and i < len(candidates) - 1:
                print(f"⚠️ 模型 {m} 失败 ({type(e).__name__})，fallback 到 {candidates[i + 1]}")
                continue
            raise

    raise last_error if last_error else RuntimeError("call_llm 无候选模型成功")


# ================= AST 骨架化 + 上下文组装 =================
def _skeletonize(code: str) -> str:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    new_body = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
            new_body.append(node)
        elif isinstance(node, ast.ClassDef):
            new_methods = []
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m.body = [ast.Pass()]
                    new_methods.append(m)
                elif isinstance(m, ast.AnnAssign):
                    new_methods.append(m)
            node.body = new_methods if new_methods else [ast.Pass()]
            new_body.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body = [ast.Pass()]
            new_body.append(node)

    new_module = ast.Module(body=new_body, type_ignores=[])
    try:
        return ast.unparse(new_module)
    except Exception:
        return code


def _build_planner_context(state: AgentState) -> str:
    parts = []
    for f in state.target_files:
        if f in state.files:
            parts.append(f"### FILE: {f} [已存在，需修改]\n```python\n{state.files[f]}\n```")
        else:
            parts.append(f"### FILE: {f} [新增文件，尚不存在]")
    for f in state.context_files:
        if f in state.target_files or f not in state.files:
            continue
        parts.append(f"### FILE: {f} [仅符号骨架，不改]\n```python\n{_skeletonize(state.files[f])}\n```")
    return "\n\n".join(parts)


def _files_to_str(files: dict[str, str]) -> str:
    return "\n\n".join(f"### FILE: {k}\n```python\n{v}\n```" for k, v in files.items())


def _list_test_files(files: dict[str, str]) -> str:
    tests = [
        k for k in files.keys()
        if k.startswith("tests/") and k.endswith(".py") and not k.endswith("__init__.py")
    ]
    return "\n".join(f"- {t}" for t in tests)


# ================= 🌟 新增：Reviewer 的 diff 生成 =================

def _generate_unified_diff(
    filepath: str,
    old_content: str | None,
    new_content: str,
) -> str:
    """生成单个文件的 unified diff。old_content=None 表示新增文件。

    输出是**标准 git unified diff 格式**，可直接 git apply。
    """
    old_lines = (old_content or "").splitlines(keepends=True)
    new_lines = new_content.splitlines(keepends=True)

    if old_content is None:
        # git apply 要求 new file header 严格是 /dev/null（不能带额外注释）
        header = f"--- /dev/null\n+++ b/{filepath}\n"
    else:
        header = f"--- a/{filepath}\n+++ b/{filepath}\n"

    # 用空 fromfile/tofile，自己构造 header（才能正确处理新文件的 /dev/null）
    diff_lines = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile="", tofile="",
        n=3,
    ))
    body = "".join(diff_lines[2:]) if len(diff_lines) >= 2 else ""
    if not body:
        return ""  # 内容无变化（不会发生，但兜底）
    return header + body


def _build_review_diff(state: AgentState, max_per_file: int = 5000) -> tuple[str, list[str]]:
    """
    构造所有 changed_files 的 unified diff。
    返回 (diff_str, truncated_files_list)。
    """
    diff_parts: list[str] = []
    truncated: list[str] = []

    for f in sorted(state.changed_files):
        if f not in state.files:
            continue
        old = state.original_files.get(f)   # None 表示新文件
        new = state.files[f]
        d = _generate_unified_diff(f, old, new)
        if not d:
            continue
        if len(d) > max_per_file:
            orig_len = len(d)
            d = d[:max_per_file] + f"\n... (diff 截断，原长 {orig_len} 字符)\n"
            truncated.append(f)
        diff_parts.append(d)

    return "\n".join(diff_parts), truncated

# ================= 🌟 新增：最终 patch 生成（Step 7a） =================

def _build_final_patch(state: AgentState) -> str:
    if state.mode == "existing":
        base_for_diff = state.original_files
    else:
        base_for_diff = {}

    diff_parts: list[str] = []

    if isinstance(state.files, LazyFileStore):
        # 存量 LazyFileStore：只对 overlay + deleted 做 diff（不做全量遍历）
        touched = set(state.files._overlay) | state.files._deleted
        for f in sorted(touched):
            old = base_for_diff.get(f) if hasattr(base_for_diff, "get") else None
            new = state.files.get(f) if f not in state.files._deleted else None
            if old == new:
                continue
            if new is None:
                # 删除文件的 diff（当前项目主要走新增/修改路径，删除暂跳过）
                continue
            if old is None:
                d = _generate_unified_diff(f, None, new)
            else:
                d = _generate_unified_diff(f, old, new)
            if d:
                if not d.endswith("\n"):
                    d += "\n"
                diff_parts.append(d)
    else:
        for f in sorted(state.files):
            old = base_for_diff.get(f)
            new = state.files[f]
            if old is None:
                d = _generate_unified_diff(f, None, new)
            elif old != new:
                d = _generate_unified_diff(f, old, new)
            else:
                continue
            if d:
                if not d.endswith("\n"):
                    d += "\n"
                diff_parts.append(d)

    patch = "".join(diff_parts)
    print(f"📦 最终 patch 长度: {len(patch)} 字符，涵盖 {len(diff_parts)} 个文件")
    return patch

# ================= 🌟 新增：Fixer 幻觉检测（Step 6b） =================

def _detect_fixer_hallucination(
    original_files: dict[str, str],
    fixed_files: dict[str, str],
    error_log: str,
) -> list[str]:
    """
    检测 Fixer 输出中可疑的顶层符号变更，返回可疑项描述列表。
    不物理拦截，只供上层做"警告 + 计数熔断"。

    检测两类幻觉：
    1. 改名：原有顶层 X 消失，出现 _X（前导下划线版本）
    2. 凭空新增：出现 error_log 未提到的顶层符号

    exempt（豁免白名单）：
    - error_log 中明确提到"缺失"的符号（has no attribute / Undefined name / is not defined）
    - error_log 是 REVIEW_FAIL 时，审查意见里提到的所有标识符
    """
    import ast as _ast

    # ===== 白名单：从 error_log 提取"明确需要处理的符号" =====
    exempt: set[str] = set()
    for pattern in (
        r'has no attribute "([^"]+)"',
        r"Undefined name `([^`]+)`",
        r"name '([^']+)' is not defined",
    ):
        for m in re.finditer(pattern, error_log or ""):
            exempt.add(m.group(1))

    # REVIEW_FAIL 场景：审查意见里的标识符（反引号 / 引号包裹的都算）
    if "代码审查未通过" in (error_log or ""):
        for m in re.finditer(r'[`"\']([A-Za-z_][A-Za-z0-9_.]*)[`"\']', error_log):
            exempt.add(m.group(1).split('.')[-1])

    suspicious: list[str] = []

    for filepath, fixed_code in fixed_files.items():
        orig = original_files.get(filepath)
        if orig is None:
            continue  # 新增文件（原本不存在），无基准可对比，跳过

        try:
            orig_tree = _ast.parse(orig)
            fix_tree = _ast.parse(fixed_code)
        except SyntaxError:
            continue

        orig_names = {n.name for n in orig_tree.body if hasattr(n, 'name')}
        fix_names = {n.name for n in fix_tree.body if hasattr(n, 'name')}

        # ===== 检测 1：改名信号（X 消失 + _X 出现） =====
        for orig_name in orig_names:
            if orig_name.startswith("_"):
                continue  # 已是下划线开头，不参与改名检测（避免 _x → __x 误报）
            if orig_name in fix_names:
                continue  # 原符号还在，不算改名
            underscored = f"_{orig_name}"
            if underscored in fix_names:
                suspicious.append(
                    f"@{filepath}: 疑似改名 {orig_name} → {underscored}"
                )

        # ===== 检测 2：凭空新增顶层符号（不在白名单） =====
        added = fix_names - orig_names
        for name in added:
            # 改名信号的另一面，已经在检测 1 报过，跳过
            if name.startswith("_") and name[1:] in orig_names:
                continue
            if name in exempt:
                continue
            suspicious.append(
                f"@{filepath}: 可疑新增顶层符号 {name}（error_log 未提及）"
            )

    return suspicious

# ================= 🌟 新增：存量项目依赖识别（Step 6c） =================

IMPORT_NAME_TO_PYPI = {
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "yaml": "PyYAML",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "jwt": "PyJWT",
    "Crypto": "pycryptodome",
    "dotenv": "python-dotenv",
    "OpenSSL": "pyOpenSSL",
    "attr": "attrs",
    "pkg_resources": "setuptools",
}


def _extract_pkg_name_from_req(req_line: str) -> str | None:
    """
    从 requirements.txt / pyproject 的依赖项提取纯包名。
    处理：注释、pip 选项、环境标记(;)、extras([])、版本约束(<>=!~)。
    """
    line = req_line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("-"):
        return None  # -r, -e, --index-url 等 pip 选项
    line = line.split(";")[0].strip()          # 去掉 ; python_version >= ...
    line = re.split(r'\[', line)[0].strip()    # 去掉 [extra]（如 requests[security]）
    name = re.split(r'[<>=!~]', line)[0].strip()
    return name or None


def _detect_base_dependencies(base_files: dict[str, str], project_id: str) -> list[str]:
    """
    识别存量项目的第三方依赖。
    优先级：requirements.txt → pyproject.toml → AST 扫描。
    返回包名列表（已去版本约束）。
    """
    import sys

    base_dir = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")

    def _finalize(reqs: list[str]) -> list[str]:
        """兜底：确保 pytest 在依赖里（绿地/存量都需要跑 pytest）。"""
        result = [r for r in reqs if r]
        if not any(r.lower().startswith("pytest") for r in result):
            result.append("pytest")
        return result

    # ===== 层 1: requirements.txt =====
    req_file = os.path.join(base_dir, "requirements.txt")
    if os.path.isfile(req_file):
        try:
            with open(req_file, 'r', encoding='utf-8') as f:
                pkgs = []
                for line in f:
                    pkg = _extract_pkg_name_from_req(line)
                    if pkg:
                        pkgs.append(pkg)
            if pkgs:
                final = _finalize(pkgs)
                print(f"📦 从 requirements.txt 加载 {len(pkgs)} 个依赖: {final}")
                return final
        except OSError as e:
            print(f"⚠️ requirements.txt 读取失败: {e}")

    # ===== 层 2: pyproject.toml =====
    pyproject = os.path.join(base_dir, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            try:
                import tomllib  # type: ignore  # Python 3.11+
            except ImportError:
                import tomli as tomllib  # type: ignore  # Python 3.10 + tomli
            with open(pyproject, 'rb') as f:
                data = tomllib.load(f)
            deps = data.get("project", {}).get("dependencies", []) or []
            pkgs = []
            for d in deps:
                pkg = _extract_pkg_name_from_req(str(d))
                if pkg:
                    pkgs.append(pkg)
            if pkgs:
                final = _finalize(pkgs)
                print(f"📦 从 pyproject.toml 加载 {len(pkgs)} 个依赖: {final}")
                return final
        except ImportError:
            print("⚠️ 无 toml 解析器（Python 3.10 无 tomllib 且未装 tomli），降级 AST 扫描")
        except Exception as e:
            print(f"⚠️ pyproject.toml 解析失败: {e}，降级 AST 扫描")

    # ===== 层 3: AST 扫描（兜底） =====
    print("📦 启动 AST 依赖扫描（兜底）")
    all_imports: set[str] = set()
    for code in base_files.values():
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        all_imports.add(alias.name.split('.')[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        continue  # 相对导入忽略
                    if node.module:
                        all_imports.add(node.module.split('.')[0])
        except SyntaxError:
            pass

    stdlib = sys.stdlib_module_names
    project_top_dirs = {k.split("/")[0] for k in base_files if "/" in k}
    project_top_dirs.update({"src", "tests"})   # 硬豁免

    third_party = all_imports - stdlib - project_top_dirs
    result = [IMPORT_NAME_TO_PYPI.get(m, m) for m in sorted(third_party)]
    final = _finalize(result)
    print(f"📦 AST 扫描识别到 {len(result)} 个第三方依赖: {final}")
    return final


# ================= 🌟 新增：无测试 base 检测与基线测试生成（Step 7b） =================

def _base_has_tests(files: dict[str, str]) -> bool:
    """检测 state.files 里是否有有效测试（tests/ 下 test_*.py 或 *_test.py）。"""
    for k in files:
        if not k.startswith("tests/") or not k.endswith(".py"):
            continue
        basename = k.rsplit("/", 1)[-1]
        if basename == "__init__.py":
            continue
        if basename.startswith("test_") or basename.endswith("_test.py"):
            return True
    return False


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


def _compute_affected_tests_from_index(
    state: AgentState, idx: RepoIndex
) -> tuple[list[str] | None, str]:
    if state.mode != "existing":
        return None, "greenfield mode"
    if not state.changed_files:
        return None, "no changed_files"

    for cf in state.changed_files:
        if (
            cf.endswith("contracts.py")
            or cf.endswith("conftest.py")
            or cf.endswith("__init__.py")
            or cf in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
        ):
            return None, f"global/config file changed: {cf}"

    all_test_files: list[str] = []
    for k in idx.file_to_module:
        if not k.startswith("tests/") or not k.endswith(".py"):
            continue
        base = k.rsplit("/", 1)[-1]
        if base == "__init__.py":
            continue
        if base.startswith("test_") or base.endswith("_test.py"):
            all_test_files.append(k)

    if not all_test_files:
        return None, "no test files in project"

    changed_src = {
        f for f in state.changed_files
        if f.startswith("src/") and f.endswith(".py")
    }
    changed_tests = {f for f in state.changed_files if f in all_test_files}

    if not changed_src:
        if changed_tests:
            return sorted(changed_tests), f"only test changes ({len(changed_tests)})"
        return None, "no src changes and no test changes"

    file_deps = idx.file_deps

    def get_trans_deps(start_file: str) -> set[str]:
        seen: set[str] = set()
        queue = list(file_deps.get(start_file, set()))
        while queue:
            cur = queue.pop()
            if cur in seen:
                continue
            seen.add(cur)
            queue.extend(file_deps.get(cur, set()))
        return seen

    for k in idx.file_to_module:
        if k.endswith("conftest.py"):
            if get_trans_deps(k) & changed_src:
                return None, f"conftest {k} depends on changed src"

    affected: set[str] = set(changed_tests)
    for tf in all_test_files:
        if tf in affected:
            continue
        if get_trans_deps(tf) & changed_src:
            affected.add(tf)

    if not affected:
        return None, "no affected test identified (fallback to full)"
    if len(affected) >= len(all_test_files):
        return None, "all tests affected"
    if len(all_test_files) >= 8 and len(affected) * 2 >= len(all_test_files):
        return None, f"affected ratio too high ({len(affected)}/{len(all_test_files)})"
    return sorted(affected), f"affected {len(affected)}/{len(all_test_files)}"
    
# ================= 🌟 新增：增量验证影响面分析（Step 7c） =================

def _compute_affected_tests(state: AgentState) -> tuple[list[str] | None, str]:
    """
    根据 changed_files 计算受影响的测试文件列表。
    返回 (test_targets, reason)：
      - test_targets 为 None → 回退全量 pytest
      - test_targets 为 list[str] → 只跑这些测试文件
    """
    if getattr(state, "repo_index", None) is not None:
        return _compute_affected_tests_from_index(state, state.repo_index)
    if state.mode != "existing":
        return None, "greenfield mode"

    if not state.changed_files:
        return None, "no changed_files"

    # 1. 全局文件/契约/配置变更 → 直接全量（避免漏测）
    for cf in state.changed_files:
        if (
            cf.endswith("contracts.py")
            or cf.endswith("conftest.py")
            or cf.endswith("__init__.py")
            or cf in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
        ):
            return None, f"global/config file changed: {cf}"

    # 2. 收集所有有效测试文件
    all_test_files: list[str] = []
    for k in state.files:
        if not k.startswith("tests/") or not k.endswith(".py"):
            continue
        base = k.rsplit("/", 1)[-1]
        if base == "__init__.py":
            continue
        if base.startswith("test_") or base.endswith("_test.py"):
            all_test_files.append(k)

    if not all_test_files:
        return None, "no test files in project"

    # 3. 只改了测试文件（没改 src）→ 只跑改动测试
    changed_src = {
        f for f in state.changed_files
        if f.startswith("src/") and f.endswith(".py")
    }
    changed_tests = {
        f for f in state.changed_files
        if f in all_test_files
    }

    if not changed_src:
        if changed_tests:
            return sorted(changed_tests), f"only test changes ({len(changed_tests)})"
        return None, "no src changes and no test changes"

    # 4. 构建文件级依赖图
    mod_to_file: dict[str, str] = {}
    for k in state.files:
        if not k.endswith(".py"):
            continue
        mod = k[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[:-9]
        mod_to_file[mod] = k

    file_deps: dict[str, set[str]] = {}

    for k, code in state.files.items():
        if not k.endswith(".py"):
            continue
        deps: set[str] = set()
        try:
            tree = ast.parse(code)
        except SyntaxError:
            file_deps[k] = deps
            continue

        cur_dir = k.rsplit("/", 1)[0] if "/" in k else ""

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target_mod = alias.name
                    if target_mod in mod_to_file:
                        deps.add(mod_to_file[target_mod])
                    # 处理 import a.b.c 的前缀包
                    parts = target_mod.split(".")
                    for i in range(len(parts) - 1, 0, -1):
                        sub = ".".join(parts[:i])
                        if sub in mod_to_file:
                            deps.add(mod_to_file[sub])
                            break

            elif isinstance(node, ast.ImportFrom):
                # 处理相对导入
                if node.level and node.level > 0:
                    base_parts = cur_dir.split("/") if cur_dir else []
                    up = node.level - 1
                    if up > len(base_parts):
                        continue
                    if up > 0:
                        base_parts = base_parts[:-up]
                    mod_parts = base_parts + (node.module.split(".") if node.module else [])
                    target_mod = ".".join(mod_parts)
                else:
                    target_mod = node.module or ""

                # (a) 模块本身
                if target_mod in mod_to_file:
                    deps.add(mod_to_file[target_mod])
                # (b) 模块.别名（可能是子模块）
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    full_mod = f"{target_mod}.{alias.name}" if target_mod else alias.name
                    if full_mod in mod_to_file:
                        deps.add(mod_to_file[full_mod])
                # (c) 前缀包
                parts = target_mod.split(".") if target_mod else []
                for i in range(len(parts), 0, -1):
                    sub = ".".join(parts[:i])
                    if sub in mod_to_file:
                        deps.add(mod_to_file[sub])
                        break

        file_deps[k] = deps

    # 5. 传递闭包辅助函数
    def get_trans_deps(start_file: str) -> set[str]:
        seen: set[str] = set()
        queue = list(file_deps.get(start_file, set()))
        while queue:
            cur = queue.pop()
            if cur in seen:
                continue
            seen.add(cur)
            queue.extend(file_deps.get(cur, set()))
        return seen

    # 6. conftest 依赖 changed_src → 全局影响，回退全量
    for k in state.files:
        if k.endswith("conftest.py"):
            if get_trans_deps(k) & changed_src:
                return None, f"conftest {k} depends on changed src"

    # 7. 计算受影响测试
    affected: set[str] = set(changed_tests)
    for tf in all_test_files:
        if tf in affected:
            continue
        if get_trans_deps(tf) & changed_src:
            affected.add(tf)

    if not affected:
        return None, "no affected test identified (fallback to full)"

    if len(affected) >= len(all_test_files):
        return None, "all tests affected"

    if len(all_test_files) >= 8 and len(affected) * 2 >= len(all_test_files):
        return None, f"affected ratio too high ({len(affected)}/{len(all_test_files)})"

    return sorted(affected), f"affected {len(affected)}/{len(all_test_files)}"

# ================= 🌟 新增：多轮迭代 / Base 持久化（Step 8a） =================

def _compute_files_hash(files) -> str:
    """对 .py 文件快照做稳定哈希，用于乐观锁并发控制。

    统一算法：路径 + sha256(内容)。dict 即时算，LazyFileStore 用 _base_index。
    两种输入的 hash 结果可直接比较。
    """
    h = hashlib.sha256()
    if isinstance(files, LazyFileStore):
        for k in sorted(files._base_index):
            h.update(k.encode("utf-8"))
            h.update(b"\0")
            h.update(files._base_index[k].encode("utf-8"))
            h.update(b"\0")
    else:
        for k in sorted(files.keys()):
            h.update(k.encode("utf-8"))
            h.update(b"\0")
            content_hash = hashlib.sha256(files[k].encode("utf-8")).hexdigest()
            h.update(content_hash.encode("utf-8"))
            h.update(b"\0")
    return h.hexdigest()


def _commit_state_to_base(state: AgentState, task_id: str) -> tuple[bool, str]:
    if not state.workspace_dir:
        return False, "workspace_dir 为空"

    project_id = state.workspace_dir.split("/", 1)[0]
    base_dir = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")
    if not os.path.isdir(base_dir):
        return False, f"base 目录不存在: {base_dir}"

    try:
        current_base_files = load_base_files(project_id)
    except Exception as e:
        return False, f"读取当前 base 失败: {e}"

    current_hash = _compute_files_hash(current_base_files)
    if state.base_hash and current_hash != state.base_hash:
        return False, "base 已被其他任务修改（乐观锁冲突），请重试"

    # ── 计算变更清单（仅 .py）──
    if isinstance(state.files, LazyFileStore):
        state_keys = set(state.files.keys())
        current_keys = set(current_base_files.keys())
        added_files = sorted(
            f for f in state_keys - current_keys if f.endswith(".py")
        )
        deleted_files = sorted(
            f for f in current_keys - state_keys if f.endswith(".py")
        )
        modified_files = []
        for f in sorted(state_keys & current_keys):
            if not f.endswith(".py"):
                continue
            state_hash = state.files._base_index.get(f)
            if state_hash is None:
                state_hash = hashlib.sha256(
                    state.files._overlay.get(f, "").encode("utf-8")
                ).hexdigest()
            cur_hash = hashlib.sha256(current_base_files[f].encode("utf-8")).hexdigest()
            if state_hash != cur_hash:
                modified_files.append(f)
    else:
        added_files = sorted(
            f for f in state.files
            if f.endswith(".py") and f not in current_base_files
        )
        modified_files = sorted(
            f for f in state.files
            if f.endswith(".py")
            and f in current_base_files
            and state.files[f] != current_base_files[f]
        )
        deleted_files = sorted(
            f for f in current_base_files
            if f.endswith(".py") and f not in state.files
        )

    # 备份 + manifest（不变）
    snapshot_dir = os.path.join(
        HOST_WORKSPACES_ROOT, project_id, ".snapshots", task_id
    )
    try:
        os.makedirs(snapshot_dir, exist_ok=True)
        for f, content in current_base_files.items():
            sp = os.path.join(snapshot_dir, f)
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            with open(sp, "w", encoding="utf-8") as fh:
                fh.write(content)

        manifest = {
            "task_id": task_id,
            "added": added_files,
            "modified": modified_files,
            "deleted": deleted_files,
        }
        manifest_path = os.path.join(snapshot_dir, "_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 备份旧 base 快照失败（忽略）: {e}")

    # ── 写回 state.files（只写变更）──
    written = 0
    try:
        if isinstance(state.files, LazyFileStore):
            for rel_path, content in state.files._overlay.items():
                if not rel_path.endswith(".py"):
                    continue
                rel_clean = rel_path.lstrip("/")
                if ".." in rel_clean.split("/"):
                    continue
                full = os.path.join(base_dir, rel_clean)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp_commit"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(content)
                os.replace(tmp, full)
                written += 1
            for rel_path in state.files._deleted:
                if not rel_path.endswith(".py"):
                    continue
                full = os.path.join(base_dir, rel_path.lstrip("/"))
                if os.path.isfile(full):
                    os.remove(full)
        else:
            for rel_path, content in state.files.items():
                if not rel_path.endswith(".py"):
                    continue
                rel_clean = rel_path.lstrip("/")
                if ".." in rel_clean.split("/"):
                    continue
                full = os.path.join(base_dir, rel_clean)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp_commit"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(content)
                os.replace(tmp, full)
                written += 1
    except Exception as e:
        return False, f"写回 base 失败: {e}"

    state.committed = True
    return (
        True,
        f"已写回 {written} 个 .py 到 base"
        f"（新增 {len(added_files)} / 修改 {len(modified_files)} / 删除 {len(deleted_files)}），"
        f"快照: .snapshots/{task_id}",
    )


def _rollback_base_from_snapshot(project_id: str, task_id: str) -> tuple[bool, str]:
    """
    根据 .snapshots/<task_id>/_manifest.json 回滚 base：
    - 删除 manifest.added 中的文件
    - 从快照还原 manifest.modified / manifest.deleted 中的文件
    """
    import shutil as _shutil

    snapshot_dir = os.path.join(
        HOST_WORKSPACES_ROOT, project_id, ".snapshots", task_id
    )
    base_dir = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")
    manifest_path = os.path.join(snapshot_dir, "_manifest.json")

    if not os.path.isdir(snapshot_dir):
        return False, f"快照目录不存在: {snapshot_dir}"
    if not os.path.isfile(manifest_path):
        return False, f"快照缺少 _manifest.json: {manifest_path}"

    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception as e:
        return False, f"读取 _manifest.json 失败: {e}"

    removed = 0
    for rel in manifest.get("added", []):
        full = os.path.join(base_dir, rel)
        if os.path.isfile(full):
            os.remove(full)
            removed += 1

    restored = 0
    for rel in manifest.get("modified", []) + manifest.get("deleted", []):
        src = os.path.join(snapshot_dir, rel)
        if os.path.isfile(src):
            dst = os.path.join(base_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _shutil.copy2(src, dst)
            restored += 1

    return True, f"回滚完成：删除新增 {removed} 个，还原 {restored} 个"


# ================= 🌟 新增：可观测性导出（Step 8c） =================

TRACES_DIR = os.path.join(os.path.expanduser("~/.coding_agent_cache"), "traces")
os.makedirs(TRACES_DIR, exist_ok=True)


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
) -> None:
    """
    导出结构化 trace JSON 到 ~/.coding_agent_cache/traces/<task_id>.json，
    并追加一行摘要到 _metrics.jsonl。
    导出失败不影响主流程。
    """
    try:
        from datetime import datetime, timezone

        os.makedirs(TRACES_DIR, exist_ok=True)
        payload = _trace_to_dict(trace, state, status, task_id, extra=extra)
        payload["exported_at"] = datetime.now(timezone.utc).isoformat()

        # 1. 单任务完整 JSON（原子写）
        trace_path = os.path.join(TRACES_DIR, f"{task_id}.json")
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
        }
        metrics_path = os.path.join(TRACES_DIR, "_metrics.jsonl")
        with open(metrics_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, ensure_ascii=False) + "\n")

        print(f"📈 Trace 已导出: {trace_path}")
        print(f"📈 指标摘要已追加: {metrics_path}")
    except Exception as e:
        print(f"⚠️ Trace 导出失败（不影响任务结果）: {e}")

# ================= MCP 异步执行器 =================
class MCPAsyncExecutor:
    def __init__(self, max_workers=5):
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="MCP_Worker")
        self._local = threading.local()

    def _get_loop(self):
        if not hasattr(self._local, "loop"):
            self._local.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._local.loop)
        return self._local.loop

    def execute(self, coro):
        def _run_in_thread():
            loop = self._get_loop()
            return loop.run_until_complete(coro)
        future = self.executor.submit(_run_in_thread)
        return future.result()


mcp_executor = MCPAsyncExecutor(max_workers=5)


def call_mcp_sandbox(
    files: dict,
    requirements: list,
    workspace_dir: str | None = None,
    test_targets: list[str] | None = None,
    sandbox_timeout: int | None = None,   # 🌟 9c-1
) -> tuple[bool, str, dict]:
    args = {"files": files, "requirements": requirements}
    if workspace_dir:
        args["workspace_dir"] = workspace_dir
    if test_targets:
        args["test_targets"] = test_targets
    if sandbox_timeout:
        args["sandbox_timeout"] = int(sandbox_timeout)

    async def _async_call():
        async with Client("http://127.0.0.1:8000/mcp") as mcp_client:
            res = await mcp_client.call_tool("run_sandbox_test", arguments=args)
            if hasattr(res, 'content') and len(res.content) > 0:
                return json.loads(res.content[0].text)
            return {"success": False, "error_log": "MCP Server 返回了空内容", "updated_files": files}

    try:
        res_dict = mcp_executor.execute(_async_call())
        return res_dict["success"], res_dict["error_log"], res_dict["updated_files"]
    except Exception as e:
        print(f"[Celery] MCP 网络调用失败:\n{traceback.format_exc()}")
        return False, f"MCP Server 网络调用失败: {str(e)}", files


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