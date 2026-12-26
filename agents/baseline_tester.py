# agents/baseline_tester.py
from __future__ import annotations

import prompts
from repo_mapper import RepoMapper
from tools.context import _files_to_str
from tools.llm import call_llm
from tools.patching import parse_multi_files


def generate_baseline_files(state, trace) -> dict[str, str]:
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
    return baseline_files