# agents/fixer.py
from __future__ import annotations

import prompts
from tools.llm import call_llm


def fix_code(
    state, trace,
    compressed_error: str,
    file_tree_str: str,
    sliced_files_str: str,
    trajectory_text: str = "",
    context_text: str = "",
) -> str:
    fix_code_prompt = (
        f"报错信息：\n{compressed_error}\n\n"
        f"当前项目文件树：{file_tree_str}\n\n"
        f"当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n"
        f"【Infra 修复死命令 - 拓扑自洽】1. 自上而下修复。2. 一次性输出所有需要同步修改的调用方文件。"
        f"3. 禁止震荡。4. 【属性缺失特判】：遇到 'has no attribute' 且已提供源文件时，立即补充定义。"
        f"5. 【严禁改名】：不要给已有函数/类加前导下划线。"
        f"6. 【严禁凭空新增】：error_log 未提到的符号不能瞎加。"
    )
    if trajectory_text:
        fix_code_prompt = (
            f"【历史修复轨迹摘要（仅供参考，当前报错以下方为准）】\n{trajectory_text}\n\n"
            + fix_code_prompt
        )
    if context_text:
        fix_code_prompt = (
            f"【参考上下文（历史经验与规范，仅供修复参考）】\n{context_text}\n\n"
            + fix_code_prompt
        )
    return call_llm(
        prompts.FIXER_CODER_PROMPT, fix_code_prompt, trace,
        f"Fixer_Code_Try{state.attempt}",
        max_tokens=8192,
    )


def fix_test(
    state, trace,
    compressed_error: str,
    file_tree_str: str,
    sliced_files_str: str,
    trajectory_text: str = "",
    context_text: str = "",
) -> str:
    fix_test_prompt = (
        f"报错信息：\n{compressed_error}\n\n"
        f"当前项目文件树：{file_tree_str}\n\n"
        f"当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n"
        f"【Infra 修复死命令】请仔细核对已修正的底层契约和实现，同步修改测试用例。"
    )
    if trajectory_text:
        fix_test_prompt = (
            f"【历史修复轨迹摘要（仅供参考，当前报错以下方为准）】\n{trajectory_text}\n\n"
            + fix_test_prompt
        )
    if context_text:
        fix_test_prompt = (
            f"【参考上下文（历史经验与规范，仅供修复参考）】\n{context_text}\n\n"
            + fix_test_prompt
        )
    return call_llm(
        prompts.FIXER_TESTER_PROMPT, fix_test_prompt, trace,
        f"Fixer_Test_Try{state.attempt}",
        max_tokens=8192,
    )