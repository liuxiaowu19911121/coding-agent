# tests/test_stage3_trajectory.py
import os

from runtime.state import AgentState
from runtime.trajectory_compressor import (
    compress_trajectory,
    is_trajectory_compression_enabled,
    summarize_attempt,
)


def test_trajectory_switch_default_off(monkeypatch):
    monkeypatch.delenv("ENABLE_TRAJECTORY_COMPRESSION", raising=False)
    assert is_trajectory_compression_enabled() is False
    monkeypatch.setenv("ENABLE_TRAJECTORY_COMPRESSION", "true")
    assert is_trajectory_compression_enabled() is True


def test_agent_state_attempt_summaries_roundtrip():
    s = AgentState("r", mode="existing", workspace_dir="p/t1", persist=True)
    s.attempt_summaries.append({
        "attempt": 1,
        "error_signatures": ["pytest|tests/test_a.py::test_a"],
        "error_hash": "abc",
        "changed_files": ["src/a.py"],
        "fixer_files": ["src/a.py"],
        "result": "FAILED",
        "same_error": False,
        "tokens_in": 10,
        "tokens_out": 20,
    })
    d = s.to_dict()
    s2 = AgentState.from_dict(d)
    assert len(s2.attempt_summaries) == 1
    assert s2.attempt_summaries[0]["result"] == "FAILED"


def test_summarize_attempt_extracts_error_signatures():
    err = (
        'tests/test_old.py:12: error: Module "src.a" has no attribute "x"  [attr-defined]\n'
        'FAILED tests/test_new.py::test_new - AssertionError: boom\n'
    )
    summ = summarize_attempt(
        attempt=2,
        error_log=err,
        changed_files=["src/a.py", "tests/test_new.py"],
        result="FAILED",
        same_error=True,
        tokens_in=100,
        tokens_out=200,
        fixer_files=["src/a.py"],
    )
    assert summ["attempt"] == 2
    assert "pytest|tests/test_new.py::test_new" in summ["error_signatures"]
    assert any(s.startswith("mypy|tests/test_old.py|attr-defined") for s in summ["error_signatures"])
    assert summ["same_error"] is True
    assert summ["tokens_in"] == 100 and summ["tokens_out"] == 200
    assert summ["fixer_files"] == ["src/a.py"]


def test_compress_trajectory_keeps_goal_summaries_and_recent_errors():
    summaries = [
        summarize_attempt(1, "FAILED tests/test_a.py::test_a - boom",
                          changed_files=["src/a.py"], result="FAILED", same_error=False),
        summarize_attempt(2, "FAILED tests/test_b.py::test_b - boom2",
                          changed_files=["src/b.py"], result="FAILED", same_error=False),
    ]
    text = compress_trajectory(
        "给项目加 foo 能力",
        summaries,
        recent_error_logs=["最近一轮原始错误 E1", "最近一轮原始错误 E2", "最近一轮原始错误 E3"],
        recent_n=2,
        max_chars=3000,
    )
    assert "【任务目标】" in text
    assert "给项目加 foo 能力" in text
    assert "【历史尝试摘要（折叠）】" in text
    assert "#1" in text and "#2" in text
    assert "最近一轮原始错误 E1" not in text   # recent_n=2 只保留最后两条
    assert "最近一轮原始错误 E2" in text
    assert "最近一轮原始错误 E3" in text
    assert "【未决关键签名】" in text


def test_compress_trajectory_empty_and_truncate():
    assert compress_trajectory("", [], []) == ""
    long_text = compress_trajectory(
        "x" * 5000, [], recent_error_logs=["y" * 5000], max_chars=200
    )
    assert len(long_text) <= 260
    assert "trajectory truncated" in long_text