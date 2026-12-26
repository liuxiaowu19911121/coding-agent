# tools/context.py
from __future__ import annotations

import ast

from runtime.state import AgentState


# ================= AST 骨架化 + 上下文组装 =================
def _skeletonize(code: str) -> str:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    new_body = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
            new_body.append(node)
        elif isinstance(node, ast.ClassDef):
            new_methods = []
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m.body = [ast.Pass()]
                    new_methods.append(m)
                elif isinstance(m, ast.AnnAssign):
                    new_methods.append(m)
            node.body = new_methods if new_methods else [ast.Pass()]
            new_body.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body = [ast.Pass()]
            new_body.append(node)

    new_module = ast.Module(body=new_body, type_ignores=[])
    try:
        return ast.unparse(new_module)
    except Exception:
        return code


def _build_planner_context(state: AgentState) -> str:
    parts = []
    for f in state.target_files:
        if f in state.files:
            parts.append(f"### FILE: {f} [已存在，需修改]\n```python\n{state.files[f]}\n```")
        else:
            parts.append(f"### FILE: {f} [新增文件，尚不存在]")
    for f in state.context_files:
        if f in state.target_files or f not in state.files:
            continue
        parts.append(f"### FILE: {f} [仅符号骨架，不改]\n```python\n{_skeletonize(state.files[f])}\n```")
    return "\n\n".join(parts)


def _files_to_str(files: dict[str, str]) -> str:
    return "\n\n".join(f"### FILE: {k}\n```python\n{v}\n```" for k, v in files.items())


def _list_test_files(files: dict[str, str]) -> str:
    tests = [
        k for k in files.keys()
        if k.startswith("tests/") and k.endswith(".py") and not k.endswith("__init__.py")
    ]
    return "\n".join(f"- {t}" for t in tests)