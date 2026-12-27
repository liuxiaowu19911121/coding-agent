# tests/test_stage2_dag.py
from tools.dag import (
    Subtask,
    SubtaskDAG,
    split_budget,
    topo_sort,
    validate_dag,
)


def _dag(*subtasks, **kw):
    return {
        "subtasks": list(subtasks),
        "parent_acceptance": kw.get("parent_acceptance", "all good"),
        "reasoning": kw.get("reasoning", ""),
    }


def _st(sid, desc="do something", deps=None, tfs=None, acc="ok"):
    return {
        "id": sid,
        "description": desc,
        "depends_on": deps or [],
        "target_files": tfs or [f"src/{sid}.py"],
        "acceptance": acc,
    }


def test_validate_ok_chain_share_file():
    d = _dag(
        _st("st1", tfs=["src/a.py"]),
        _st("st2", deps=["st1"], tfs=["src/a.py"]),
    )
    ok, reason = validate_dag(d)
    assert ok, reason


def test_validate_rejects_empty_as_no_split():
    ok, reason = validate_dag(_dag())
    assert not ok and reason == "no_split"


def test_validate_rejects_too_many():
    subs = [_st(f"st{i}", tfs=[f"src/f{i}.py"]) for i in range(1, 7)]
    ok, reason = validate_dag(_dag(*subs))
    assert not ok and "too many" in reason


def test_validate_rejects_duplicate_id():
    ok, reason = validate_dag(_dag(_st("st1", tfs=["src/a.py"]), _st("st1", tfs=["src/b.py"])))
    assert not ok and "duplicate" in reason


def test_validate_rejects_unknown_dep():
    ok, reason = validate_dag(_dag(_st("st1", deps=["st9"])))
    assert not ok and "unknown" in reason


def test_validate_rejects_self_dep():
    ok, reason = validate_dag(_dag(_st("st1", deps=["st1"])))
    assert not ok and "itself" in reason


def test_validate_rejects_cycle():
    ok, reason = validate_dag(_dag(_st("st1", deps=["st2"]), _st("st2", deps=["st1"])))
    assert not ok and "cycle" in reason


def test_validate_rejects_contracts_target():
    ok, reason = validate_dag(_dag(_st("st1", tfs=["src/contracts.py"])))
    assert not ok and "contracts" in reason


def test_validate_rejects_traversal():
    ok, reason = validate_dag(_dag(_st("st1", tfs=["src/../etc/passwd.py"])))
    assert not ok


def test_validate_rejects_non_src_tests():
    ok, reason = validate_dag(_dag(_st("st1", tfs=["other/a.py"])))
    assert not ok and "src/ or tests/" in reason


def test_validate_rejects_undirected_target_conflict():
    ok, reason = validate_dag(_dag(
        _st("st1", tfs=["src/shared.py"]),
        _st("st2", tfs=["src/shared.py"]),
    ))
    assert not ok and "share" in reason


def test_validate_allows_transitive_dependency_share():
    d = _dag(
        _st("st1", tfs=["src/a.py"]),
        _st("st2", deps=["st1"], tfs=["src/b.py"]),
        _st("st3", deps=["st2"], tfs=["src/a.py"]),
    )
    ok, reason = validate_dag(d)
    assert ok, reason


def test_topo_sort_linear():
    d = _dag(_st("st3", deps=["st2"]), _st("st2", deps=["st1"]), _st("st1"))
    assert topo_sort(d) == ["st1", "st2", "st3"]


def test_topo_sort_diamond():
    d = _dag(
        _st("st1"),
        _st("st2", deps=["st1"]),
        _st("st3", deps=["st1"]),
        _st("st4", deps=["st2", "st3"]),
    )
    order = topo_sort(d)
    assert order[0] == "st1" and order[-1] == "st4"
    assert set(order[1:3]) == {"st2", "st3"}


def test_topo_sort_cycle_returns_none():
    d = _dag(_st("st1", deps=["st2"]), _st("st2", deps=["st1"]))
    assert topo_sort(d) is None


def test_split_budget_unlimited():
    pb = {"max_input_tokens": 0, "max_output_tokens": 0,
          "max_duration_ms": 0, "max_sandbox_seconds": 0}
    out = split_budget(pb, ["st1", "st2"])
    assert out is not None
    assert out["st1"]["max_input_tokens"] == 0
    assert out["st2"]["max_sandbox_seconds"] == 0


def test_split_budget_basic():
    pb = {"max_input_tokens": 100000, "max_output_tokens": 50000,
          "max_duration_ms": 600000, "max_sandbox_seconds": 60}
    out = split_budget(pb, ["st1", "st2"])
    assert out is not None
    assert out["st1"]["max_input_tokens"] == 42500
    assert out["st2"]["max_output_tokens"] == 21250
    assert out["st1"]["max_duration_ms"] == 255000
    assert out["st1"]["max_sandbox_seconds"] == 25


def test_split_budget_insufficient():
    pb = {"max_input_tokens": 1000, "max_output_tokens": 0,
          "max_duration_ms": 0, "max_sandbox_seconds": 0}
    assert split_budget(pb, ["st1", "st2"]) is None


def test_subtask_roundtrip():
    s = Subtask(id="st1", description="d", depends_on=["st0"],
                target_files=["src/a.py"], acceptance="acc",
                budget={"max_input_tokens": 100})
    s2 = Subtask.from_dict(s.to_dict())
    assert s2.id == "st1"
    assert s2.depends_on == ["st0"]
    assert s2.budget["max_input_tokens"] == 100


def test_dag_roundtrip():
    d = _dag(_st("st1"), _st("st2", deps=["st1"], tfs=["src/a.py"]))
    dag = SubtaskDAG.from_dict(d)
    out = dag.to_dict()
    assert len(out["subtasks"]) == 2
    assert out["subtasks"][1]["depends_on"] == ["st1"]