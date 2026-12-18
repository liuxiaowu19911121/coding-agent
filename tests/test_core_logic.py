import json

import pytest

import tasks
from tasks import (
    AgentState,
    _base_has_tests,
    _build_final_patch,
    _commit_state_to_base,
    _compute_affected_tests,
    _compute_files_hash,
    _detect_fixer_hallucination,
    _extract_error_signatures,
    _extract_pkg_name_from_req,
    _filter_error_log,
    _generate_unified_diff,
    _rollback_base_from_snapshot,
    _sig_to_str,
    _skeletonize,
    parse_multi_files,
)


def test_parse_multi_files_normalizes_and_skips_init():
    text = (
        "### FILE: ./src/a.py\n```python\nx = 1\n```\n\n"
        "### FILE: src/__init__.py\n```python\n\n```\n\n"
        "### FILE: /tests/test_a.py\n```python\ny = 2\n```\n"
    )
    files = parse_multi_files(text)
    assert files == {"src/a.py": "x = 1", "tests/test_a.py": "y = 2"}


def test_agent_state_dict_roundtrip():
    s = AgentState("req", mode="existing", workspace_dir="p/t1", persist=True)
    s.changed_files = {"src/a.py", "tests/test_a.py"}
    s.baseline_signatures = {"pytest|tests/test_old.py::test_old"}
    s.base_hash = "abc"
    s.committed = True
    s.baseline_tests_generated = True
    s.fixer_hallucination_count = 1

    d = s.to_dict()
    s2 = AgentState.from_dict(d)

    assert s2.mode == "existing"
    assert s2.persist is True
    assert s2.changed_files == {"src/a.py", "tests/test_a.py"}
    assert s2.baseline_signatures == {"pytest|tests/test_old.py::test_old"}
    assert s2.base_hash == "abc"
    assert s2.committed is True
    assert s2.baseline_tests_generated is True
    assert s2.fixer_hallucination_count == 1


def test_baseline_signatures_extract_and_filter():
    err = (
        'tests/test_old.py:12: error: Module "src.a" has no attribute "x"  [attr-defined]\n'
        'tests/test_new.py:3: error: Incompatible return value type  [return-value]\n'
        'FAILED tests/test_old.py::test_old - AssertionError: boom\n'
        'FAILED tests/test_new.py::test_new - AssertionError: boom2\n'
    )
    sigs = _extract_error_signatures(err)
    baseline = {_sig_to_str(("pytest", "tests/test_old.py::test_old"))}

    assert (
        "mypy",
        "tests/test_old.py",
        "attr-defined",
        'Module "src.a" has no attribute "x"',
    ) in sigs
    assert ("pytest", "tests/test_new.py::test_new") in sigs

    filtered = _filter_error_log(err, baseline)
    assert "FAILED tests/test_old.py::test_old" not in filtered
    assert "test_new" in filtered
    assert "test_old.py:12" in filtered


def test_fixer_hallucination_detects_rename_and_new_symbol():
    orig = {"src/x.py": "def foo():\n    return 1\n"}
    fixed = {
        "src/x.py": (
            "def _foo():\n    return 1\n\n"
            "def unexpected_new():\n    return 2\n"
        )
    }
    err = 'Module "src.x" has no attribute "foo"'
    susp = _detect_fixer_hallucination(orig, fixed, err)

    assert any("疑似改名" in s and "_foo" in s for s in susp)
    assert any("unexpected_new" in s for s in susp)


def test_fixer_hallucination_exempts_error_symbol():
    orig = {"src/x.py": "def foo():\n    return 1\n"}
    fixed = {
        "src/x.py": (
            "def foo():\n    return 1\n\n"
            "def missing_sym():\n    return 2\n"
        )
    }
    err = 'Module "src.x" has no attribute "missing_sym"'
    susp = _detect_fixer_hallucination(orig, fixed, err)
    assert susp == []


def test_compute_affected_tests_and_fallbacks():
    files = {
        "src/contracts.py": "class X: pass\n",
        "src/a.py": "from src.contracts import X\ndef f(): pass\n",
        "src/b.py": "from src.a import f\ndef g(): pass\n",
        "tests/test_a.py": "from src.a import f\n",
        "tests/test_b.py": "from src.b import g\n",
        "tests/test_contract.py": "from src.contracts import X\n",
    }
    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.files = files
    s.changed_files = {"src/a.py"}

    targets, reason = _compute_affected_tests(s)
    assert targets == ["tests/test_a.py", "tests/test_b.py"], reason

    s.changed_files = {"src/contracts.py"}
    targets, reason = _compute_affected_tests(s)
    assert targets is None and "global/config" in reason

    s.changed_files = {"tests/test_a.py"}
    targets, reason = _compute_affected_tests(s)
    assert targets == ["tests/test_a.py"]

    s2 = AgentState("r", mode="greenfield")
    assert _compute_affected_tests(s2)[0] is None


def test_diff_and_final_patch_new_file_header_and_trailing_newline():
    d = _generate_unified_diff("tests/test_new.py", None, "def test_x():\n    assert 1 == 1")
    assert d.startswith("--- /dev/null\n+++ b/tests/test_new.py\n")
    assert "(新增文件)" not in d

    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.original_files = {"src/a.py": "x = 1\n"}
    s.files = {
        "src/a.py": "x = 2\n",
        "tests/test_new.py": "def test_x():\n    pass\n",
    }
    patch = _build_final_patch(s)
    assert "--- a/src/a.py\n+++ b/src/a.py\n" in patch
    assert "--- /dev/null\n+++ b/tests/test_new.py\n" in patch
    assert patch.endswith("\n")


def test_commit_and_rollback_with_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "HOST_WORKSPACES_ROOT", str(tmp_path))

    base = tmp_path / "proj1" / "base"
    (base / "src").mkdir(parents=True)
    (base / "tests").mkdir(parents=True)
    (base / "src" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (base / "tests" / "test_a.py").write_text("from src.a import a\n", encoding="utf-8")

    state = AgentState("r", mode="existing", workspace_dir="proj1/task1", persist=True)
    base_files = tasks.load_base_files("proj1")
    state.files = dict(base_files)
    state.original_files = dict(base_files)
    state.base_hash = _compute_files_hash(base_files)

    state.files["src/a.py"] = "def a():\n    return 2\n"
    state.files["tests/test_new.py"] = "def test_new():\n    assert True\n"

    ok, msg = _commit_state_to_base(state, "task1")
    assert ok, msg

    manifest_path = tmp_path / "proj1" / ".snapshots" / "task1" / "_manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "tests/test_new.py" in manifest["added"]
    assert "src/a.py" in manifest["modified"]

    # 乐观锁冲突：旧 base_hash 再提交应失败
    state2 = AgentState("r2", mode="existing", workspace_dir="proj1/task2", persist=True)
    state2.files = dict(state.files)
    state2.base_hash = state.base_hash
    ok2, msg2 = _commit_state_to_base(state2, "task2")
    assert ok2 is False and "乐观锁冲突" in msg2

    # 回滚 task1
    ok_rb, msg_rb = _rollback_base_from_snapshot("proj1", "task1")
    assert ok_rb, msg_rb
    assert "return 1" in (base / "src" / "a.py").read_text(encoding="utf-8")
    assert not (base / "tests" / "test_new.py").exists()


def test_skeletonize_and_deps():
    code = (
        '"""doc"""\nimport os\n\n'
        "def f(x: int) -> int:\n    return x + 1\n\n"
        "class C:\n    def m(self):\n        return 42\n"
    )
    sk = _skeletonize(code)
    assert "import os" in sk
    assert "def f(x: int) -> int:" in sk
    assert "class C:" in sk
    assert "return x + 1" not in sk

    assert _extract_pkg_name_from_req("pytest>=7.0.0") == "pytest"
    assert _extract_pkg_name_from_req("requests[security]>=2.0") == "requests"
    assert (
        _extract_pkg_name_from_req('typing-extensions>=4.0; python_version >= "3.8"')
        == "typing-extensions"
    )
    assert _extract_pkg_name_from_req("# comment") is None
    assert _extract_pkg_name_from_req("-r other.txt") is None


def test_base_has_tests():
    assert not _base_has_tests({"tests/__init__.py": ""})
    assert _base_has_tests({"tests/test_a.py": ""})
    assert _base_has_tests({"tests/a_test.py": ""})
