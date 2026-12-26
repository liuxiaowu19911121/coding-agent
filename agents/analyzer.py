# agents/analyzer.py
from __future__ import annotations

import json
import re

import prompts
from repo_mapper import RepoMapper
from tools.llm import call_llm


def analyze(state, trace) -> dict:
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
    return analysis