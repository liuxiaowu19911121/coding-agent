# tests/test_stage2_subtask_runner.py
import json

import pytest

from executors.base import ExecResult, TaskContext
from runtime.state import AgentState
from runtime.subtask_runner import run_dag
from tracer import Trace


def _make_state(tmp_path, files=None):
    """造一个带 base 目录的 state（existing 模式）。"""
    base = tmp_path / "proj1" / "base"
    (base / "src").mkdir(parents=True)
    (base / "tests").mkdir(parents=True)
    files = files or {
        "src/a.py": "def f():\n    return 1\n",
        "src/b.py": "from src.a import f\ndef g():\n    return f()\n",
        "tests/test_a.py": "from src.a import f\n\ndef test_f():\n    assert f() == 1\n",
    }
    for rel, content in files.items():
        full = base / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    s = AgentState("parent req", mode="existing",
                   workspace_dir="proj1/t1", persist=True)
    return s


def _dag(subtasks):
    return {
        "subtasks": subtasks,
        "parent_acceptance": "all good",
        "reasoning": "test",
    }


def _st(sid, deps=None, tfs=None, desc=None, acc="ok"):
    return {
        "id": sid,
        "description": desc or f"do {sid}",
        "depends_on": deps or [],
        "target_files": tfs or [f"src/{sid}.py"],
        "acceptance": acc,
    }


class _FakeExecutor:
    def __init__(self, fail_ids=None, tokens=(10, 20), duration_ms=100):
        self.fail_ids = set(fail_ids or [])
        self.tokens = tokens
        self.duration_ms = duration_ms
        self.calls: list[TaskContext] = []

    def run(self, ctx: TaskContext) -> ExecResult:
        self.calls.append(ctx)
        st_id = ctx.task_id.rsplit("::", 1)[-1] if "::" in ctx.task_id else ctx.task_id
        if st_id in self.fail_ids:
            return ExecResult(
                status="FAILED",
                error=f"fake fail {st_id}",
                error_type="PIPELINE_FAILED",
                tokens_in=self.tokens[0],
                tokens_out=self.tokens[1],
                duration_ms=self.duration_ms,
            )
        return ExecResult(
            status="SUCCESS",
            tokens_in=self.tokens[0],
            tokens_out=self.tokens[1],
            duration_ms=self.duration_ms,
        )


class _ModifyingFakeExecutor(_FakeExecutor):
    """SUCCESS 时往 base 写一个文件模拟子任务 persist。"""
    def __init__(self, base_dir, fail_ids=None):
        super().__init__(fail_ids)
        self.base_dir = base_dir

    def run(self, ctx: TaskContext) -> ExecResult:
        res = super().run(ctx)
        if res.status == "SUCCESS":
            st_id = ctx.task_id.rsplit("::", 1)[-1]
            p = self.base_dir / "src" / f"{st_id}_added.py"
            p.write_text(f"x = 1\n", encoding="utf-8")
        return res


# ------------------------------------------------------ 基础执行

def test_run_dag_success_serial_order(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    dag = _dag([_st("st1"), _st("st2", deps=["st1"])])
    ex = _FakeExecutor()
    ok, err = run_dag(state, dag, ex, Trace("t1"),
                      parent_budget={"max_input_tokens": 0, "max_output_tokens": 0,
                                     "max_duration_ms": 0, "max_sandbox_seconds": 0})
    assert ok, err
    assert [c.task_id for c in ex.calls] == ["t1::st1", "t1::st2"]
    assert all(c.mode == "existing" and c.persist for c in ex.calls)
    assert all(c.enable_decomposer is False for c in ex.calls)
    assert state.subtask_results == {"st1": "SUCCESS", "st2": "SUCCESS"}
    assert state.subtask_task_ids == {"st1": "t1::st1", "st2": "t1::st2"}


def test_run_dag_requirement_contains_acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    dag = _dag([_st("st1", desc="implement foo", acc="foo returns 42")])
    ex = _FakeExecutor()
    ok, err = run_dag(state, dag, ex, Trace("t1"), parent_budget={})
    assert ok, err
    assert "implement foo" in ex.calls[0].requirement
    assert "foo returns 42" in ex.calls[0].requirement


# ------------------------------------------------------ 失败 + 回滚

def test_run_dag_failure_rolls_back_base(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    base_dir = tmp_path / "proj1" / "base"
    orig_a = (base_dir / "src" / "a.py").read_text(encoding="utf-8")

    dag = _dag([_st("st1"), _st("st2", deps=["st1"])])
    ex = _ModifyingFakeExecutor(base_dir, fail_ids={"st2"})

    ok, err = run_dag(state, dag, ex, Trace("t1"), parent_budget={})
    assert not ok
    assert "st2" in err
    assert state.subtask_results["st1"] == "SUCCESS"
    assert state.subtask_results["st2"] == "FAILED"

    # 回滚后：st1 写的新文件被删除，a.py 复原
    assert not (base_dir / "src" / "st1_added.py").exists()
    assert (base_dir / "src" / "a.py").read_text(encoding="utf-8") == orig_a


def test_run_dag_exception_in_executor_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)

    class BoomExecutor:
        def run(self, ctx):
            raise RuntimeError("boom")

    dag = _dag([_st("st1")])
    ok, err = run_dag(state, dag, BoomExecutor(), Trace("t1"), parent_budget={})
    assert not ok
    assert "boom" in err
    assert state.subtask_results["st1"] == "FAILED"


# ------------------------------------------------------ 预算

def test_run_dag_budget_split_into_subtasks(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    dag = _dag([_st("st1"), _st("st2", deps=["st1"])])
    ex = _FakeExecutor()
    parent_budget = {
        "max_input_tokens": 100000, "max_output_tokens": 50000,
        "max_duration_ms": 600000, "max_sandbox_seconds": 60,
    }
    ok, err = run_dag(state, dag, ex, Trace("t1"), parent_budget=parent_budget)
    assert ok, err
    b1 = ex.calls[0].budget
    assert b1.max_input_tokens == 42500
    assert b1.max_output_tokens == 21250
    assert b1.max_duration_ms == 255000
    assert b1.max_sandbox_seconds == 25


def test_run_dag_insufficient_budget_returns_false(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    dag = _dag([_st("st1"), _st("st2", deps=["st1"])])
    ex = _FakeExecutor()
    ok, err = run_dag(
        state, dag, ex, Trace("t1"),
        parent_budget={"max_input_tokens": 1000, "max_output_tokens": 0,
                       "max_duration_ms": 0, "max_sandbox_seconds": 0},
    )
    assert not ok
    assert "budget" in err
    assert ex.calls == []       # 没有执行任何子任务


# ------------------------------------------------------ 参数校验

def test_run_dag_invalid_parent_workspace():
    s = AgentState("req", mode="existing", workspace_dir=None, persist=True)
    ok, err = run_dag(s, _dag([_st("st1")]), _FakeExecutor(), Trace("t1"), parent_budget={})
    assert not ok
    assert "workspace_dir" in err


def test_run_dag_empty_dag(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    ok, err = run_dag(state, _dag([]), _FakeExecutor(), Trace("t1"), parent_budget={})
    assert not ok
    assert "empty" in err


# ------------------------------------------------------ AgentState 新字段

def test_agent_state_subtask_fields_roundtrip():
    s = AgentState("r", mode="existing", workspace_dir="p/t1", persist=True)
    s.subtask_mode = True
    s.subtask_dag = {"subtasks": [{"id": "st1"}], "parent_acceptance": "ok", "reasoning": ""}
    s.subtask_results = {"st1": "SUCCESS"}
    s.subtask_task_ids = {"st1": "t1::st1"}
    s.parent_acceptance = "all good"
    s.decomposition_fallback_reason = ""

    d = s.to_dict()
    s2 = AgentState.from_dict(d)
    assert s2.subtask_mode is True
    assert s2.subtask_dag["subtasks"][0]["id"] == "st1"
    assert s2.subtask_results == {"st1": "SUCCESS"}
    assert s2.subtask_task_ids == {"st1": "t1::st1"}
    assert s2.parent_acceptance == "all good"
    assert s2.decomposition_fallback_reason == ""


def test_agent_state_old_checkpoint_no_subtask_fields():
    """旧 checkpoint 没有 subtask 字段 → 默认值，不报错。"""
    old = {
        "requirement": "r", "mode": "existing", "workspace_dir": "p/t1",
        "phase": "PLANNING", "attempt": 1, "max_attempts": 5,
    }
    s = AgentState.from_dict(old)
    assert s.subtask_mode is False
    assert s.subtask_dag is None
    assert s.subtask_results == {}
    assert s.subtask_task_ids == {}
    assert s.parent_acceptance == ""
    assert s.decomposition_fallback_reason == ""


def test_run_dag_aggregates_subtask_tokens_to_parent_trace(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    dag = _dag([_st("st1"), _st("st2", deps=["st1"])])
    ex = _FakeExecutor(tokens=(10, 20), duration_ms=123)
    tr = Trace("t1")

    ok, err = run_dag(state, dag, ex, tr, parent_budget={})
    assert ok, err

    # 父 trace total 汇总 2 个子任务
    assert tr.total_prompt_tokens == 20
    assert tr.total_completion_tokens == 40

    # 审计 span 存在，attributes 正确，且 span.duration_ms 保持 0（不污染 total_ms）
    names = [sp.name for sp in tr.spans]
    assert "Subtask_st1" in names and "Subtask_st2" in names
    sp1 = [sp for sp in tr.spans if sp.name == "Subtask_st1"][0]
    assert sp1.attributes["subtask_id"] == "st1"
    assert sp1.attributes["tokens_in"] == 10
    assert sp1.attributes["tokens_out"] == 20
    assert sp1.attributes["duration_ms"] == 123
    assert sp1.duration_ms == 0
    assert "tokens" not in sp1.attributes


def test_run_dag_failed_subtask_still_aggregates_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    state = _make_state(tmp_path)
    dag = _dag([_st("st1"), _st("st2", deps=["st1"])])
    ex = _FakeExecutor(fail_ids={"st2"}, tokens=(5, 7))
    tr = Trace("t1")

    ok, err = run_dag(state, dag, ex, tr, parent_budget={})
    assert not ok
    assert tr.total_prompt_tokens == 10
    assert tr.total_completion_tokens == 14