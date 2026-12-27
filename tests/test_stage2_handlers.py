# tests/test_stage2_handlers.py
import pytest

from executors.base import Budget, ExecResult
from runtime import handlers as H
from runtime.state import AgentState
from tracer import Trace


def _state():
    s = AgentState("parent req", mode="existing",
                   workspace_dir="proj1/parent_t1", persist=True)
    s.requirements = ["pytest"]
    return s


# ------------------------------------------------------ handle_decomposing

def test_handle_decomposing_success(monkeypatch):
    monkeypatch.setattr(H, "decompose",
                        lambda state, trace: (
                            {"subtasks": [{"id": "st1", "description": "a",
                                           "depends_on": [], "target_files": ["src/a.py"],
                                           "acceptance": "ok"}],
                             "parent_acceptance": "all good", "reasoning": "r"},
                            "",
                        ))
    monkeypatch.setattr(H, "_collect_baseline", lambda state, trace: None)

    s = _state()
    H.handle_decomposing(s, Trace("t1"))
    assert s.phase == "EXECUTING_SUBTASKS"
    assert s.subtask_mode is True
    assert s.subtask_dag is not None
    assert s.parent_acceptance == "all good"
    assert s.decomposition_fallback_reason == ""


def test_handle_decomposing_fallback(monkeypatch):
    monkeypatch.setattr(H, "decompose",
                        lambda state, trace: (None, "invalid_dag: cycle detected"))
    called = []
    monkeypatch.setattr(H, "_collect_baseline", lambda state, trace: called.append(1))

    s = _state()
    H.handle_decomposing(s, Trace("t1"))
    assert s.phase == "ANALYZING"
    assert s.subtask_mode is False
    assert s.subtask_dag is None
    assert "cycle" in s.decomposition_fallback_reason
    assert called == []   # fallback 不触发父级 baseline（handle_analyzing 会自己做）


# ------------------------------------------------------ handle_executing_subtasks

class _FakeExec:
    pass


def test_handle_executing_subtasks_success(monkeypatch):
    def fake_run_dag(state, dag, executor, trace, parent_budget):
        state.subtask_results = {"st1": "SUCCESS", "st2": "SUCCESS"}
        return True, ""

    monkeypatch.setattr(H, "run_dag", fake_run_dag)

    s = _state()
    s.subtask_dag = {"subtasks": [{"id": "st1"}, {"id": "st2"}],
                     "parent_acceptance": "", "reasoning": ""}
    s.phase = "EXECUTING_SUBTASKS"
    s.subtask_mode = True

    tr = Trace("t1")
    tr.budget_tracker = type("BT", (), {"budget": Budget()})()
    H.handle_executing_subtasks(s, tr, executor=_FakeExec())
    assert s.phase == "AGGREGATING"
    assert s.subtask_results == {"st1": "SUCCESS", "st2": "SUCCESS"}


def test_handle_executing_subtasks_failure(monkeypatch):
    def fake_run_dag(state, dag, executor, trace, parent_budget):
        state.subtask_results = {"st1": "SUCCESS", "st2": "FAILED"}
        return False, "subtask st2 FAILED (error_type=PIPELINE_FAILED): boom"

    monkeypatch.setattr(H, "run_dag", fake_run_dag)

    s = _state()
    s.subtask_dag = {"subtasks": [{"id": "st1"}, {"id": "st2"}],
                     "parent_acceptance": "", "reasoning": ""}
    s.subtask_mode = True

    H.handle_executing_subtasks(s, Trace("t1"), executor=_FakeExec())
    assert s.phase == "FAILED"
    assert "st2" in s.error_log
    assert s.subtask_results["st2"] == "FAILED"


def test_handle_executing_subtasks_empty_dag():
    s = _state()
    s.subtask_mode = True
    H.handle_executing_subtasks(s, Trace("t1"), executor=_FakeExec())
    assert s.phase == "FAILED"
    assert "subtask_dag" in s.error_log


# ------------------------------------------------------ handle_aggregating

def test_handle_aggregating_success(monkeypatch):
    monkeypatch.setattr(H, "call_mcp_sandbox",
                        lambda files, reqs, workspace_dir=None, test_targets=None,
                               sandbox_timeout=None: (True, "ok", {}))

    s = _state()
    s.subtask_mode = True
    H.handle_aggregating(s, Trace("t1"))
    assert s.phase == "SUCCESS"
    assert s.is_success is True


def test_handle_aggregating_baseline_filter(monkeypatch):
    # 失败输出全是 baseline 既有错误（同一归一化签名）
    err = (
        'tests/test_old.py:12: error: Module "src.a" has no attribute "x"  [attr-defined]\n'
        'FAILED tests/test_old.py::test_old - AssertionError: boom\n'
    )
    monkeypatch.setattr(H, "call_mcp_sandbox",
                        lambda *a, **k: (False, err, {}))

    s = _state()
    s.subtask_mode = True
    s.baseline_signatures = {
        H._sig_to_str(("mypy", "tests/test_old.py", "attr-defined",
                       'Module "src.a" has no attribute "x"')),
        H._sig_to_str(("pytest", "tests/test_old.py::test_old")),
    }
    H.handle_aggregating(s, Trace("t1"))
    assert s.phase == "SUCCESS"
    assert s.is_success is True


def test_handle_aggregating_new_failure(monkeypatch):
    err = 'FAILED tests/test_new.py::test_new - AssertionError: boom\n'
    monkeypatch.setattr(H, "call_mcp_sandbox",
                        lambda *a, **k: (False, err, {}))
    s = _state()
    s.subtask_mode = True
    s.baseline_signatures = {H._sig_to_str(("pytest", "tests/test_old.py::test_old"))}
    H.handle_aggregating(s, Trace("t1"))
    assert s.phase == "FAILED"
    assert "parent aggregation failed" in s.error_log