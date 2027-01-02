# tests/test_stage3_trajectory_day2.py
import pytest

from executors.base import ExecResult, TaskContext
from runtime import handlers as H
from runtime.state import AgentState
from runtime.subtask_runner import run_dag
from tracer import Trace


def _state_with_file():
    s = AgentState("给项目加 foo 能力", mode="existing",
                   workspace_dir="proj1/parent_t1", persist=True)
    s.files = {
        "src/a.py": "def f():\n    return 1\n",
        "tests/test_a.py": "from src.a import f\n\ndef test_f():\n    assert f() == 1\n",
    }
    s.original_files = dict(s.files)
    s.changed_files = {"src/a.py"}
    s.requirements = ["pytest"]
    s.error_log = 'tests/test_a.py:3: error: boom\nFAILED tests/test_a.py::test_f - AssertionError\n'
    return s


def _make_base(tmp_path):
    base = tmp_path / "proj1" / "base"
    (base / "src").mkdir(parents=True)
    (base / "tests").mkdir(parents=True)
    (base / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (base / "tests" / "test_a.py").write_text(
        "from src.a import f\n\ndef test_f():\n    assert f() == 1\n", encoding="utf-8"
    )
    return base


# ------------------------------------------------------ agents prompt 注入

def test_fixer_code_prepends_trajectory(monkeypatch):
    import agents.fixer as F
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return ""

    monkeypatch.setattr(F, "call_llm", fake_call_llm)
    s = _state_with_file()
    F.fix_code(s, Trace("t"), "err", "- src/a.py", "sliced", trajectory_text="历史尝试 #1")
    assert "历史修复轨迹摘要" in captured["user"]
    assert "历史尝试 #1" in captured["user"]
    assert "报错信息" in captured["user"]


def test_fixer_test_prepends_trajectory(monkeypatch):
    import agents.fixer as F
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return ""

    monkeypatch.setattr(F, "call_llm", fake_call_llm)
    s = _state_with_file()
    F.fix_test(s, Trace("t"), "err", "- src/a.py", "sliced", trajectory_text="历史尝试 #2")
    assert "历史尝试 #2" in captured["user"]


def test_reviewer_prepends_trajectory(monkeypatch):
    import agents.reviewer as R
    captured = {}

    def fake_call_llm(system, user, trace, span, **kw):
        captured["user"] = user
        return "---REVIEW_PASS---"

    monkeypatch.setattr(R, "call_llm", fake_call_llm)
    s = _state_with_file()
    out = R.review_greenfield(s, Trace("t"), trajectory_text="历史尝试 #3")
    assert "历史尝试 #3" in captured["user"]
    assert "---REVIEW_PASS---" in out


# ------------------------------------------------------ handle_fixing

def _mock_fixers(monkeypatch):
    captured = []

    def fake_fix_code(state, trace, err, tree, sliced, trajectory_text="", context_text=""):
        captured.append(("code", trajectory_text))
        return ""

    def fake_fix_test(state, trace, err, tree, sliced, trajectory_text="", context_text=""):
        captured.append(("test", trajectory_text))
        return ""

    monkeypatch.setattr(H, "fix_code", fake_fix_code)
    monkeypatch.setattr(H, "fix_test", fake_fix_test)
    return captured


def test_handle_fixing_disabled_records_summary_without_inject(monkeypatch):
    monkeypatch.setattr(H, "is_trajectory_compression_enabled", lambda: False)
    captured = _mock_fixers(monkeypatch)

    s = _state_with_file()
    tr = Trace("t")
    H.handle_fixing(s, tr)

    assert len(s.attempt_summaries) == 1
    assert s.attempt_summaries[0]["attempt"] == 1
    assert s.attempt_summaries[0]["same_error"] is False
    assert len(s.recent_error_logs) == 1
    # 关闭开关时，trajectory_text 应为空
    assert captured and all(t == "" for _, t in captured)
    assert s.phase == "EVALUATING"
    assert s.attempt == 2


def test_handle_fixing_enabled_injects_previous_summaries(monkeypatch):
    monkeypatch.setattr(H, "is_trajectory_compression_enabled", lambda: True)
    captured = _mock_fixers(monkeypatch)

    s = _state_with_file()
    s.attempt_summaries = [{
        "attempt": 0,
        "error_signatures": ["pytest|tests/test_old.py::test_old"],
        "error_hash": "oldhash",
        "changed_files": ["src/old.py"],
        "fixer_files": ["src/old.py"],
        "result": "FAILED",
        "same_error": False,
        "tokens_in": 10,
        "tokens_out": 20,
    }]
    s.recent_error_logs = ["old error log"]

    tr = Trace("t")
    H.handle_fixing(s, tr)

    assert len(s.attempt_summaries) == 2
    assert captured
    # 至少 Fixer_Code 收到非空 trajectory（包含历史摘要/任务目标）
    assert any(t and ("历史尝试摘要" in t or "任务目标" in t) for _, t in captured)


# ------------------------------------------------------ subtask summaries

class _FakeExecutorWithMeta:
    def run(self, ctx: TaskContext) -> ExecResult:
        st_id = ctx.task_id.rsplit("::", 1)[-1]
        return ExecResult(
            status="SUCCESS",
            tokens_in=5,
            tokens_out=7,
            duration_ms=10,
            metadata={
                "attempt_summaries_count": 1,
                "attempt_summaries_tail": [{"attempt": 1, "result": "SUCCESS"}],
            },
        )


def test_subtask_runner_records_subtask_summaries(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.repo_tools.HOST_WORKSPACES_ROOT", str(tmp_path))
    base = _make_base(tmp_path)
    s = AgentState("parent req", mode="existing",
                   workspace_dir="proj1/t1", persist=True)
    dag = {
        "subtasks": [
            {"id": "st1", "description": "d1", "depends_on": [],
             "target_files": ["src/a.py"], "acceptance": "ok"},
        ],
        "parent_acceptance": "ok",
        "reasoning": "t",
    }
    ok, err = run_dag(s, dag, _FakeExecutorWithMeta(), Trace("t1"), parent_budget={})
    assert ok, err
    assert s.subtask_summaries["st1"]["status"] == "SUCCESS"
    assert s.subtask_summaries["st1"]["attempt_summaries_count"] == 1
    assert s.subtask_summaries["st1"]["attempt_summaries_tail"][0]["result"] == "SUCCESS"


def test_agent_state_recent_error_logs_and_subtask_summaries_roundtrip():
    s = AgentState("r", mode="existing", workspace_dir="p/t1", persist=True)
    s.recent_error_logs = ["e1", "e2"]
    s.subtask_summaries = {"st1": {"status": "SUCCESS", "attempt_summaries_count": 1}}
    d = s.to_dict()
    s2 = AgentState.from_dict(d)
    assert s2.recent_error_logs == ["e1", "e2"]
    assert s2.subtask_summaries["st1"]["status"] == "SUCCESS"