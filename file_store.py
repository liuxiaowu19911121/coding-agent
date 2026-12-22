# file_store.py
"""背靠磁盘的懒加载文件存储。

设计：
- 存量模式 state.files / original_files 用 LazyFileStore（base 目录只读 + overlay 存变更）
- 实现 dict-like 接口，所有现有 handler 逻辑透明兼容
- Redis 持久化只存：base_index（path → sha256）+ overlay（变更内容）+ deleted
- 读路径：overlay → base_cache（内存） → 磁盘
"""
import hashlib
import os

from security import PathTraversalError, safe_join_under

SKIP_DIRS = {".pytest_cache", ".mypy_cache", "__pycache__", ".ruff_cache", ".git"}


class LazyFileStore:
    def __init__(
        self,
        base_dir: str,
        overlay: dict[str, str] | None = None,
        deleted: set[str] | list[str] | None = None,
        base_index: dict[str, str] | None = None,
    ):
        self.base_dir = base_dir
        self._overlay: dict[str, str] = dict(overlay or {})
        self._deleted: set[str] = set(deleted or [])
        if base_index is not None:
            self._base_index: dict[str, str] = dict(base_index)
        else:
            self._base_index = self._scan_base()
        self._base_cache: dict[str, str] = {}

    def _scan_base(self) -> dict[str, str]:
        index: dict[str, str] = {}
        if not os.path.isdir(self.base_dir):
            return index
        for root, dirs, files in os.walk(self.base_dir):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for f in files:
                if not f.endswith(".py"):
                    continue
                full = os.path.join(root, f)
                rel = os.path.relpath(full, self.base_dir).replace("\\", "/")
                try:
                    with open(full, "rb") as fp:
                        index[rel] = hashlib.sha256(fp.read()).hexdigest()
                except OSError:
                    pass
        return index

    # ---------- dict-like 接口 ----------
    def __contains__(self, key: str) -> bool:
        if key in self._deleted:
            return False
        return key in self._overlay or key in self._base_index

    def __getitem__(self, key: str) -> str:
        if key in self._deleted:
            raise KeyError(key)
        if key in self._overlay:
            return self._overlay[key]
        if key in self._base_index:
            if key in self._base_cache:
                return self._base_cache[key]
            try:
                full = safe_join_under(self.base_dir, key)
            except PathTraversalError:
                raise KeyError(key)
            if not os.path.isfile(full):
                raise KeyError(key)
            with open(full, "r", encoding="utf-8", errors="replace") as fp:
                content = fp.read()
            self._base_cache[key] = content
            return content
        raise KeyError(key)

    def __setitem__(self, key: str, value: str) -> None:
        self._deleted.discard(key)
        self._overlay[key] = value

    def __delitem__(self, key: str) -> None:
        if key not in self:
            raise KeyError(key)
        self._overlay.pop(key, None)
        self._deleted.add(key)

    def keys(self):
        return (set(self._base_index) - self._deleted) | set(self._overlay)

    def items(self):
        return [(k, self[k]) for k in self.keys()]

    def values(self):
        return [self[k] for k in self.keys()]

    def get(self, key: str, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self):
        return iter(self.keys())

    def __len__(self) -> int:
        base_count = len(set(self._base_index) - self._deleted)
        new_keys = set(self._overlay) - set(self._base_index)
        return base_count + len(new_keys)

    def update(self, other):
        for k, v in other.items():
            self[k] = v

    def copy(self) -> dict[str, str]:
        return {k: self[k] for k in self.keys()}

    # ---------- 持久化 ----------
    def to_persist_dict(self) -> dict:
        return {
            "base_dir": self.base_dir,
            "overlay": dict(self._overlay),
            "deleted": list(self._deleted),
            "base_index": dict(self._base_index),
        }

    @classmethod
    def from_persist_dict(cls, data: dict) -> "LazyFileStore":
        store = cls.__new__(cls)
        store.base_dir = data["base_dir"]
        store._overlay = dict(data.get("overlay", {}))
        store._deleted = set(data.get("deleted", []))
        store._base_index = dict(data.get("base_index", {}))
        store._base_cache = {}
        return store