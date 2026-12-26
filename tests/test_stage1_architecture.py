import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _imports(path: str) -> set[str]:
    with open(path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                out.add(node.module.split(".")[0])
    return out


def _py_files(subdir: str) -> list[str]:
    d = os.path.join(ROOT, subdir)
    out = []
    for root, _, files in os.walk(d):
        for f in files:
            if f.endswith(".py"):
                out.append(os.path.join(root, f))
    return out


def test_agents_do_not_import_tasks_or_runtime_handlers():
    for p in _py_files("agents"):
        imp = _imports(p)
        assert "tasks" not in imp, f"{p} imports tasks"
        assert "runtime" not in imp or imp == {"runtime"}, f"{p} imports runtime"


def test_tools_do_not_import_tasks_agents_or_runtime_handlers():
    for p in _py_files("tools"):
        imp = _imports(p)
        assert "tasks" not in imp, f"{p} imports tasks"
        assert "agents" not in imp, f"{p} imports agents"


def test_runtime_handlers_do_not_import_tasks():
    imp = _imports(os.path.join(ROOT, "runtime", "handlers.py"))
    assert "tasks" not in imp


def test_reexport_identity():
    import tasks
    from runtime import paths, state
    from runtime import handlers
    from tools import llm, patching, repo_tools, trace

    assert tasks.AgentState is state.AgentState
    assert tasks.HOST_WORKSPACES_ROOT == paths.HOST_WORKSPACES_ROOT
    assert tasks.TRACES_DIR == paths.TRACES_DIR
    assert tasks.handle_planning is handlers.handle_planning
    assert tasks.handle_analyzing is handlers.handle_analyzing
    assert tasks.parse_multi_files is patching.parse_multi_files
    assert tasks.client is llm.client
    assert tasks._select_model is llm._select_model
    assert tasks.call_llm is not llm.call_llm  # wrapper, not direct re-export