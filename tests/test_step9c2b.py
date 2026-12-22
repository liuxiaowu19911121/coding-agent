# tests/test_step9c2b.py
import json

import pytest

from file_store import LazyFileStore
from repo_index import RepoIndex
from repo_mapper import RepoMapper
from tasks import AgentState, _compute_affected_tests


def _make_files():
    return {
        "src/a.py": "def foo():\n    return 1\n",
        "src/b.py": (
            "from src.a import foo\n\n"
            "def bar():\n"
            "    return foo()\n"
        ),
        "tests/test_b.py": (
            "from src.b import bar\n\n"
            "def test_b():\n"
            "    assert bar() == 1\n"
        ),
    }


def _make_base(tmp_path, files):
    root = tmp_path / "base"
    for rel, content in files.items():
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    return str(root)


def test_repo_index_build_symbols_calls_deps():
    files = _make_files()
    idx = RepoIndex.build_from_files(files)

    assert idx.file_to_module["src/a.py"] == "src.a"
    assert idx.module_to_file["src.a"] == "src/a.py"
    assert "foo" in idx.module_symbols["src.a"]
    assert "bar" in idx.module_symbols["src.b"]

    assert "src/b.py" in idx.reverse_callers["foo"]
    assert "src/b.py" in idx.reverse_callers["src.a.foo"]
    assert "tests/test_b.py" in idx.reverse_callers["bar"]
    assert "tests/test_b.py" in idx.reverse_callers["src.b.bar"]

    assert "src/a.py" in idx.file_deps["src/b.py"]
    assert "src/b.py" in idx.file_deps["tests/test_b.py"]


def test_repo_index_incremental_update():
    files = _make_files()
    idx = RepoIndex.build_from_files(files)

    # 初始 src/b.py 依赖 src/a.py（from src.a import foo）
    assert "src/a.py" in idx.file_deps["src/b.py"]

    # 修改 src/a.py：foo → foo2
    idx.update_file("src/a.py", "def foo2():\n    return 2\n")
    assert "foo2" in idx.module_symbols["src.a"]
    assert "foo" not in idx.module_symbols["src.a"]

    # 修改 src/b.py：去掉 import 和 foo 调用 → 依赖被清空（update_file 完整替换贡献）
    idx.update_file("src/b.py", "def bar():\n    return 42\n")
    assert "src/b.py" not in idx.reverse_callers.get("foo2", set())
    assert idx.file_deps["src/b.py"] == set()   # 🌟 新内容无 import，依赖清空

    # 删除文件：模块本身要从索引里消失
    idx.delete_file("src/b.py")
    assert "src/b.py" not in idx.file_to_module
    assert "src.b" not in idx.module_symbols   # 🌟 强断言：模块名消失


def test_repo_index_serialization_roundtrip():
    files = _make_files()
    idx = RepoIndex.build_from_files(files)
    d = idx.to_dict()

    # 序列化里不包含源码
    s = json.dumps(d)
    assert "return foo()" not in s

    idx2 = RepoIndex.from_dict(d)
    assert idx2.file_to_module == idx.file_to_module
    assert set(idx2.module_symbols["src.a"]) == {"foo"}
    assert idx2.reverse_callers == idx.reverse_callers
    assert idx2.file_deps == idx.file_deps


def test_repo_mapper_with_index_matches_without():
    files = _make_files()
    idx = RepoIndex.build_from_files(files)

    m1 = RepoMapper(files)
    m2 = RepoMapper(files, repo_index=idx)

    assert set(m1.module_symbols.keys()) == set(m2.module_symbols.keys())
    for mod in m1.module_symbols:
        assert set(m1.module_symbols[mod].keys()) == set(m2.module_symbols[mod].keys())

    # 正/反向调用解析结果一致
    assert m1.get_impact_files("foo") == m2.get_impact_files("foo")
    r1 = m1.resolve_symbol("src/b.py", "foo")
    r2 = m2.resolve_symbol("src/b.py", "foo")
    assert (r1[0] if r1 else None) == (r2[0] if r2 else None)


def test_compute_affected_tests_index_equivalence(tmp_path):
    # 🌟 加无关的 src/c.py + tests/test_other.py，避免 "all tests affected" 回退
    files = {
        "src/a.py": "def foo():\n    return 1\n",
        "src/b.py": (
            "from src.a import foo\n\n"
            "def bar():\n"
            "    return foo()\n"
        ),
        "src/c.py": "def unrelated():\n    return 99\n",
        "tests/test_b.py": (
            "from src.b import bar\n\n"
            "def test_b():\n"
            "    assert bar() == 1\n"
        ),
        "tests/test_other.py": (
            "from src.c import unrelated\n\n"
            "def test_other():\n"
            "    assert unrelated() == 99\n"
        ),
    }
    base = _make_base(tmp_path, files)

    s1 = AgentState("r", mode="existing", workspace_dir="p/t")
    s1.files = dict(files)
    s1.changed_files = {"src/a.py"}

    s2 = AgentState("r", mode="existing", workspace_dir="p/t")
    s2.files = LazyFileStore(base)
    s2.repo_index = RepoIndex.build_from_files(s2.files)
    s2.changed_files = {"src/a.py"}

    t1, r1 = _compute_affected_tests(s1)
    t2, r2 = _compute_affected_tests(s2)
    assert t1 == t2
    assert r1 == r2
    assert t2 == ["tests/test_b.py"]     # 只受影响 1/2，不回退


def test_agent_state_repo_index_roundtrip():
    files = _make_files()
    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.repo_index = RepoIndex.build_from_files(files)

    d = s.to_dict()
    assert d["repo_index"] is not None

    s2 = AgentState.from_dict(d)
    assert isinstance(s2.repo_index, RepoIndex)
    assert s2.repo_index.file_to_module == s.repo_index.file_to_module