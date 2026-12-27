# tests/test_stage2_decomposer.py
import json

from agents.decomposer import decompose
from runtime.state import AgentState
from tracer import Trace


def _make_state():
    s = AgentState("do x", mode="existing", workspace_dir="p/t1")
    s.files = {
        "src/a.py": "def f():\n    return 1\n",
        "src/b.py": "from src.a import f\ndef g():\n    return f()\n",
        "tests/test_a.py": "from src.a import f\n",
    }
    return s


def _ok_dag():
    return {
        "subtasks": [
            {"id": "st1", "description": "modify a", "depends_on": [],
             "target_files": ["src/a.py"], "acceptance": "a works"},
            {"id": "st2", "description": "modify b", "depends_on": ["st1"],
             "target_files": ["src/b.py"], "acceptance": "b works"},
        ],
        "parent_acceptance": "all good",
        "reasoning": "two files, sequential",
    }


def test_decompose_ok_fenced(monkeypatch):
    dag = _ok_dag()
    monkeypatch.setattr(
        "agents.decomposer.call_llm",
        lambda *a, **k: "```json\n" + json.dumps(dag) + "\n```",
    )
    d, reason = decompose(_make_state(), Trace("t1"))
    assert d is not None, reason
    assert len(d["subtasks"]) == 2


def test_decompose_ok_bare_json(monkeypatch):
    dag = _ok_dag()
    monkeypatch.setattr(
        "agents.decomposer.call_llm",
        lambda *a, **k: json.dumps(dag),
    )
    d, reason = decompose(_make_state(), Trace("t1"))
    assert d is not None, reason


def test_decompose_no_split(monkeypatch):
    monkeypatch.setattr(
        "agents.decomposer.call_llm",
        lambda *a, **k: '```json\n{"subtasks": [], "parent_acceptance": "", "reasoning": "no need"}\n```',
    )
    d, reason = decompose(_make_state(), Trace("t1"))
    assert d is None
    assert "no_split" in reason


def test_decompose_invalid_json(monkeypatch):
    monkeypatch.setattr("agents.decomposer.call_llm", lambda *a, **k: "not json at all")
    d, reason = decompose(_make_state(), Trace("t1"))
    assert d is None
    assert "JSON" in reason


def test_decompose_invalid_cycle(monkeypatch):
    bad = {
        "subtasks": [
            {"id": "st1", "description": "x", "depends_on": ["st2"],
             "target_files": ["src/a.py"], "acceptance": "ok"},
            {"id": "st2", "description": "y", "depends_on": ["st1"],
             "target_files": ["src/b.py"], "acceptance": "ok"},
        ],
        "parent_acceptance": "",
        "reasoning": "",
    }
    monkeypatch.setattr(
        "agents.decomposer.call_llm",
        lambda *a, **k: json.dumps(bad),
    )
    d, reason = decompose(_make_state(), Trace("t1"))
    assert d is None
    assert "cycle" in reason