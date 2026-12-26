# agents/coder.py
from __future__ import annotations

import re

import prompts
from tools.context import _build_planner_context
from tools.llm import call_llm
from tools.patching import _parse_requirements_from_output, parse_multi_files


def _diagnose_coder_output(text: str, out_tokens: int, max_tokens: int) -> tuple[str, str]:
    """原样从 runtime/handlers 搬入。"""
    if out_tokens >= max_tokens - 10:
        return "truncated", f"out={out_tokens}/{max_tokens} 打满上限"
    n_fences = text.count("```")
    if n_fences == 0 and "### FILE:" in text:
        return "format_broken", "输出包含 ### FILE: 但无任何 markdown ``` 围栏"
    if n_fences % 2 == 1:
        return "format_broken", f"``` 计数为奇数({n_fences})，markdown 未闭合"
    tail = (text or "").rstrip()
    if tail and not tail.endswith("```"):
        if not tail.endswith("---END_REQUIREMENTS---"):
            return "tail_outside_block", f"末尾不在代码块内: {tail[-60:]!r}"
    return "ok", ""


def read_last_span_out_tokens(trace) -> int:
    """读取 trace 最后一个 span 的 out tokens（原逻辑封装）。"""
    last_span = trace.spans[-1] if trace.spans else None
    if last_span and "tokens" in (last_span.attributes or {}):
        try:
            tok = last_span.attributes["tokens"]
            m = re.search(r'out:(\d+)', tok)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return 0


def code_greenfield(state, trace) -> tuple[dict[str, str], list[str] | None, str]:
    coder_out = call_llm(
        prompts.CODER_PROMPT,
        f"规划如下：\n{state.plan}",
        trace,
        "Coder_Init",
        max_tokens=8192,
    )

    parsed_reqs = _parse_requirements_from_output(coder_out)
    reqs = list(parsed_reqs) if parsed_reqs else None
    if parsed_reqs:
        print(f"📦 Coder_Init 依赖: {parsed_reqs}")

    out_tokens = read_last_span_out_tokens(trace)
    kind, detail = _diagnose_coder_output(coder_out, out_tokens, 8192)

    retry_suffix = None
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

    files = parse_multi_files(coder_out)
    if not files and retry_suffix:
        retry_out = call_llm(
            prompts.CODER_PROMPT,
            f"规划如下：\n{state.plan}" + retry_suffix,
            trace, "Coder_Init_Retry", max_tokens=8192,
        )
        files = parse_multi_files(retry_out)
        retry_reqs = _parse_requirements_from_output(retry_out)
        if retry_reqs:
            base = reqs if reqs is not None else []
            reqs = sorted(set(base) | set(retry_reqs))
            print(f"📦 Coder_Init_Retry 依赖: {reqs}")
    return files, reqs, kind


def code_existing(state, trace) -> tuple[dict[str, str], list[str] | None, str]:
    coder_input = (
        f"【增量规划】\n{state.plan}\n\n"
        f"【当前 target 文件完整代码 + 上下文骨架】\n{_build_planner_context(state)}\n\n"
        f"【要求】\n"
        f"- 只输出需要修改的 target_files（完整文件内容，不要 diff）\n"
        f"- 严禁修改 contracts.py\n"
        f"- 若确实需要新增辅助文件，可以在 src/ 下自由创建（会作为新文件加入）\n"
    )
    coder_out = call_llm(
        prompts.CODER_PROMPT_EXISTING,
        coder_input,
        trace,
        "Coder_Existing",
        max_tokens=8192,
    )

    out_tokens = read_last_span_out_tokens(trace)
    kind, detail = _diagnose_coder_output(coder_out, out_tokens, 8192)

    new_reqs = _parse_requirements_from_output(coder_out)
    reqs = None
    if new_reqs:
        reqs = sorted(set(state.requirements) | set(new_reqs))
        print(f"📦 Coder_Existing 更新依赖: {reqs}")

    files = parse_multi_files(coder_out)
    if not files and kind in ("truncated", "format_broken"):
        print(f"⚠️ Coder_Existing 输出异常（{kind}: {detail}），精简重试")
        if kind == "truncated":
            retry_suffix = (
                "\n\n【紧急约束 - 精简版输出】\n"
                "1. 只输出【需要修改的 target 文件】，输出完整文件内容（不要 diff）\n"
                "2. 不要重复输出未修改的文件\n"
                "3. 不要写长注释/docstring，注释量 ≤ 代码量 15%\n"
                "4. 每个 ### FILE 块严格闭合三个反引号\n"
            )
        else:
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
        retry_out = call_llm(
            prompts.CODER_PROMPT_EXISTING,
            coder_input + retry_suffix,
            trace,
            "Coder_Existing_Retry",
            max_tokens=8192,
        )
        files = parse_multi_files(retry_out)
        retry_reqs = _parse_requirements_from_output(retry_out)
        if retry_reqs:
            base = reqs if reqs is not None else state.requirements
            reqs = sorted(set(base) | set(retry_reqs))
            print(f"📦 Coder_Existing_Retry 更新依赖: {reqs}")
    return files, reqs, kind