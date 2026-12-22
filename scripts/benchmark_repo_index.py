#!/usr/bin/env python3
"""对比带/不带 RepoIndex 时 _compute_affected_tests 的耗时。"""
import os
import tempfile
import time

from file_store import LazyFileStore
from repo_index import RepoIndex
from tasks import AgentState, _compute_affected_tests


def build_mock_repo(tmp, n_pkgs=20, files_per_pkg=50):
    # 1000 文件
    for p in range(n_pkgs):
        d = os.path.join(tmp, "src", f"pkg{p}")
        os.makedirs(d, exist_ok=True)
        for i in range(files_per_pkg):
            with open(os.path.join(d, f"mod{i}.py"), "w") as f:
                if i == 0:
                    f.write("def helper():\n    return 1\n")
                else:
                    f.write(f"from src.pkg{p}.mod0 import helper\n\ndef f{i}():\n    return helper()\n")
    td = os.path.join(tmp, "tests")
    os.makedirs(td, exist_ok=True)
    for p in range(5):
        with open(os.path.join(td, f"test_pkg{p}.py"), "w") as f:
            f.write(f"from src.pkg{p}.mod1 import f1\n\ndef test_x():\n    assert f1() == 1\n")


def main():
    tmp = tempfile.mkdtemp(prefix="repo_idx_bench_")
    try:
        build_mock_repo(tmp)
        store = LazyFileStore(tmp)

        # 不带索引
        s1 = AgentState("r", mode="existing", workspace_dir="p/t")
        s1.files = store
        s1.changed_files = {"src/pkg0/mod0.py"}
        t0 = time.time()
        _compute_affected_tests(s1)
        print(f"without index: {(time.time() - t0) * 1000:.1f} ms")

        # 带索引（索引构建一次）
        t0 = time.time()
        idx = RepoIndex.build_from_files(store)
        print(f"build RepoIndex: {(time.time() - t0) * 1000:.1f} ms")

        s2 = AgentState("r", mode="existing", workspace_dir="p/t")
        s2.files = store
        s2.repo_index = idx
        s2.changed_files = {"src/pkg0/mod0.py"}
        t0 = time.time()
        _compute_affected_tests(s2)
        print(f"with index: {(time.time() - t0) * 1000:.1f} ms")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()