# agents/reviewer.py
from __future__ import annotations

import prompts
from tools.context import _files_to_str
from tools.llm import call_llm
from tools.patching import _build_review_diff


def review_greenfield(state, trace, trajectory_text: str = "") -> str:
    full_code_str = _files_to_str(state.files)
    user_content = f"原始需求：\n{state.requirement}\n\n当前代码：\n{full_code_str}"
    if trajectory_text:
        user_content = (
            f"【历史修复轨迹摘要（参考）】\n{trajectory_text}\n\n"
            + user_content
        )
    return call_llm(
        prompts.REVIEWER_PROMPT,
        user_content,
        trace,
        f"Reviewer_Try{state.attempt}",
        max_tokens=6144,
    )


def review_existing(state, trace, trajectory_text: str = "") -> str:
    if state.original_files:
        diff_str, truncated = _build_review_diff(state)
        if truncated:
            print(f"⚠️ diff 超过长度限制被截断: {truncated}")
        print(f"📏 Reviewer 输入 diff 长度: {len(diff_str)} 字符")
        review_files = {
            k: state.files[k] for k in state.changed_files if k in state.files
        }
        full_code_str = _files_to_str(review_files)
        reviewer_input = (
            f"【增量需求】\n{state.requirement}\n\n"
            f"【本次变更 diff（重点审查）】\n{diff_str}\n\n"
            f"【变更文件完整代码（仅供参考上下文）】\n{full_code_str}\n\n"
            f"【审查指令】只审查 diff 中的新增(+)行；"
            f"不要对未出现在 diff 中的老代码提意见。"
        )
        if trajectory_text:
            reviewer_input = (
                f"【历史修复轨迹摘要（参考）】\n{trajectory_text}\n\n"
                + reviewer_input
            )
        return call_llm(
            prompts.REVIEWER_PROMPT_EXISTING,
            reviewer_input,
            trace,
            f"Reviewer_Existing_Try{state.attempt}",
            max_tokens=8192,
        )

    print("⚠️ original_files 为空（可能是旧版本 Redis 状态），降级为完整代码审查")
    review_files = {
        k: state.files[k] for k in state.changed_files if k in state.files
    }
    full_code_str = _files_to_str(review_files)
    user_content = f"原始需求：\n{state.requirement}\n\n当前代码：\n{full_code_str}"
    if trajectory_text:
        user_content = (
            f"【历史修复轨迹摘要（参考）】\n{trajectory_text}\n\n"
            + user_content
        )
    return call_llm(
        prompts.REVIEWER_PROMPT,
        user_content,
        trace,
        f"Reviewer_Try{state.attempt}",
        max_tokens=6144,
    )