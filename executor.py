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
from security import (
    PathTraversalError,
    chmod_world_writable_safe,
    safe_join_under,
    validate_relative_paths,
    validate_workspace_dir,
)

IMAGE_NAME = "agent-sandbox-base:v2"
GLOBAL_CACHE_DIR = os.path.expanduser("~/.coding_agent_cache/global_wheels")
os.makedirs(GLOBAL_CACHE_DIR, exist_ok=True)

CONTAINER_WORKSPACES_ROOT = "/host_workspaces"
HOST_WORKSPACES_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")

# 🌟 9b: 输出截断（防日志炸弹）
MAX_OUTPUT_CHARS = int(os.getenv("SANDBOX_MAX_OUTPUT_CHARS", "200000"))


def _decode_and_truncate(output: bytes, max_chars: int = MAX_OUTPUT_CHARS) -> str:
    text = (output or b"").decode("utf-8", errors="replace")
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return (
        text[:half]
        + f"\n... [Infra] 输出被截断（总 {len(text)} 字符，保留首尾各 {half} 字符）...\n"
        + text[-half:]
    )


def _exec_with_timeout(
    container,
    cmd: str,
    workdir: str | None = None,
    user: str = "nobody",
    timeout_sec: int = 60,
    raise_on_error: bool = False,
) -> tuple[int, str]:
    """用 timeout 命令包装强制超时。

    关键点：
    - argv list 传给 docker，绕开 docker-py 对 str cmd 的 shlex.split 歧义
      （9b 的 str 写法在 docker-py 7.x 上会导致 timeout 包装的整条命令没执行）
    - timeout 不可用时降级为 sh -c
    - raise_on_error=True 时 exit != 0 显式抛 RuntimeError（不再静默吞）
    """
    if timeout_sec <= 0:
        timeout_sec = 60

    kwargs = {"user": user, "demux": False}
    if workdir:
        kwargs["workdir"] = workdir

    def _decode(raw):
        if isinstance(raw, str):
            raw = raw.encode("utf-8", errors="replace")
        return _decode_and_truncate(raw or b"")

    # 1) argv list 形式，docker-py 不会做 shlex.split，直接传给 docker daemon
    wrapped = [
        "timeout", "-k", "5", str(int(timeout_sec)),
        "sh", "-c", cmd,
    ]
    res = container.exec_run(cmd=wrapped, **kwargs)
    code = res.exit_code if res.exit_code is not None else -1
    raw = getattr(res, "output", b"") or b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="replace")

    # 🌟 临时诊断 print（生产可注释掉）
    #print(f"🔧 exec exit={code} cmd={cmd[:80]!r} "
    #      f"out={(raw or b'')[:100]!r}", flush=True)

    # 2) timeout 不可用 → 降级无超时
    if code == 127 or b"timeout: not found" in raw:
        print(f"⚠️ 容器内 timeout 不可用，降级为无超时执行: cmd={cmd[:100]!r}")
        res = container.exec_run(cmd=["sh", "-c", cmd], **kwargs)
        code = res.exit_code if res.exit_code is not None else -1
        raw = getattr(res, "output", b"") or b""
        if isinstance(raw, str):
            raw = raw.encode("utf-8", errors="replace")
    elif code in (124, 137):
        raw += f"\n[Infra] 命令超时 (> {timeout_sec}s)，已强制终止。".encode()

    decoded = _decode(raw)
    if raise_on_error and code != 0:
        raise RuntimeError(
            f"exec 失败 (exit={code}): cmd={cmd[:200]!r}\n{decoded[:500]}"
        )
    return code, decoded


def _prepare_container_fs(container):
    # 🌟 0. root 先 rm -rf（清掉 root owned 目录及其中内容——root 对自己的目录有权限）
    _exec_with_timeout(
        container,
        "rm -rf /workspace/* /workspace/.[!.]* 2>/dev/null || true",
        user="root", timeout_sec=30, raise_on_error=False,
    )
    # 1. 清 /workspace
    _exec_with_timeout(
        container, "find /workspace -mindepth 1 -delete",
        user="nobody", timeout_sec=30, raise_on_error=False,
    )
    # 1b. 验证 /workspace 已空（非空说明 clean 失败——可能是 root owned 残留）
    verify_code, verify_out = _exec_with_timeout(
        container,
        "test -z \"$(ls -A /workspace 2>/dev/null)\" || "
        "(echo 'WORKSPACE_NOT_EMPTY:'; ls -la /workspace; exit 1)",
        user="nobody", timeout_sec=10, raise_on_error=False,
    )
    if verify_code != 0:
        raise RuntimeError(
            f"容器准备失败: /workspace 清理后仍非空 "
            f"(可能 put_archive 文件 owner 非 nobody):\n{verify_out[:500]}"
        )
    # 2. 幂等创建 /var/tmp/wheels（overlayfs，docker put_archive 可访问）
    mk_code, mk_out = _exec_with_timeout(
        container, "mkdir -p /var/tmp/wheels && chmod 777 /var/tmp/wheels",
        user="root", timeout_sec=30, raise_on_error=False,
    )
    if mk_code != 0:
        raise RuntimeError(
            f"容器准备失败: mkdir /var/tmp/wheels exit={mk_code}: {mk_out[:300]}"
        )
    # 3. 清空 /var/tmp/wheels 内容
    _exec_with_timeout(
        container, "find /var/tmp/wheels -mindepth 1 -delete",
        user="root", timeout_sec=30, raise_on_error=False,
    )
    # 4. 校验可写
    probe_code, probe_out = _exec_with_timeout(
        container,
        "test -d /var/tmp/wheels && touch /var/tmp/wheels/.probe && rm -f /var/tmp/wheels/.probe",
        user="root", timeout_sec=10, raise_on_error=False,
    )
    if probe_code != 0:
        raise RuntimeError(
            f"容器准备失败: /var/tmp/wheels 不可写 exit={probe_code}: {probe_out[:300]}"
        )


# ================= 🌟 存量模式 session 初始化（纯 host 侧） =================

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
    # 🌟 9b: 用 security 模块做 workspace_dir 校验（拒绝 .. / 绝对路径 / 非法段）
    project_id, session_id = validate_workspace_dir(workspace_dir)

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
        raise RuntimeError(
            f"session 目录 {host_session} 存在但无 .py 文件（可能是上次失败残留）。\n"
            f"请手动清理后重试：chmod -R u+rwX {host_session} && rm -rf {host_session}"
        )

    # 🌟 9b: symlinks=True 保留 symlink，不解引用到 host 外部
    shutil.copytree(host_base, host_session, symlinks=True)
    chmod_world_writable_safe(host_session)   # 🌟 9b: 跳过 symlink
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

    # 🌟 9b: 零信任——无论上游怎么过滤，先校验文件路径
    try:
        validate_relative_paths(files)
    except PathTraversalError as e:
        return False, f"拒绝执行：非法文件路径 {e}", files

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
            import re as _re
            for pkg in requirements:
                if not isinstance(pkg, str) or "/" in pkg or "-r" in pkg:
                    return False, f"拒绝执行：非法的依赖包名 {pkg}", updated_files
                # 🌟 修复 C: 严格白名单——拒绝自然语言/反引号/冒号/空格
                if not _re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', pkg):
                    return False, (
                        f"拒绝执行：非法依赖包名 {pkg!r} "
                        f"（只允许 ASCII 字母/数字/._-）"
                    ), updated_files

            import docker
            client = docker.from_env()
            # 🌟 9b: 列表形式避免 shell 注入 + 超时保护
            download_cmd = (
                ["pip", "download", *requirements,
                 "-d", "/deps", "-i", "https://mirrors.aliyun.com/pypi/simple/"]
            )
            dep_container = None
            try:
                dep_container = client.containers.create(
                    image="python:3.10-slim",
                    command=download_cmd,
                    volumes={GLOBAL_CACHE_DIR: {'bind': '/deps', 'mode': 'rw'}},
                    network_mode="bridge",
                )
                dep_container.start()
                try:
                    wait_res = dep_container.wait(timeout=180)
                except Exception as e:
                    return False, f"依赖包下载超时/异常: {e}", updated_files
                if wait_res.get("StatusCode", 1) != 0:
                    logs = dep_container.logs().decode("utf-8", errors="replace")
                    return False, f"依赖包下载失败 (exit={wait_res.get('StatusCode')}):\n{logs[-2000:]}", updated_files
            except Exception as e:
                return False, f"依赖包下载失败: {e}", updated_files
            finally:
                if dep_container is not None:
                    try:
                        dep_container.remove(force=True)
                    except Exception:
                        pass

            for file in os.listdir(GLOBAL_CACHE_DIR):
                src = os.path.join(GLOBAL_CACHE_DIR, file)
                dst = os.path.join(deps_dir, file)
                if os.path.isfile(src):
                    shutil.copy2(src, dst)

        # ================= 阶段二：离线沙箱执行 =================
        t1 = time.time()
        container = pool.acquire()
        print(f"⏱️ 从预热池获取容器耗时: {int((time.time() - t1)*1000)} ms")

        # 🌟 统一容器文件系统准备
        _prepare_container_fs(container)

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
                # 🌟 9b: safe_join_under 双保险（拒绝 .. / symlink 逃逸）
                full_path = safe_join_under(host_session_dir, rel_clean)
                os.makedirs(os.path.dirname(full_path), exist_ok=True)
                with open(full_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                os.chmod(full_path, 0o666)
            # 🌟 9b: 跳过 symlink 的 chmod
            chmod_world_writable_safe(host_session_dir)
        else:
            # ── 绿地模式 ─────────────────────────────
            container_workdir = "/workspace"
            directories = set()
            for path in files.keys():
                if "/" in path:
                    directories.add(os.path.dirname(path))
            for d in directories:
                init_path = os.path.join(d, "__init__.py").replace("\\", "/")
                updated_files[init_path] = ""

            # 🌟 修复 1a: 用 nobody 预创建所有目录
            # 原因：put_archive 解压 tar 时，tar entry 的 uid/gid 对**文件**生效
            # （文件是 nobody owned），但 tar 里没有的**中间目录**由 Docker daemon
            # 以 root 自动 mkdir -p 创建 → 目录 owner=root → nobody 清理时删不掉
            # 目录里的文件 → WORKSPACE_NOT_EMPTY 残留。
            # 修复：put_archive 之前用 nobody mkdir -p，目录已存在 Docker 就不会重建，
            # 保持 nobody owned → 后续 nobody 的 find -delete 能清干净。
            if directories:
                mkdir_cmd = "mkdir -p " + " ".join(
                    shlex.quote(d) for d in sorted(directories)
                )
                mk_code, mk_out = _exec_with_timeout(
                    container, mkdir_cmd,
                    workdir=container_workdir,
                    user="nobody", timeout_sec=30, raise_on_error=False,
                )
                if mk_code != 0:
                    return False, (
                        f"沙箱准备失败: nobody 预创建目录失败 exit={mk_code}: "
                        f"cmd={mkdir_cmd!r}, out={mk_out[:300]}"
                    ), updated_files

            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as tar:
                for path, content in updated_files.items():
                    # 🌟 防御：脏 path（含控制字符）绝不放 tar —— 避免 docker 500 openat
                    if "\n" in path or "\r" in path or "\x00" in path:
                        print(f"⚠️ 跳过非法路径（含控制字符）: {path[:80]!r}")
                        continue
                    data = content.encode('utf-8')
                    info = tarfile.TarInfo(path)
                    info.size = len(data)
                    info.mode = 0o666
                    info.uid = 65534      # nobody
                    info.gid = 65534
                    info.uname = "nobody"
                    info.gname = "nogroup"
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
            # 校验 /var/tmp/wheels 存在（overlayfs 可 put_archive）
            mk = container.exec_run(["mkdir", "-p", "/var/tmp/wheels"], user="root")
            if mk.exit_code != 0:
                out = (mk.output or b"").decode("utf-8", errors="replace")[:300]
                return False, (
                    f"沙箱准备失败: mkdir /var/tmp/wheels exit={mk.exit_code}: {out}"
                ), updated_files
            ck = container.exec_run(
                ["sh", "-c", "test -d /var/tmp/wheels"],
                user="root",
            )
            if ck.exit_code != 0:
                return False, (
                    f"沙箱准备失败: /var/tmp/wheels 不存在 exit={ck.exit_code}"
                ), updated_files
            #print(f"📦 依赖注入: 准备 put_archive 到 /var/tmp/wheels，"
            #      f"files={os.listdir(deps_dir)}", flush=True)
            container.put_archive('/var/tmp/wheels', dep_stream)
            print(f"✅ put_archive 成功", flush=True)
            _dep_cmd = (
                "pip install --no-index --find-links=/var/tmp/wheels "
                + " ".join(shlex.quote(r) for r in requirements) + " -q"
            )
            inst_code, inst_out = _exec_with_timeout(
                container, _dep_cmd, user="root", timeout_sec=120
            )
            if inst_code != 0:
                return False, f"离线依赖安装失败:\n{inst_out}", updated_files

        # ================= 阶段三：静态检查 =================
        print("🔍 正在执行静态质量门禁 (Ruff + Mypy)...")

        # 绿地模式：注入 .ruff.toml；存量模式：尊重用户项目自带配置
        if not is_existing_mode:
            ruff_config = (
                'line-length = 120\n'
                '[lint]\n'
                # UP035/UP006/UP007/UP045 是 pyupgrade 系列：允许 LLM 用 typing.Union / Optional / List / Dict 风格
                # S112/BLE001：需求明确"脏数据跳过不抛异常"，catch blind exception 是正确写法
                'ignore = ['
                '"E501", "UP035", "UP006", "UP007", "UP045", '
                '"I001", "W293", "E722", "SIM117", "TRY004", '
                '"S112", "BLE001"'
                ']\n'
            )
            config_stream = io.BytesIO()
            with tarfile.open(fileobj=config_stream, mode='w') as tar:
                data = ruff_config.encode('utf-8')
                info = tarfile.TarInfo(".ruff.toml")
                info.size = len(data)
                info.mode = 0o666
                info.uid = 65534      # 🌟 nobody
                info.gid = 65534
                info.uname = "nobody"
                info.gname = "nogroup"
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
            # 🌟 greenfield: 只扫本次生成 .py，避免 /workspace 残留污染
            py_changed = [f for f in changed_keys if f.endswith(".py")]
            if py_changed:
                ruff_paths = " ".join(shlex.quote(f) for f in py_changed)
                ruff_cmd = f"ruff check --no-cache --fix --unsafe-fixes {ruff_paths}"
            else:
                ruff_cmd = "true"

        ruff_code, ruff_out = _exec_with_timeout(
            container, ruff_cmd, workdir=container_workdir,
            user="nobody", timeout_sec=60,
        )

        # 🌟 同步文件回传
        print("📥 正在从沙箱同步 Ruff 修复后的代码...")
        if is_existing_mode:
            # 存量模式：host 侧直接读（ruff --fix 已改 host 上的文件）
            for k in changed_keys:
                rel_clean = k.lstrip("/")
                # 🌟 9b: 回读路径同样走安全校验
                try:
                    full = safe_join_under(host_session_dir, rel_clean)
                except PathTraversalError:
                    continue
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

        if ruff_code != 0:
            return False, f"[静态检查失败 - Ruff]\n{ruff_out}", updated_files

        # Mypy
        print("🔍 正在执行类型检查 (Mypy)...")
        # 🌟 greenfield: 明确列出本次 .py 文件，不扫 `.`
        if not is_existing_mode:
            py_files = [f for f in changed_keys if f.endswith(".py")]
            mypy_targets = " ".join(shlex.quote(f) for f in py_files) if py_files else "."
        else:
            mypy_targets = "."
        mypy_cmd = (
            f"env PYTHONDONTWRITEBYTECODE=1 MYPYPATH={container_workdir} mypy "
            f"--cache-dir=/tmp/mypy_cache "
            f"--ignore-missing-imports --explicit-package-bases "
            f"--disable-error-code=misc {mypy_targets}"
        )
        mypy_code, mypy_out = _exec_with_timeout(
            container, mypy_cmd, workdir=container_workdir,
            user="nobody", timeout_sec=120,
        )
        if mypy_code != 0:
            return False, f"[静态检查失败 - Mypy]\n{mypy_out}", updated_files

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
            # 🌟 greenfield: 只跑本次生成的 tests/
            py_tests = [
                f for f in changed_keys
                if f.startswith("tests/") and f.endswith(".py")
            ]
            if py_tests:
                targets_str = " ".join(shlex.quote(t) for t in py_tests)
                pytest_cmd = (
                    f"env PYTHONDONTWRITEBYTECODE=1 "
                    f"pytest {targets_str} -v -x -p no:cacheprovider"
                )
            else:
                pytest_cmd = (
                    "env PYTHONDONTWRITEBYTECODE=1 "
                    "pytest . -v -x -p no:cacheprovider"
                )
            print("⚙️ 正在执行全量 pytest...")

        pytest_code, pytest_out = _exec_with_timeout(
            container, pytest_cmd, workdir=container_workdir,
            user="nobody", timeout_sec=timeout,
        )
        print(f"⏱️ 流水线执行总耗时: {int((time.time() - t1)*1000)} ms")
        return pytest_code == 0, pytest_out, updated_files

    except Exception as e:
        return False, f"沙箱执行异常: {str(e)}", updated_files
    finally:
        if container:
            pool.release(container)
        shutil.rmtree(deps_dir, ignore_errors=True)