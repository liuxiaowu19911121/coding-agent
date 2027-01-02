# tests/test_stage3_context_providers_day4.py
import pytest

from context_providers import ContextItem
from runtime import handlers as H
from runtime.state import AgentState
from tracer import Trace


def _state():
    s = AgentState("给项目加 foo 能力", mode="existing",
                   workspace_dir="proj1/t1", persist=True)
    s.target_files = ["src/a.py"]
    s.changed_files = {"src/a.py"}
    return s


# ------------------------------------------------------ _retrieve_context_for_llm

def test_retrieve_context_disabled_no_search(monkeypatch):
    monkeypatch.setattr(H, "is_context_providers_enabled", lambda: False)
    called = []

    class FakeReg:
        def search_all(self, *a, **k):
            called.append(1)
            return [], {}

    monkeypatch.setattr("context_providers.get_registry", lambda: FakeReg())

    s = _state()
    text, stats = H._retrieve_context_for_llm(s, error_log="err", phase="planning")
    assert text == ""
    assert stats == {}
    assert called == []
    assert s.context_provider_stats == []


def test_retrieve_context_enabled_injects_and_stats(monkeypatch):
    monkeypatch.setattr(H, "is_context_providers_enabled", lambda: True)

    items = [ContextItem(item_id="x", kind="spec", title="T",
                         content="hello world " * 30, score=1.0)]
    captured = {}

    class FakeReg:
        def search_all(self, query, *a, **k):
            captured["query"] = query
            return items, {
                "providers": ["spec"],
                "hits_by_provider": {"spec": 1},
                "tokens_estimated": 80,
                "truncated": False,
                "items_count": 1,
            }

    monkeypatch.setattr("context_providers.get_registry", lambda: FakeReg())

    s = _state()
    err = 'FAILED tests/test_a.py::test_a - AssertionError: boom\n'
    text, stats = H._retrieve_context_for_llm(s, error_log=err, phase="fixing_attempt_2")

    assert "hello world" in text
    assert stats["phase"] == "fixing_attempt_2"
    assert stats["items_count"] == 1
    assert stats["hits_by_provider"]["spec"] == 1
    assert len(s.context_provider_stats) == 1

    q = captured["query"]
    assert "给项目加 foo 能力" in q.text
    assert any("tests/test_a.py::test_a" in s_ for s_ in q.error_signatures)
    assert "src/a.py" in q.file_paths
    assert q.project_id == "proj1"
    assert q.mode == "existing"


def test_retrieve_context_exception_swallowed(monkeypatch):
    monkeypatch.setattr(H, "is_context_providers_enabled", lambda: True)

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr("context_providers.get_registry", boom)
    s = _state()
    text, stats = H._retrieve_context_for_llm(s, error_log="err", phase="planning")
    assert text == ""
    assert stats == {}
    assert s.context_provider_stats == []


# ------------------------------------------------------ planner prompt injection

def test_plan_greenfield_injects_context(monkeypatch):
    import agents.planner as P
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return "plan"

    monkeypatch.setattr(P, "call_llm", fake_call_llm)
    s = _state()
    out = P.plan_greenfield(s, Trace("t"), context_text="历史经验片段")
    assert out == "plan"
    assert "参考上下文" in captured["user"]
    assert "历史经验片段" in captured["user"]


def test_plan_greenfield_no_context_unchanged(monkeypatch):
    import agents.planner as P
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return "plan"

    monkeypatch.setattr(P, "call_llm", fake_call_llm)
    s = _state()
    P.plan_greenfield(s, Trace("t"))
    assert captured["user"] == s.requirement


def test_plan_existing_injects_context(monkeypatch):
    import agents.planner as P
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return "plan"

    monkeypatch.setattr(P, "call_llm", fake_call_llm)
    s = _state()
    s.files = {"src/a.py": "x = 1\n"}
    P.plan_existing(s, Trace("t"), context_text="规范：禁止裸 except")
    assert "参考上下文" in captured["user"]
    assert "禁止裸 except" in captured["user"]
    assert "【增量需求】" in captured["user"]


# ------------------------------------------------------ fixer prompt injection

def test_fix_code_injects_context(monkeypatch):
    import agents.fixer as F
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return ""

    monkeypatch.setattr(F, "call_llm", fake_call_llm)
    s = _state()
    F.fix_code(s, Trace("t"), "err", "- src/a.py", "sliced", context_text="历史修复策略")
    assert "参考上下文" in captured["user"]
    assert "历史修复策略" in captured["user"]
    assert "报错信息" in captured["user"]


def test_fix_code_with_trajectory_and_context_order(monkeypatch):
    import agents.fixer as F
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return ""

    monkeypatch.setattr(F, "call_llm", fake_call_llm)
    s = _state()
    F.fix_code(
        s, Trace("t"), "err", "- src/a.py", "sliced",
        trajectory_text="TRAJ",
        context_text="CTX",
    )
    u = captured["user"]
    assert u.index("CTX") < u.index("TRAJ") < u.index("报错信息")


def test_fix_test_injects_context(monkeypatch):
    import agents.fixer as F
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return ""

    monkeypatch.setattr(F, "call_llm", fake_call_llm)
    s = _state()
    F.fix_test(s, Trace("t"), "err", "- src/a.py", "sliced", context_text="测试规范")
    assert "测试规范" in captured["user"]


# ------------------------------------------------------ AgentState roundtrip

def test_agent_state_context_provider_stats_roundtrip():
    s = _state()
    s.context_provider_stats.append({"phase": "planning", "hits_by_provider": {"spec": 1}})
    d = s.to_dict()
    s2 = AgentState.from_dict(d)
    assert len(s2.context_provider_stats) == 1
    assert s2.context_provider_stats[0]["phase"] == "planning"


# ------------------------------------------------------ trace summary aggregation

def test_trace_summary_includes_context_provider_fields(tmp_path, monkeypatch):
    import json
    import tasks as tasks_mod
    from tools.trace import _export_trace

    monkeypatch.setattr(tasks_mod, "TRACES_DIR", str(tmp_path))
    monkeypatch.setattr("tools.trace.TRACES_DIR", str(tmp_path))

    s = _state()
    s.context_provider_stats = [
        {"phase": "planning", "hits_by_provider": {"spec": 2},
         "tokens_estimated": 100, "items_count": 2},
        {"phase": "fixing_attempt_1", "hits_by_provider": {"history_fix": 1},
         "tokens_estimated": 50, "items_count": 1},
    ]
    tr = Trace("t1")
    _export_trace(tr, s, "SUCCESS", "t1", extra={"committed": True},
                  traces_dir=str(tmp_path))

    mpath = tmp_path / "_metrics.jsonl"
    last = json.loads(mpath.read_text(encoding="utf-8").splitlines()[-1])
    assert last["context_provider_calls"] == 2
    assert last["context_provider_hits"] == 3
    assert last["context_provider_tokens_estimated"] == 150