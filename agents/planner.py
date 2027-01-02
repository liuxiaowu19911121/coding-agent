# agents/planner.py
from __future__ import annotations

import prompts
from tools.context import _build_planner_context
from tools.llm import call_llm


def plan_greenfield(state, trace, context_text: str = "") -> str:
    user_content = state.requirement
    if context_text:
        user_content = (
            f"【参考上下文（历史经验与规范，仅供规划参考）】\n{context_text}\n\n"
            f"【需求】\n{user_content}"
        )
    return call_llm(
        prompts.PLANNER_PROMPT, user_content, trace, "Planner",
        max_tokens=8192,
    )


def plan_existing(state, trace, context_text: str = "") -> str:
    planner_input = (
        f"【增量需求】\n{state.requirement}\n\n"
        f"【目标文件清单】\n{state.target_files}\n\n"
        f"【相关上下文代码】\n{_build_planner_context(state)}"
    )
    if context_text:
        planner_input = (
            f"【参考上下文（历史经验与规范，仅供规划参考）】\n{context_text}\n\n"
            + planner_input
        )
    return call_llm(
        prompts.PLANNER_PROMPT_EXISTING,
        planner_input,
        trace,
        "Planner_Existing",
    )