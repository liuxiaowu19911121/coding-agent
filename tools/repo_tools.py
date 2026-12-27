# tools/repo_tools.py
from __future__ import annotations
import ast
import os
import re
import hashlib
import json

from runtime.paths import HOST_WORKSPACES_ROOT
from file_store import LazyFileStore
from repo_index import RepoIndex
from runtime.state import AgentState
from tools.patching import _generate_unified_diff


# ================= 🌟 新增：存量项目依赖识别（Step 6c） =================
IMPORT_NAME_TO_PYPI = {
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "yaml": "PyYAML",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "jwt": "PyJWT",
    "Crypto": "pycryptodome",
    "dotenv": "python-dotenv",
    "OpenSSL": "pyOpenSSL",
    "attr": "attrs",
    "pkg_resources": "setuptools",
}


def _extract_pkg_name_from_req(req_line: str) -> str | None:
    """
    从 requirements.txt / pyproject 的依赖项提取纯包名。
    处理：注释、pip 选项、环境标记(;)、extras([])、版本约束(<>=!~)。
    """
    line = req_line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("-"):
        return None  # -r, -e, --index-url 等 pip 选项
    line = line.split(";")[0].strip()          # 去掉 ; python_version >= ...
    line = re.split(r'\[', line)[0].strip()    # 去掉 [extra]（如 requests[security]）
    name = re.split(r'[<>=!~]', line)[0].strip()
    return name or None


# ================= 存量 base 加载 =================
def load_base_files(project_id: str, host_root: str | None = None) -> dict[str, str]:
    root = host_root if host_root is not None else HOST_WORKSPACES_ROOT
    base_dir = os.path.join(root, project_id, "base")
    if not os.path.isdir(base_dir):
        raise RuntimeError(f"base 目录不存在: {base_dir}")

    files: dict[str, str] = {}
    skip_dirs = {'.pytest_cache', '.mypy_cache', '__pycache__', '.ruff_cache', '.git'}
    for root, dirs, filenames in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in filenames:
            if not fname.endswith('.py'):
                continue
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, base_dir)
            try:
                with open(full, 'r', encoding='utf-8') as f:
                    files[rel] = f.read()
            except OSError as e:
                print(f"读取 {rel} 失败: {e}")
    return files


def _detect_base_dependencies(base_files: dict[str, str], project_id: str, host_root: str | None = None) -> list[str]:
    """
    识别存量项目的第三方依赖。
    优先级：requirements.txt → pyproject.toml → AST 扫描。
    返回包名列表（已去版本约束）。
    """
    import sys

    root = host_root if host_root is not None else HOST_WORKSPACES_ROOT
    base_dir = os.path.join(root, project_id, "base")

    def _finalize(reqs: list[str]) -> list[str]:
        """兜底：确保 pytest 在依赖里（绿地/存量都需要跑 pytest）。"""
        result = [r for r in reqs if r]
        if not any(r.lower().startswith("pytest") for r in result):
            result.append("pytest")
        return result

    # ===== 层 1: requirements.txt =====
    req_file = os.path.join(base_dir, "requirements.txt")
    if os.path.isfile(req_file):
        try:
            with open(req_file, 'r', encoding='utf-8') as f:
                pkgs = []
                for line in f:
                    pkg = _extract_pkg_name_from_req(line)
                    if pkg:
                        pkgs.append(pkg)
            if pkgs:
                final = _finalize(pkgs)
                print(f"📦 从 requirements.txt 加载 {len(pkgs)} 个依赖: {final}")
                return final
        except OSError as e:
            print(f"⚠️ requirements.txt 读取失败: {e}")

    # ===== 层 2: pyproject.toml =====
    pyproject = os.path.join(base_dir, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            try:
                import tomllib  # type: ignore  # Python 3.11+
            except ImportError:
                import tomli as tomllib  # type: ignore  # Python 3.10 + tomli
            with open(pyproject, 'rb') as f:
                data = tomllib.load(f)
            deps = data.get("project", {}).get("dependencies", []) or []
            pkgs = []
            for d in deps:
                pkg = _extract_pkg_name_from_req(str(d))
                if pkg:
                    pkgs.append(pkg)
            if pkgs:
                final = _finalize(pkgs)
                print(f"📦 从 pyproject.toml 加载 {len(pkgs)} 个依赖: {final}")
                return final
        except ImportError:
            print("⚠️ 无 toml 解析器（Python 3.10 无 tomllib 且未装 tomli），降级 AST 扫描")
        except Exception as e:
            print(f"⚠️ pyproject.toml 解析失败: {e}，降级 AST 扫描")

    # ===== 层 3: AST 扫描（兜底） =====
    print("📦 启动 AST 依赖扫描（兜底）")
    all_imports: set[str] = set()
    for code in base_files.values():
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        all_imports.add(alias.name.split('.')[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        continue  # 相对导入忽略
                    if node.module:
                        all_imports.add(node.module.split('.')[0])
        except SyntaxError:
            pass

    stdlib = sys.stdlib_module_names
    project_top_dirs = {k.split("/")[0] for k in base_files if "/" in k}
    project_top_dirs.update({"src", "tests"})   # 硬豁免

    third_party = all_imports - stdlib - project_top_dirs
    result = [IMPORT_NAME_TO_PYPI.get(m, m) for m in sorted(third_party)]
    final = _finalize(result)
    print(f"📦 AST 扫描识别到 {len(result)} 个第三方依赖: {final}")
    return final


# ================= 🌟 新增：无测试 base 检测与基线测试生成（Step 7b） =================
def _base_has_tests(files: dict[str, str]) -> bool:
    """检测 state.files 里是否有有效测试（tests/ 下 test_*.py 或 *_test.py）。"""
    for k in files:
        if not k.startswith("tests/") or not k.endswith(".py"):
            continue
        basename = k.rsplit("/", 1)[-1]
        if basename == "__init__.py":
            continue
        if basename.startswith("test_") or basename.endswith("_test.py"):
            return True
    return False


# ================= 🌟 新增：多轮迭代 / Base 持久化（Step 8a） =================
def _compute_files_hash(files) -> str:
    """对 .py 文件快照做稳定哈希，用于乐观锁并发控制。

    统一算法：路径 + sha256(内容)。dict 即时算，LazyFileStore 用 _base_index。
    两种输入的 hash 结果可直接比较。
    """
    h = hashlib.sha256()
    if isinstance(files, LazyFileStore):
        for k in sorted(files._base_index):
            h.update(k.encode("utf-8"))
            h.update(b"\0")
            h.update(files._base_index[k].encode("utf-8"))
            h.update(b"\0")
    else:
        for k in sorted(files.keys()):
            h.update(k.encode("utf-8"))
            h.update(b"\0")
            content_hash = hashlib.sha256(files[k].encode("utf-8")).hexdigest()
            h.update(content_hash.encode("utf-8"))
            h.update(b"\0")
    return h.hexdigest()


def _compute_affected_tests_from_index(
    state: AgentState, idx: RepoIndex
) -> tuple[list[str] | None, str]:
    if state.mode != "existing":
        return None, "greenfield mode"
    if not state.changed_files:
        return None, "no changed_files"

    for cf in state.changed_files:
        if (
            cf.endswith("contracts.py")
            or cf.endswith("conftest.py")
            or cf.endswith("__init__.py")
            or cf in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
        ):
            return None, f"global/config file changed: {cf}"

    all_test_files: list[str] = []
    for k in idx.file_to_module:
        if not k.startswith("tests/") or not k.endswith(".py"):
            continue
        base = k.rsplit("/", 1)[-1]
        if base == "__init__.py":
            continue
        if base.startswith("test_") or base.endswith("_test.py"):
            all_test_files.append(k)

    if not all_test_files:
        return None, "no test files in project"

    changed_src = {
        f for f in state.changed_files
        if f.startswith("src/") and f.endswith(".py")
    }
    changed_tests = {f for f in state.changed_files if f in all_test_files}

    if not changed_src:
        if changed_tests:
            return sorted(changed_tests), f"only test changes ({len(changed_tests)})"
        return None, "no src changes and no test changes"

    file_deps = idx.file_deps

    def get_trans_deps(start_file: str) -> set[str]:
        seen: set[str] = set()
        queue = list(file_deps.get(start_file, set()))
        while queue:
            cur = queue.pop()
            if cur in seen:
                continue
            seen.add(cur)
            queue.extend(file_deps.get(cur, set()))
        return seen

    for k in idx.file_to_module:
        if k.endswith("conftest.py"):
            if get_trans_deps(k) & changed_src:
                return None, f"conftest {k} depends on changed src"

    affected: set[str] = set(changed_tests)
    for tf in all_test_files:
        if tf in affected:
            continue
        if get_trans_deps(tf) & changed_src:
            affected.add(tf)

    if not affected:
        return None, "no affected test identified (fallback to full)"
    if len(affected) >= len(all_test_files):
        return None, "all tests affected"
    if len(all_test_files) >= 8 and len(affected) * 2 >= len(all_test_files):
        return None, f"affected ratio too high ({len(affected)}/{len(all_test_files)})"
    return sorted(affected), f"affected {len(affected)}/{len(all_test_files)}"


# ================= 🌟 新增：增量验证影响面分析（Step 7c） =================
def _compute_affected_tests(state: AgentState) -> tuple[list[str] | None, str]:
    """
    根据 changed_files 计算受影响的测试文件列表。
    返回 (test_targets, reason)：
      - test_targets 为 None → 回退全量 pytest
      - test_targets 为 list[str] → 只跑这些测试文件
    """
    if getattr(state, "repo_index", None) is not None:
        return _compute_affected_tests_from_index(state, state.repo_index)
    if state.mode != "existing":
        return None, "greenfield mode"

    if not state.changed_files:
        return None, "no changed_files"

    # 1. 全局文件/契约/配置变更 → 直接全量（避免漏测）
    for cf in state.changed_files:
        if (
            cf.endswith("contracts.py")
            or cf.endswith("conftest.py")
            or cf.endswith("__init__.py")
            or cf in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
        ):
            return None, f"global/config file changed: {cf}"

    # 2. 收集所有有效测试文件
    all_test_files: list[str] = []
    for k in state.files:
        if not k.startswith("tests/") or not k.endswith(".py"):
            continue
        base = k.rsplit("/", 1)[-1]
        if base == "__init__.py":
            continue
        if base.startswith("test_") or base.endswith("_test.py"):
            all_test_files.append(k)

    if not all_test_files:
        return None, "no test files in project"

    # 3. 只改了测试文件（没改 src）→ 只跑改动测试
    changed_src = {
        f for f in state.changed_files
        if f.startswith("src/") and f.endswith(".py")
    }
    changed_tests = {
        f for f in state.changed_files
        if f in all_test_files
    }

    if not changed_src:
        if changed_tests:
            return sorted(changed_tests), f"only test changes ({len(changed_tests)})"
        return None, "no src changes and no test changes"

    # 4. 构建文件级依赖图
    mod_to_file: dict[str, str] = {}
    for k in state.files:
        if not k.endswith(".py"):
            continue
        mod = k[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[:-9]
        mod_to_file[mod] = k

    file_deps: dict[str, set[str]] = {}

    for k, code in state.files.items():
        if not k.endswith(".py"):
            continue
        deps: set[str] = set()
        try:
            tree = ast.parse(code)
        except SyntaxError:
            file_deps[k] = deps
            continue

        cur_dir = k.rsplit("/", 1)[0] if "/" in k else ""

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target_mod = alias.name
                    if target_mod in mod_to_file:
                        deps.add(mod_to_file[target_mod])
                    # 处理 import a.b.c 的前缀包
                    parts = target_mod.split(".")
                    for i in range(len(parts) - 1, 0, -1):
                        sub = ".".join(parts[:i])
                        if sub in mod_to_file:
                            deps.add(mod_to_file[sub])
                            break

            elif isinstance(node, ast.ImportFrom):
                # 处理相对导入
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

                # (a) 模块本身
                if target_mod in mod_to_file:
                    deps.add(mod_to_file[target_mod])
                # (b) 模块.别名（可能是子模块）
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    full_mod = f"{target_mod}.{alias.name}" if target_mod else alias.name
                    if full_mod in mod_to_file:
                        deps.add(mod_to_file[full_mod])
                # (c) 前缀包
                parts = target_mod.split(".") if target_mod else []
                for i in range(len(parts), 0, -1):
                    sub = ".".join(parts[:i])
                    if sub in mod_to_file:
                        deps.add(mod_to_file[sub])
                        break

        file_deps[k] = deps

    # 5. 传递闭包辅助函数
    def get_trans_deps(start_file: str) -> set[str]:
        seen: set[str] = set()
        queue = list(file_deps.get(start_file, set()))
        while queue:
            cur = queue.pop()
            if cur in seen:
                continue
            seen.add(cur)
            queue.extend(file_deps.get(cur, set()))
        return seen

    # 6. conftest 依赖 changed_src → 全局影响，回退全量
    for k in state.files:
        if k.endswith("conftest.py"):
            if get_trans_deps(k) & changed_src:
                return None, f"conftest {k} depends on changed src"

    # 7. 计算受影响测试
    affected: set[str] = set(changed_tests)
    for tf in all_test_files:
        if tf in affected:
            continue
        if get_trans_deps(tf) & changed_src:
            affected.add(tf)

    if not affected:
        return None, "no affected test identified (fallback to full)"

    if len(affected) >= len(all_test_files):
        return None, "all tests affected"

    if len(all_test_files) >= 8 and len(affected) * 2 >= len(all_test_files):
        return None, f"affected ratio too high ({len(affected)}/{len(all_test_files)})"

    return sorted(affected), f"affected {len(affected)}/{len(all_test_files)}"


# ================= 🌟 新增：最终 patch 生成（Step 7a） =================
def _build_final_patch(state: AgentState) -> str:
    if state.mode == "existing":
        base_for_diff = state.original_files
    else:
        base_for_diff = {}

    diff_parts: list[str] = []

    if isinstance(state.files, LazyFileStore):
        # 存量 LazyFileStore：只对 overlay + deleted 做 diff（不做全量遍历）
        touched = set(state.files._overlay) | state.files._deleted
        for f in sorted(touched):
            old = base_for_diff.get(f) if hasattr(base_for_diff, "get") else None
            new = state.files.get(f) if f not in state.files._deleted else None
            if old == new:
                continue
            if new is None:
                # 删除文件的 diff（当前项目主要走新增/修改路径，删除暂跳过）
                continue
            if old is None:
                d = _generate_unified_diff(f, None, new)
            else:
                d = _generate_unified_diff(f, old, new)
            if d:
                if not d.endswith("\n"):
                    d += "\n"
                diff_parts.append(d)
    else:
        for f in sorted(state.files):
            old = base_for_diff.get(f)
            new = state.files[f]
            if old is None:
                d = _generate_unified_diff(f, None, new)
            elif old != new:
                d = _generate_unified_diff(f, old, new)
            else:
                continue
            if d:
                if not d.endswith("\n"):
                    d += "\n"
                diff_parts.append(d)

    patch = "".join(diff_parts)
    print(f"📦 最终 patch 长度: {len(patch)} 字符，涵盖 {len(diff_parts)} 个文件")
    return patch


def _commit_state_to_base(state: AgentState, task_id: str, host_root: str | None = None,) -> tuple[bool, str]:
    root = host_root if host_root is not None else HOST_WORKSPACES_ROOT
    if not state.workspace_dir:
        return False, "workspace_dir 为空"

    project_id = state.workspace_dir.split("/", 1)[0]
    base_dir = os.path.join(root, project_id, "base")
    if not os.path.isdir(base_dir):
        return False, f"base 目录不存在: {base_dir}"

    try:
        current_base_files = load_base_files(project_id, host_root=root)
    except Exception as e:
        return False, f"读取当前 base 失败: {e}"

    current_hash = _compute_files_hash(current_base_files)
    if state.base_hash and current_hash != state.base_hash:
        return False, "base 已被其他任务修改（乐观锁冲突），请重试"

    # ── 计算变更清单（仅 .py）──
    if isinstance(state.files, LazyFileStore):
        state_keys = set(state.files.keys())
        current_keys = set(current_base_files.keys())
        added_files = sorted(
            f for f in state_keys - current_keys if f.endswith(".py")
        )
        deleted_files = sorted(
            f for f in current_keys - state_keys if f.endswith(".py")
        )
        modified_files = []
        for f in sorted(state_keys & current_keys):
            if not f.endswith(".py"):
                continue
            state_hash = state.files._base_index.get(f)
            if state_hash is None:
                state_hash = hashlib.sha256(
                    state.files._overlay.get(f, "").encode("utf-8")
                ).hexdigest()
            cur_hash = hashlib.sha256(current_base_files[f].encode("utf-8")).hexdigest()
            if state_hash != cur_hash:
                modified_files.append(f)
    else:
        added_files = sorted(
            f for f in state.files
            if f.endswith(".py") and f not in current_base_files
        )
        modified_files = sorted(
            f for f in state.files
            if f.endswith(".py")
            and f in current_base_files
            and state.files[f] != current_base_files[f]
        )
        deleted_files = sorted(
            f for f in current_base_files
            if f.endswith(".py") and f not in state.files
        )

    # 备份 + manifest（不变）
    snapshot_dir = os.path.join(
        root, project_id, ".snapshots", task_id
    )
    try:
        os.makedirs(snapshot_dir, exist_ok=True)
        for f, content in current_base_files.items():
            sp = os.path.join(snapshot_dir, f)
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            with open(sp, "w", encoding="utf-8") as fh:
                fh.write(content)

        manifest = {
            "task_id": task_id,
            "added": added_files,
            "modified": modified_files,
            "deleted": deleted_files,
        }
        manifest_path = os.path.join(snapshot_dir, "_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 备份旧 base 快照失败（忽略）: {e}")

    # ── 写回 state.files（只写变更）──
    written = 0
    try:
        if isinstance(state.files, LazyFileStore):
            for rel_path, content in state.files._overlay.items():
                if not rel_path.endswith(".py"):
                    continue
                rel_clean = rel_path.lstrip("/")
                if ".." in rel_clean.split("/"):
                    continue
                full = os.path.join(base_dir, rel_clean)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp_commit"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(content)
                os.replace(tmp, full)
                written += 1
            for rel_path in state.files._deleted:
                if not rel_path.endswith(".py"):
                    continue
                full = os.path.join(base_dir, rel_path.lstrip("/"))
                if os.path.isfile(full):
                    os.remove(full)
        else:
            for rel_path, content in state.files.items():
                if not rel_path.endswith(".py"):
                    continue
                rel_clean = rel_path.lstrip("/")
                if ".." in rel_clean.split("/"):
                    continue
                full = os.path.join(base_dir, rel_clean)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp_commit"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(content)
                os.replace(tmp, full)
                written += 1
    except Exception as e:
        return False, f"写回 base 失败: {e}"

    state.committed = True
    return (
        True,
        f"已写回 {written} 个 .py 到 base"
        f"（新增 {len(added_files)} / 修改 {len(modified_files)} / 删除 {len(deleted_files)}），"
        f"快照: .snapshots/{task_id}",
    )


def _rollback_base_from_snapshot(project_id: str, task_id: str, host_root: str | None = None,) -> tuple[bool, str]:
    """
    根据 .snapshots/<task_id>/_manifest.json 回滚 base：
    - 删除 manifest.added 中的文件
    - 从快照还原 manifest.modified / manifest.deleted 中的文件
    """
    import shutil as _shutil

    root = host_root if host_root is not None else HOST_WORKSPACES_ROOT
    snapshot_dir = os.path.join(
        root, project_id, ".snapshots", task_id
    )
    base_dir = os.path.join(root, project_id, "base")
    manifest_path = os.path.join(snapshot_dir, "_manifest.json")

    if not os.path.isdir(snapshot_dir):
        return False, f"快照目录不存在: {snapshot_dir}"
    if not os.path.isfile(manifest_path):
        return False, f"快照缺少 _manifest.json: {manifest_path}"

    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception as e:
        return False, f"读取 _manifest.json 失败: {e}"

    removed = 0
    for rel in manifest.get("added", []):
        full = os.path.join(base_dir, rel)
        if os.path.isfile(full):
            os.remove(full)
            removed += 1

    restored = 0
    for rel in manifest.get("modified", []) + manifest.get("deleted", []):
        src = os.path.join(snapshot_dir, rel)
        if os.path.isfile(src):
            dst = os.path.join(base_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _shutil.copy2(src, dst)
            restored += 1

    return True, f"回滚完成：删除新增 {removed} 个，还原 {restored} 个"


# ================= 🌟 stage2: 父级快照 + 完整恢复 =================

def _snapshot_base(
    project_id: str,
    snapshot_task_id: str,
    host_root: str | None = None,
) -> tuple[bool, str]:
    """把当前 base 全量备份到 .snapshots/<snapshot_task_id>/，不修改 base。

    与 _commit_state_to_base 的备份语义不同：这里备份的是"未改动的当前 base"，
    manifest 标记 snapshot_only=True 并列出全量文件（用于回滚时删除子任务新增文件）。
    """
    import shutil as _shutil

    root = host_root if host_root is not None else HOST_WORKSPACES_ROOT
    base_dir = os.path.join(root, project_id, "base")
    if not os.path.isdir(base_dir):
        return False, f"base 目录不存在: {base_dir}"

    try:
        current_base_files = load_base_files(project_id, host_root=root)
    except Exception as e:
        return False, f"读取当前 base 失败: {e}"

    snapshot_dir = os.path.join(root, project_id, ".snapshots", snapshot_task_id)
    try:
        if os.path.isdir(snapshot_dir):
            _shutil.rmtree(snapshot_dir)
        os.makedirs(snapshot_dir, exist_ok=True)
        for f, content in current_base_files.items():
            sp = os.path.join(snapshot_dir, f)
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            with open(sp, "w", encoding="utf-8") as fh:
                fh.write(content)

        manifest = {
            "task_id": snapshot_task_id,
            "snapshot_only": True,
            "files": sorted(current_base_files.keys()),
        }
        with open(os.path.join(snapshot_dir, "_manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    except Exception as e:
        return False, f"打快照失败: {e}"

    return True, f"已快照 {len(current_base_files)} 个文件到 .snapshots/{snapshot_task_id}"


def _restore_base_from_full_snapshot(
    project_id: str,
    snapshot_task_id: str,
    host_root: str | None = None,
) -> tuple[bool, str]:
    """用 .snapshots/<snapshot_task_id>/ 中的完整 base 快照覆盖当前 base。

    语义：删除 base 中所有不在快照里的 .py 文件，还原快照里的所有文件。
    用于父任务回滚所有已成功子任务累积的修改。
    """
    root = host_root if host_root is not None else HOST_WORKSPACES_ROOT
    snapshot_dir = os.path.join(root, project_id, ".snapshots", snapshot_task_id)
    base_dir = os.path.join(root, project_id, "base")

    if not os.path.isdir(snapshot_dir):
        return False, f"快照目录不存在: {snapshot_dir}"

    skip_dirs = {".pytest_cache", ".mypy_cache", "__pycache__", ".ruff_cache", ".git"}

    # 收集快照文件列表
    snapshot_files: set[str] = set()
    for root_walk, dirs, files in os.walk(snapshot_dir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for f in files:
            if f == "_manifest.json" and root_walk == snapshot_dir:
                continue
            full = os.path.join(root_walk, f)
            rel = os.path.relpath(full, snapshot_dir).replace("\\", "/")
            if rel.endswith(".py"):
                snapshot_files.add(rel)

    # 删除 base 中所有 .py 但不在快照里的文件
    deleted = 0
    if os.path.isdir(base_dir):
        for root_walk, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for f in files:
                if not f.endswith(".py"):
                    continue
                full = os.path.join(root_walk, f)
                rel = os.path.relpath(full, base_dir).replace("\\", "/")
                if rel not in snapshot_files:
                    try:
                        os.remove(full)
                        deleted += 1
                    except OSError:
                        pass

    # 还原快照所有文件
    restored = 0
    for rel in snapshot_files:
        src = os.path.join(snapshot_dir, rel)
        dst = os.path.join(base_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            with open(src, "rb") as sf, open(dst, "wb") as df:
                df.write(sf.read())
            restored += 1
        except OSError:
            pass

    return True, f"回滚完成：删除多余 {deleted} 个，还原 {restored} 个"