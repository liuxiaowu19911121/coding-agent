# tests/test_step9b.py
import os

import pytest

from security import (
    PathTraversalError,
    chmod_world_writable_safe,
    safe_join_under,
    validate_relative_paths,
    validate_workspace_dir,
)


# ---------------------------------------------------- validate_workspace_dir
def test_validate_workspace_dir_normal():
    assert validate_workspace_dir("proj/sess") == ("proj", "sess")
    assert validate_workspace_dir("/proj/sess/") == ("proj", "sess")


@pytest.mark.parametrize("bad", [
    "", None,
    "proj", "proj/sess/extra",
    "/a/b/c",
    "../x", "proj/..", "proj/.",
    "proj/../etc", "proj/..",
    "proj\\sess",
    "proj/sess\x00",
    "..", ".",
])
def test_validate_workspace_dir_rejects(bad):
    with pytest.raises((PathTraversalError, TypeError)):
        validate_workspace_dir(bad)


# --------------------------------------------------------------- safe_join_under
def test_safe_join_under_normal(tmp_path):
    root = str(tmp_path / "root")
    os.makedirs(root)
    assert safe_join_under(root, "src/a.py") == os.path.join(root, "src/a.py")


@pytest.mark.parametrize("bad", [
    "",
    "/etc/passwd",
    "../escape.py",
    "a/../../escape.py",
    "src/../../etc/passwd",
    "a\x00b",
])
def test_safe_join_under_rejects(tmp_path, bad):
    root = str(tmp_path / "root")
    os.makedirs(root)
    with pytest.raises(PathTraversalError):
        safe_join_under(root, bad)


def test_safe_join_under_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (root / "evil").symlink_to(outside)
    with pytest.raises(PathTraversalError):
        safe_join_under(str(root), "evil/secret.txt")


# -------------------------------------------------------- validate_relative_paths
def test_validate_relative_paths_normal():
    validate_relative_paths({"src/a.py": "x", "tests/test_a.py": "y"})


@pytest.mark.parametrize("bad", [
    {"../evil.py": "x"},
    {"/etc/passwd": "x"},
    {"src/../../etc/x": "x"},
    {"": "x"},
    {"a\x00b": "x"},
])
def test_validate_relative_paths_rejects(bad):
    with pytest.raises(PathTraversalError):
        validate_relative_paths(bad)


# ---------------------------------------------------- chmod_world_writable_safe
def test_chmod_world_writable_skips_symlink(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("x")
    outside_orig_mode = outside.stat().st_mode & 0o777

    (root / "link.py").symlink_to(outside)
    (root / "real.py").write_text("y")

    chmod_world_writable_safe(str(root))

    # outside 权限不能被改
    assert (outside.stat().st_mode & 0o777) == outside_orig_mode
    # real.py 改成 666
    assert (root / "real.py").stat().st_mode & 0o777 == 0o666


# ------------------------------------------------------ executor 内部工具
def test_decode_and_truncate():
    from executor import _decode_and_truncate

    assert _decode_and_truncate(b"hello", max_chars=100) == "hello"

    big = b"a" * 10000
    out = _decode_and_truncate(big, max_chars=100)
    assert "输出被截断" in out
    assert len(out) < 1000


def test_exec_with_timeout_wrapping():
    from executor import _exec_with_timeout

    class _FakeRes:
        exit_code = 0
        output = b"ok"

    class _FakeContainer:
        def __init__(self):
            self.last_cmd = None

        def exec_run(self, cmd, **kwargs):
            self.last_cmd = cmd
            return _FakeRes()

    c = _FakeContainer()
    code, out = _exec_with_timeout(c, "echo hi", timeout_sec=30)
    assert code == 0
    assert out == "ok"

    # 🌟 9b-fix: argv list 形式（绕开 docker-py shlex.split 歧义）
    assert isinstance(c.last_cmd, list)
    assert c.last_cmd[:6] == ["timeout", "-k", "5", "30", "sh", "-c"]
    assert c.last_cmd[6] == "echo hi"


def test_exec_with_timeout_124_marker():
    from executor import _exec_with_timeout

    class _FakeRes:
        exit_code = 124
        output = b"partial"

    class _FakeContainer:
        def exec_run(self, cmd, **kwargs):
            return _FakeRes()

    code, out = _exec_with_timeout(_FakeContainer(), "sleep 999", timeout_sec=1)
    assert code == 124
    assert "命令超时" in out