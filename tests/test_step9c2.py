# tests/test_step9c2.py
import json
import os

import pytest

from file_store import LazyFileStore
from tasks import (
    AgentState,
    _build_final_patch,
    _compute_files_hash,
    _stitch_and_apply,
)


def _make_base(tmp_path, files: dict[str, str]):
    root = tmp_path / "base"
    for rel, content in files.items():
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    return str(root)


def test_lazy_store_basic_read_write(tmp_path):
    base = _make_base(tmp_path, {
        "src/a.py": "x = 1\n",
        "src/b.py": "y = 2\n",
    })
    store = LazyFileStore(base)

    assert len(store) == 2
    assert "src/a.py" in store
    assert store["src/a.py"] == "x = 1\n"
    assert store["src/b.py"] == "y = 2\n"
    assert sorted(store.keys()) == ["src/a.py", "src/b.py"]

    # 写 → overlay
    store["src/a.py"] = "x = 99\n"
    assert store["src/a.py"] == "x = 99\n"
    assert len(store._overlay) == 1

    # 新增
    store["src/c.py"] = "z = 3\n"
    assert "src/c.py" in store
    assert len(store) == 3

    # 删除
    del store["src/b.py"]
    assert "src/b.py" not in store
    assert len(store) == 2


def test_lazy_store_persist_roundtrip(tmp_path):
    base = _make_base(tmp_path, {"src/a.py": "x = 1\n"})
    store = LazyFileStore(base)
    store["src/a.py"] = "x = 99\n"
    store["src/new.py"] = "n = 1\n"

    persist = store.to_persist_dict()
    assert "base_index" in persist and "overlay" in persist
    # persist 里不存 base 文件内容
    assert persist["base_dir"] == base
    assert "x = 1" not in json.dumps(persist)
    # overlay 里存了修改后的内容
    assert persist["overlay"]["src/a.py"] == "x = 99\n"

    store2 = LazyFileStore.from_persist_dict(persist)
    assert store2["src/a.py"] == "x = 99\n"
    assert store2["src/new.py"] == "n = 1\n"


def test_agent_state_lazy_dict_roundtrip(tmp_path):
    base = _make_base(tmp_path, {"src/a.py": "x = 1\n"})
    store = LazyFileStore(base)

    s = AgentState("req", mode="existing", workspace_dir="p/t1", persist=False)
    s.files = store
    s.original_files = LazyFileStore(base)
    s.changed_files = {"src/a.py"}
    store["src/a.py"] = "x = 2\n"

    d = s.to_dict()
    # 序列化后 files 是 None（不持久化内容）
    assert d["files_kind"] == "lazy"
    assert d["files"] is None
    assert d["files_persist"]["overlay"]["src/a.py"] == "x = 2\n"

    # 反序列化后 files 是 LazyFileStore，读路径恢复
    s2 = AgentState.from_dict(d)
    assert isinstance(s2.files, LazyFileStore)
    assert s2.files["src/a.py"] == "x = 2\n"


def test_compute_files_hash_dict_vs_lazy_equal(tmp_path):
    base = _make_base(tmp_path, {
        "src/a.py": "x = 1\n",
        "src/b.py": "y = 2\n",
    })
    dict_files = {
        "src/a.py": "x = 1\n",
        "src/b.py": "y = 2\n",
    }
    store = LazyFileStore(base)

    assert _compute_files_hash(dict_files) == _compute_files_hash(store)


def test_build_final_patch_lazy(tmp_path):
    base = _make_base(tmp_path, {
        "src/a.py": "x = 1\n",
        "src/b.py": "y = 2\n",
    })
    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.original_files = LazyFileStore(base)
    s.files = LazyFileStore(base)
    s.files["src/a.py"] = "x = 2\n"
    s.files["src/new.py"] = "n = 3\n"

    patch = _build_final_patch(s)
    assert "--- a/src/a.py\n+++ b/src/a.py\n" in patch
    assert "--- /dev/null\n+++ b/src/new.py\n" in patch
    # src/b.py 没改，不出现在 patch
    assert "src/b.py" not in patch


def test_stitch_and_apply_lazy(tmp_path):
    base = _make_base(tmp_path, {
        "src/a.py": "def old():\n    return 1\n",
    })
    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.files = LazyFileStore(base)

    _stitch_and_apply(s, {
        "src/a.py": "def old():\n    return 2\n\n\ndef new():\n    return 3\n",
    })

    # 类型保持 LazyFileStore
    assert isinstance(s.files, LazyFileStore)
    assert "return 2" in s.files["src/a.py"]
    assert "def new" in s.files["src/a.py"]


def test_stitch_and_apply_returns_state_files(tmp_path):
    """契约测试：_stitch_and_apply 必须返回 state.files，
    防止调用方误写 `state.files = _stitch_and_apply(...)` 时置 None。"""
    base = _make_base(tmp_path, {"src/a.py": "x = 1\n"})
    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.files = LazyFileStore(base)

    # 调用形式 1：不赋值（原地修改）
    ret1 = _stitch_and_apply(s, {"src/a.py": "x = 2\n"})
    assert ret1 is s.files
    assert isinstance(s.files, LazyFileStore)
    assert "x = 2" in s.files["src/a.py"]

    # 调用形式 2：赋值形式（防误用）
    s.files = _stitch_and_apply(s, {"src/a.py": "x = 3\n"})
    assert isinstance(s.files, LazyFileStore)
    assert "x = 3" in s.files["src/a.py"]

    # 空 new_files 也要返回 state.files（不能是 None）
    ret2 = _stitch_and_apply(s, {})
    assert ret2 is s.files

    # dict 模式也兼容
    s2 = AgentState("r", mode="greenfield")
    s2.files = {"src/x.py": "def f():\n    return 1\n"}
    ret3 = _stitch_and_apply(s2, {"src/x.py": "def f():\n    return 2\n"})
    assert ret3 is s2.files
    assert "return 2" in s2.files["src/x.py"]