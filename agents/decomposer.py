# agents/decomposer.py
from __future__ import annotations

import json
import re

import prompts
from repo_mapper import RepoMapper
from tools.dag import SubtaskDAG, validate_dag
from tools.llm import call_llm


def _extract_json(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', text)
    if m:
        return m.group(1)
    m2 = re.search(r'\{[\s\S]*\}', text)
    if m2:
        return m2.group(0)
    return None


def _inventory(state) -> tuple[str, str]:
    repo_map = RepoMapper(state.files, repo_index=state.repo_index)
    lines = []
    for mod_name, symbols in repo_map.module_symbols.items():
        if not symbols:
            continue
        file_path = mod_name.replace(".", "/") + ".py"
        lines.append(f"- {file_path}: {', '.join(symbols.keys())}")
    inventory_str = "\n".join(lines)
    file_list = "\n".join(f"- {k}" for k in sorted(state.files.keys()))
    return inventory_str, file_list


def decompose(state, trace) -> tuple[dict | None, str]:
    """调用 LLM 生成子任务 DAG。

    返回 (dag_dict, reason)：
      - dag_dict 非 None → 合法 DAG（已 validate）
      - dag_dict 为 None → reason 说明原因（"no_split" 或解析/校验失败），调用方 fallback 单流程
    """
    inventory_str, file_list = _inventory(state)
    user_content = (
        f"【需求】\n{state.requirement}\n\n"
        f"【项目文件清单】\n{file_list}\n\n"
        f"【项目符号清单】\n{inventory_str}"
    )
    out = call_llm(
        prompts.DECOMPOSER_PROMPT,
        user_content,
        trace,
        "Decomposer",
        max_tokens=4096,
    )

    json_str = _extract_json(out)
    if not json_str:
        return None, "decomposer 输出未包含 JSON"

    try:
        dag_dict = json.loads(json_str)
    except json.JSONDecodeError as e:
        return None, f"decomposer JSON 解析失败: {e}"

    ok, reason = validate_dag(dag_dict)
    if not ok:
        return None, f"invalid_dag: {reason}"

    dag = SubtaskDAG.from_dict(dag_dict)
    return dag.to_dict(), ""