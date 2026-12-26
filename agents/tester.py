# agents/tester.py
from __future__ import annotations

import prompts
from tools.context import _files_to_str, _list_test_files
from tools.llm import call_llm
from tools.patching import parse_multi_files

from agents.coder import _diagnose_coder_output, read_last_span_out_tokens


def test_greenfield(state, trace) -> dict[str, str]:
    tester_out = call_llm(
        prompts.TESTER_PROMPT,
        f"主逻辑代码：\n{state.files}\n依赖库：{state.requirements}",
        trace,
        "Tester_Init",
        max_tokens=8192,
    )
    test_files = parse_multi_files(tester_out)

    out_tokens = read_last_span_out_tokens(trace)
    kind, detail = _diagnose_coder_output(tester_out, out_tokens, 8192)
    if not test_files and kind in ("truncated", "format_broken"):
        print(f"⚠️ Tester_Init 输出异常（{kind}: {detail}），尝试精简重试（只补关键测试）")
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
    return test_files


def test_existing(state, trace, filtered: dict[str, str]) -> dict[str, str]:
    tester_input = (
        f"【增量规划】\n{state.plan}\n\n"
        f"【已修改的主代码】\n{_files_to_str(filtered)}\n\n"
        f"【现有测试文件清单】\n{_list_test_files(state.files)}\n\n"
        f"【要求】\n"
        f"- 为新增功能补充测试，不要重复已有测试\n"
        f"- 不要改动已存在且通过的老测试（除非规划里说明了 breaking change）\n"
    )
    tester_out = call_llm(
        prompts.TESTER_PROMPT_EXISTING,
        tester_input,
        trace,
        "Tester_Existing",
    )
    return parse_multi_files(tester_out)