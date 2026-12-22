# repo_index.py
"""轻量仓库索引：符号表、import 映射、文件级依赖图、反向调用图。

- 启动时对 base 全量解析一次，结果可 JSON 序列化（不含源码，体积远小于文件内容）
- 文件变更时 update_file 只重解析该文件，增量维护所有索引
- 供 RepoMapper / _compute_affected_tests / handle_analyzing 复用
"""
import ast
import hashlib


class RepoIndex:
    def __init__(self):
        self.file_to_module: dict[str, str] = {}
        self.module_to_file: dict[str, str] = {}
        self.module_symbols: dict[str, dict[str, None]] = {}
        self.local_imports: dict[str, dict[str, str]] = {}
        self.file_deps: dict[str, set[str]] = {}
        self.reverse_callers: dict[str, set[str]] = {}
        self._calls_by_file: dict[str, set[str]] = {}
        self.file_hashes: dict[str, str] = {}

    @staticmethod
    def _module_name(filepath: str) -> str:
        mod = filepath[:-3].replace("/", ".") if filepath.endswith(".py") else filepath.replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[:-9]
        return mod

    # ---------------------------------------------------------- build / update
    @classmethod
    def build_from_files(cls, files) -> "RepoIndex":
        idx = cls()
        # pass 1: 先建立 file <-> module 全映射（file_deps 解析需要）
        for k in files.keys():
            if not k.endswith(".py"):
                continue
            mod = cls._module_name(k)
            idx.file_to_module[k] = mod
            idx.module_to_file[mod] = k
        # pass 2: 逐文件解析并建立索引
        for k in files.keys():
            if not k.endswith(".py"):
                continue
            try:
                code = files[k]
            except Exception:
                continue
            idx._store_file_index(k, code)
        return idx

    def update_file(self, filepath: str, content: str) -> None:
        """增量更新：只重解析单个文件。"""
        new_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if self.file_hashes.get(filepath) == new_hash:
            return
        self._remove_file_contribution(filepath)
        self._store_file_index(filepath, content)

    def delete_file(self, filepath: str) -> None:
        self._remove_file_contribution(filepath)
        self.file_hashes.pop(filepath, None)

    # ---------------------------------------------------------- internal
    def _remove_file_contribution(self, filepath: str) -> None:
        old_mod = self.file_to_module.pop(filepath, None)
        if old_mod is not None:
            self.module_symbols.pop(old_mod, None)
            if self.module_to_file.get(old_mod) == filepath:
                self.module_to_file.pop(old_mod, None)
        for c in self._calls_by_file.pop(filepath, set()):
            callers = self.reverse_callers.get(c)
            if callers:
                callers.discard(filepath)
                if not callers:
                    self.reverse_callers.pop(c, None)
        self.file_deps.pop(filepath, None)
        self.local_imports.pop(filepath, None)

    def _store_file_index(self, filepath: str, code: str) -> None:
        mod = self._module_name(filepath)
        self.file_to_module[filepath] = mod
        self.module_to_file[mod] = filepath

        symbols, local_imports, called_keys, deps = self._extract(filepath, code)

        self.module_symbols[mod] = symbols
        self.local_imports[filepath] = local_imports
        self.file_deps[filepath] = deps
        self._calls_by_file[filepath] = called_keys
        for c in called_keys:
            self.reverse_callers.setdefault(c, set()).add(filepath)
        self.file_hashes[filepath] = hashlib.sha256(code.encode("utf-8")).hexdigest()

    def _extract(self, filepath: str, code: str):
        symbols: dict[str, None] = {}
        local_imports: dict[str, str] = {}
        called_keys: set[str] = set()
        deps: set[str] = set()

        try:
            tree = ast.parse(code)
        except SyntaxError:
            return symbols, local_imports, called_keys, deps

        # 顶层符号 + import 别名表
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols[node.name] = None
            elif isinstance(node, ast.ImportFrom):
                base_mod = node.module or ""
                for alias in node.names:
                    local_name = alias.asname or alias.name
                    local_imports[local_name] = (
                        f"{base_mod}.{alias.name}" if base_mod else alias.name
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    local_name = alias.asname or alias.name
                    local_imports[local_name] = alias.name

        # 调用图（与 RepoMapper 同语义，含短名兜底）
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called_name = None
            if isinstance(node.func, ast.Name):
                fn = node.func.id
                called_name = local_imports.get(fn, fn)
            elif isinstance(node.func, ast.Attribute):
                chain = []
                curr = node.func
                while isinstance(curr, ast.Attribute):
                    chain.insert(0, curr.attr)
                    curr = curr.value
                if isinstance(curr, ast.Name):
                    chain.insert(0, curr.id)
                if chain:
                    raw_call = ".".join(chain)
                    root_name = chain[0]
                    if root_name in local_imports:
                        real_root = local_imports[root_name]
                        rest = ".".join(chain[1:])
                        called_name = real_root + ("." + rest if rest else "")
                    else:
                        called_name = raw_call
            if called_name:
                called_keys.add(called_name)
                called_keys.add(called_name.split(".")[-1])

        # 文件级依赖（与 _compute_affected_tests 同语义）
        mod_to_file = self.module_to_file
        cur_dir = filepath.rsplit("/", 1)[0] if "/" in filepath else ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target_mod = alias.name
                    if target_mod in mod_to_file:
                        deps.add(mod_to_file[target_mod])
                    parts = target_mod.split(".")
                    for i in range(len(parts) - 1, 0, -1):
                        sub = ".".join(parts[:i])
                        if sub in mod_to_file:
                            deps.add(mod_to_file[sub])
                            break
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    base_parts = cur_dir.split("/") if cur_dir else []
                    up = node.level - 1
                    if up > len(base_parts):
                        continue
                    if up > 0:
                        base_parts = base_parts[:-up]
                    mod_parts = base_parts + (node.module.split(".") if node.module else [])
                    target_mod = ".".join(mod_parts)
                else:
                    target_mod = node.module or ""
                if target_mod in mod_to_file:
                    deps.add(mod_to_file[target_mod])
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    full_mod = f"{target_mod}.{alias.name}" if target_mod else alias.name
                    if full_mod in mod_to_file:
                        deps.add(mod_to_file[full_mod])
                parts = target_mod.split(".") if target_mod else []
                for i in range(len(parts), 0, -1):
                    sub = ".".join(parts[:i])
                    if sub in mod_to_file:
                        deps.add(mod_to_file[sub])
                        break

        return symbols, local_imports, called_keys, deps

    # ---------------------------------------------------------- serialization
    def to_dict(self) -> dict:
        return {
            "file_to_module": dict(self.file_to_module),
            "module_to_file": dict(self.module_to_file),
            "module_symbols": {
                m: list(s.keys()) for m, s in self.module_symbols.items()
            },
            "local_imports": dict(self.local_imports),
            "file_deps": {k: sorted(v) for k, v in self.file_deps.items()},
            "reverse_callers": {k: sorted(v) for k, v in self.reverse_callers.items()},
            "calls_by_file": {k: sorted(v) for k, v in self._calls_by_file.items()},
            "file_hashes": dict(self.file_hashes),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RepoIndex":
        idx = cls()
        idx.file_to_module = dict(data.get("file_to_module", {}))
        idx.module_to_file = dict(data.get("module_to_file", {}))
        idx.module_symbols = {
            m: dict.fromkeys(syms, None)
            for m, syms in data.get("module_symbols", {}).items()
        }
        idx.local_imports = {k: dict(v) for k, v in data.get("local_imports", {}).items()}
        idx.file_deps = {k: set(v) for k, v in data.get("file_deps", {}).items()}
        idx.reverse_callers = {k: set(v) for k, v in data.get("reverse_callers", {}).items()}
        idx._calls_by_file = {k: set(v) for k, v in data.get("calls_by_file", {}).items()}
        idx.file_hashes = dict(data.get("file_hashes", {}))
        return idx