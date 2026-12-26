# tools/patching.py
from __future__ import annotations
import re
import difflib

from runtime.state import AgentState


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