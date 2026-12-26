# agents/planner.py
from __future__ import annotations

import prompts
from tools.context import _build_planner_context
from tools.llm import call_llm


def plan_greenfield(state, trace) -> str:
    return call_llm(
        prompts.PLANNER_PROMPT, state.requirement, trace, "Planner",
        max_tokens=8192,
    )


def plan_existing(state, trace) -> str:
    planner_input = (
        f"【增量需求】\n{state.requirement}\n\n"
        f"【目标文件清单】\n{state.target_files}\n\n"
        f"【相关上下文代码】\n{_build_planner_context(state)}"
    )
    return call_llm(
        prompts.PLANNER_PROMPT_EXISTING,
        planner_input,
        trace,
        "Planner_Existing",
    )