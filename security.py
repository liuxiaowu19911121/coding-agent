# security.py
"""Host 侧路径安全与沙箱辅助工具。

零信任原则：所有 host 侧写入路径都必须经过这里校验，
确保 realpath 落在允许的根目录内，防止路径穿越 / symlink 越界。
"""
import os


class PathTraversalError(RuntimeError):
    """检测到路径穿越 / symlink 越界尝试。"""


def is_within_root(target_real: str, root_real: str) -> bool:
    try:
        return os.path.commonpath([target_real, root_real]) == root_real
    except ValueError:
        return False


def validate_workspace_dir(workspace_dir: str) -> tuple[str, str]:
    """校验 workspace_dir 形如 'project_id/session_id'，拒绝路径穿越。"""
    if not workspace_dir or not isinstance(workspace_dir, str):
        raise PathTraversalError(f"非法 workspace_dir: {workspace_dir!r}")
    stripped = workspace_dir.strip("/")
    parts = stripped.split("/")
    if len(parts) != 2:
        raise PathTraversalError(
            f"workspace_dir 必须形如 'project_id/session_id'，收到: {workspace_dir!r}"
        )
    project_id, session_id = parts
    for p in (project_id, session_id):
        if not p or p in (".", "..") or "\\" in p or "\x00" in p:
            raise PathTraversalError(
                f"workspace_dir 含非法段 {p!r}: {workspace_dir!r}"
            )
    return project_id, session_id


def safe_join_under(root: str, rel_path: str) -> str:
    """把 rel_path 安全地拼到 root 下。

    拒绝：绝对路径、'..' 路径穿越、含 null 字节、symlink 逃出 root。
    返回逻辑路径（不解析 symlink），但保证 realpath 在 root 内。
    """
    if not rel_path or "\x00" in rel_path:
        raise PathTraversalError(f"非法路径: {rel_path!r}")
    if os.path.isabs(rel_path):
        raise PathTraversalError(f"拒绝绝对路径: {rel_path!r}")

    root_real = os.path.realpath(root)
    rel_norm = os.path.normpath(rel_path)
    if rel_norm == ".." or rel_norm.startswith(".." + os.sep):
        raise PathTraversalError(f"拒绝路径穿越: {rel_path!r}")

    candidate = os.path.join(root, rel_norm)
    candidate_real = os.path.realpath(candidate)
    if not is_within_root(candidate_real, root_real):
        raise PathTraversalError(
            f"realpath 越界: {rel_path!r} -> {candidate_real} (root={root_real})"
        )
    return candidate


def validate_relative_paths(files: dict[str, str]) -> None:
    """校验一批相对路径，任一非法即抛异常。用于 tar 注入前。"""
    for k in files.keys():
        if not k or "\x00" in k:
            raise PathTraversalError(f"非法文件路径: {k!r}")
        if os.path.isabs(k):
            raise PathTraversalError(f"拒绝绝对路径: {k!r}")
        norm = os.path.normpath(k)
        if norm == ".." or norm.startswith(".." + os.sep):
            raise PathTraversalError(f"拒绝路径穿越: {k!r}")


def chmod_world_writable_safe(root_dir: str):
    """递归设目录 777、普通文件 666；跳过 symlink（防止 chmod 越界到 host 外部文件）。"""
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        try:
            os.chmod(dirpath, 0o777)
        except OSError:
            pass
        # 显式剔除 symlink 目录，避免后续误操作
        dirnames[:] = [
            d for d in dirnames
            if not os.path.islink(os.path.join(dirpath, d))
        ]
        for f in filenames:
            full = os.path.join(dirpath, f)
            if os.path.islink(full):
                continue  # 关键：跳过 symlink，避免 chmod 跟随到外部
            try:
                os.chmod(full, 0o666)
            except OSError:
                pass