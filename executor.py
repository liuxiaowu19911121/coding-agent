# executor.py
import os
import tarfile
import io
import tempfile
import shutil
import time
import ast
import builtins
import shlex
from warm_pool import init_pool, get_pool

IMAGE_NAME = "agent-sandbox-base:v2"
GLOBAL_CACHE_DIR = os.path.expanduser("~/.coding_agent_cache/global_wheels")
os.makedirs(GLOBAL_CACHE_DIR, exist_ok=True)

CONTAINER_WORKSPACES_ROOT = "/host_workspaces"
HOST_WORKSPACES_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")


# ================= 🌟 存量模式 session 初始化（纯 host 侧） =================
def _chmod_world_writable(root_dir: str):
    """递归设目录 777、文件 666，保证容器内 nobody 能读写"""
    for root, dirs, files in os.walk(root_dir):
        try:
            os.chmod(root, 0o777)
        except OSError:
            pass
        for f in files:
            try:
                os.chmod(os.path.join(root, f), 0o666)
            except OSError:
                pass

def _is_session_valid(host_session: str) -> bool:
    """session 目录里至少要有一个 .py 文件（排除缓存目录）"""
    skip_dirs = {'.pytest_cache', '.mypy_cache', '__pycache__', '.ruff_cache'}
    for root, dirs, files in os.walk(host_session):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for f in files:
            if f.endswith('.py'):
                return True
    return False

def _prepare_session_host(workspace_dir: str) -> tuple[str, str]:
    parts = workspace_dir.strip("/").split("/")
    if len(parts) != 2:
        raise RuntimeError(f"workspace_dir 必须形如 'project_id/session_id'，收到: {workspace_dir!r}")
    project_id, session_id = parts

    host_base = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")
    host_session = os.path.join(HOST_WORKSPACES_ROOT, project_id, session_id)
    container_workdir = f"{CONTAINER_WORKSPACES_ROOT}/{project_id}/{session_id}"

    if not os.path.isdir(host_base):
        raise RuntimeError(
            f"存量项目 base 目录不存在: {host_base}\n"
            f"（请先在 host 上准备 ~/.coding_agent_cache/workspaces/{project_id}/base/）"
        )

    if os.path.isdir(host_session):
        if _is_session_valid(host_session):
            return host_session, container_workdir
        # 🌟 关键：目录存在但无 .py → 拒绝静默复用，让用户/系统显式清理
        raise RuntimeError(
            f"session 目录 {host_session} 存在但无 .py 文件（可能是上次失败残留）。\n"
            f"请手动清理后重试：chmod -R u+rwX {host_session} && rm -rf {host_session}"
        )

    shutil.copytree(host_base, host_session)
    _chmod_world_writable(host_session)
    print(f"📁 首次创建 session（host 侧）：{session_id}")
    return host_session, container_workdir

def run_test(
    files: dict[str, str] | None = None,
    requirements: list | None = None,
    timeout: int = 15,
    workspace_dir: str | None = None,
    test_targets: list[str] | None = None,   # 🌟 Step 7c
) -> tuple[bool, str, dict]:
    if files is None:
        files = {}
    if requirements is None:
        requirements = []

    deps_dir = tempfile.mkdtemp()
    container = None
    updated_files = files.copy()

    if get_pool() is None:
        init_pool(IMAGE_NAME, pool_size=2)
    pool = get_pool()

    is_existing_mode = workspace_dir is not None
    changed_keys = set(files.keys())
    host_session_dir = None

    try:
        # ================= 阶段一：准备依赖（不变） =================
        if requirements:
            for pkg in requirements:
                if not isinstance(pkg, str) or "/" in pkg or "-r" in pkg:
                    return False, f"拒绝执行：非法的依赖包名 {pkg}", updated_files

            import docker
            client = docker.from_env()
            download_cmd = (
                f"pip download {' '.join(requirements)} -d /deps "
                f"-i https://mirrors.aliyun.com/pypi/simple/"
            )
            try:
                client.containers.run(
                    image="python:3.10-slim",
                    command=download_cmd,
                    volumes={GLOBAL_CACHE_DIR: {'bind': '/deps', 'mode': 'rw'}},
                    remove=True,
                    network_mode="bridge",
                )
            except docker.errors.ContainerError as e:
                return False, f"依赖包下载失败: {str(e)}", updated_files

            for file in os.listdir(GLOBAL_CACHE_DIR):
                src = os.path.join(GLOBAL_CACHE_DIR, file)
                dst = os.path.join(deps_dir, file)
                if os.path.isfile(src):
                    shutil.copy2(src, dst)

        # ================= 阶段二：离线沙箱执行 =================
        t1 = time.time()
        container = pool.acquire()
        print(f"⏱️ 从预热池获取容器耗时: {int((time.time() - t1)*1000)} ms")

        # 清理容器内临时区（绿地残留），不动 /host_workspaces
        container.exec_run("find /workspace -mindepth 1 -delete", user="root")
        container.exec_run("rm -rf /tmp/wheels && mkdir -p /tmp/wheels", user="root")
        container.exec_run(
            "mkdir -p /workspace && chmod 777 /workspace /tmp/wheels",
            user="root",
        )

        # 🌟 决定 workdir + 注入文件
        if is_existing_mode:
            # ── 存量模式 ─────────────────────────────
            host_session_dir, container_workdir = _prepare_session_host(workspace_dir)
            print(f"📁 存量模式 workdir: {container_workdir}")

            # host 侧直接写 changed_files（绕过 put_archive）
            to_inject = {k: updated_files[k] for k in changed_keys if k in updated_files}
            print(f"📥 存量模式：host 侧写入 {len(to_inject)} 个变更文件")
            for rel_path, content in to_inject.items():
                rel_clean = rel_path.lstrip("/")
                full_path = os.path.join(host_session_dir, rel_clean)
                os.makedirs(os.path.dirname(full_path), exist_ok=True)
                with open(full_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                os.chmod(full_path, 0o666)
            # 重新扫一遍权限（新创建的子目录也要 777）
            _chmod_world_writable(host_session_dir)
        else:
            # ── 绿地模式（保持原逻辑）────────────────────
            container_workdir = "/workspace"
            directories = set()
            for path in files.keys():
                if "/" in path:
                    directories.add(os.path.dirname(path))
            for d in directories:
                init_path = os.path.join(d, "__init__.py").replace("\\", "/")
                updated_files[init_path] = ""

            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as tar:
                for path, content in updated_files.items():
                    data = content.encode('utf-8')
                    info = tarfile.TarInfo(path)
                    info.size = len(data)
                    info.mode = 0o666
                    tar.addfile(info, io.BytesIO(data))
            stream.seek(0)
            container.put_archive(container_workdir, stream)

        # 依赖注入安装（不变）
        if requirements and os.listdir(deps_dir):
            dep_stream = io.BytesIO()
            with tarfile.open(fileobj=dep_stream, mode='w') as tar:
                for file in os.listdir(deps_dir):
                    filepath = os.path.join(deps_dir, file)
                    if os.path.isfile(filepath):
                        tar.add(filepath, arcname=file)
            dep_stream.seek(0)
            container.exec_run("mkdir -p /tmp/wheels && chmod 777 /tmp/wheels", user="root")
            container.put_archive('/tmp/wheels', dep_stream)
            install_res = container.exec_run(
                cmd=f"pip install --no-index --find-links=/tmp/wheels {' '.join(requirements)} -q",
                user="root",
            )
            if install_res.exit_code != 0:
                return False, f"离线依赖安装失败:\n{install_res.output.decode('utf-8')}", updated_files

        # ================= 阶段三：静态检查 =================
        print("🔍 正在执行静态质量门禁 (Ruff + Mypy)...")

        # 绿地模式：注入 .ruff.toml；存量模式：尊重用户项目自带配置
        if not is_existing_mode:
            ruff_config = (
                'line-length = 120\n'
                '[lint]\n'
                # UP035/UP006/UP007/UP045 是 pyupgrade 系列：允许 LLM 用 typing.Union / Optional / List / Dict 风格
                'ignore = ['
                '"E501", "UP035", "UP006", "UP007", "UP045", '
                '"I001", "W293", "E722", "SIM117", "TRY004"'
                ']\n'
            )
            config_stream = io.BytesIO()
            with tarfile.open(fileobj=config_stream, mode='w') as tar:
                data = ruff_config.encode('utf-8')
                info = tarfile.TarInfo(".ruff.toml")
                info.size = len(data)
                info.mode = 0o666
                tar.addfile(info, io.BytesIO(data))
            config_stream.seek(0)
            container.put_archive(container_workdir, config_stream)

        # 🌟 Ruff 扫描范围：存量模式只扫 changed_files（C3-a）
        # --no-cache 防止 .ruff_cache 污染 session（容器内 nobody 写的文件 host 侧难清理）
        if is_existing_mode:
            py_changed = [f for f in changed_keys if f.endswith(".py")]
            if py_changed:
                ruff_paths = " ".join(shlex.quote(f) for f in py_changed)
                ruff_cmd = f"ruff check --no-cache --fix --unsafe-fixes {ruff_paths}"
            else:
                ruff_cmd = "true"
        else:
            ruff_cmd = "ruff check --no-cache --fix --unsafe-fixes ."

        ruff_res = container.exec_run(cmd=ruff_cmd, workdir=container_workdir, user="nobody")

        # 🌟 同步文件回传
        print("📥 正在从沙箱同步 Ruff 修复后的代码...")
        if is_existing_mode:
            # 存量模式：host 侧直接读（ruff --fix 已改 host 上的文件）
            for k in changed_keys:
                rel_clean = k.lstrip("/")
                full = os.path.join(host_session_dir, rel_clean)
                if os.path.isfile(full):
                    try:
                        with open(full, 'r', encoding='utf-8', errors='replace') as f:
                            updated_files[k] = f.read()
                    except OSError as e:
                        print(f"⚠️ 读取 {k} 失败: {e}")
        else:
            # 绿地模式：原 get_archive
            try:
                get_stream, _ = container.get_archive(container_workdir)
                tar_bytes = io.BytesIO(b"".join(get_stream))
                prefix = container_workdir.lstrip("/") + "/"
                with tarfile.open(fileobj=tar_bytes) as tar:
                    for member in tar.getmembers():
                        if not member.isfile() or not member.name.endswith(".py"):
                            continue
                        if "__pycache__" in member.name or ".ruff_cache" in member.name:
                            continue
                        if member.name.endswith("__init__.py"):
                            continue

                        clean_path = member.name
                        if clean_path.startswith(prefix):
                            clean_path = clean_path[len(prefix):]

                        if clean_path in updated_files:
                            f = tar.extractfile(member)
                            if f:
                                updated_files[clean_path] = f.read().decode(
                                    'utf-8', errors='replace'
                                )
            except Exception as e:
                print(f"⚠️ 拉取沙箱文件失败: {e}")

        if ruff_res.exit_code != 0:
            return False, f"[静态检查失败 - Ruff]\n{ruff_res.output.decode('utf-8')}", updated_files

        # Mypy
        print("🔍 正在执行类型检查 (Mypy)...")
        mypy_res = container.exec_run(
            cmd=(
                f"env PYTHONDONTWRITEBYTECODE=1 MYPYPATH={container_workdir} mypy "
                f"--cache-dir=/tmp/mypy_cache "             # 🌟 缓存挪到 /tmp
                f"--ignore-missing-imports --explicit-package-bases "
                f"--disable-error-code=misc --warn-unused-ignores ."
            ),
            workdir=container_workdir,
            user="nobody",
        )
        if mypy_res.exit_code != 0:
            return False, f"[静态检查失败 - Mypy]\n{mypy_res.output.decode('utf-8')}", updated_files

        # ================= 阶段四：执行测试 =================
        safe_targets: list[str] = []
        if is_existing_mode and test_targets:
            for t in test_targets:
                if (
                    isinstance(t, str)
                    and t.startswith("tests/")
                    and t.endswith(".py")
                    and ".." not in t
                ):
                    safe_targets.append(t)

        if is_existing_mode and safe_targets:
            targets_str = " ".join(shlex.quote(t) for t in safe_targets)
            pytest_cmd = (
                f"env PYTHONDONTWRITEBYTECODE=1 "
                f"pytest {targets_str} -v -x -p no:cacheprovider"
            )
            print(f"🎯 正在执行增量 pytest（{len(safe_targets)} 个目标文件）...")
        else:
            pytest_cmd = (
                "env PYTHONDONTWRITEBYTECODE=1 "
                "pytest . -v -x -p no:cacheprovider"
            )
            print("⚙️ 正在执行全量 pytest...")

        exec_result = container.exec_run(
            cmd=pytest_cmd,
            workdir=container_workdir,
            user="nobody",
        )
        print(f"⏱️ 流水线执行总耗时: {int((time.time() - t1)*1000)} ms")
        return exec_result.exit_code == 0, exec_result.output.decode('utf-8'), updated_files

    except Exception as e:
        return False, f"沙箱执行异常: {str(e)}", updated_files
    finally:
        if container:
            pool.release(container)
        shutil.rmtree(deps_dir, ignore_errors=True)