# executor.py
import os
import tarfile
import io
import tempfile
import shutil
import time
import ast
import builtins
from warm_pool import init_pool, get_pool

IMAGE_NAME = "agent-sandbox-base:v2"
GLOBAL_CACHE_DIR = os.path.expanduser("~/.coding_agent_cache/global_wheels")
os.makedirs(GLOBAL_CACHE_DIR, exist_ok=True)

def run_test(files: dict[str, str], requirements: list = None, timeout: int = 15) -> tuple[bool, str, dict]:
    if requirements is None:
        requirements = []
        
    deps_dir = tempfile.mkdtemp()
    container = None
    updated_files = files.copy()
    
    if get_pool() is None:
        init_pool(IMAGE_NAME, pool_size=2)
    pool = get_pool()
    
    try:
        # ================= 阶段一：准备依赖 =================
        if requirements:
            for pkg in requirements:
                if not isinstance(pkg, str) or "/" in pkg or "-r" in pkg:
                    return False, f"拒绝执行：非法的依赖包名 {pkg}", updated_files
            
            import docker
            client = docker.from_env()
            download_cmd = f"pip download {' '.join(requirements)} -d /deps -i https://mirrors.aliyun.com/pypi/simple/"
            try:
                client.containers.run(
                    image="python:3.10-slim",
                    command=download_cmd,
                    volumes={GLOBAL_CACHE_DIR: {'bind': '/deps', 'mode': 'rw'}},
                    remove=True,
                    network_mode="bridge"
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

        # 🌟 核心自愈机制：自动补齐 __init__.py
        directories = set()
        for path in files.keys():
            if "/" in path:
                directories.add(os.path.dirname(path))
        
        for d in directories:
            init_path = os.path.join(d, "__init__.py").replace("\\", "/")
            # 不管内存里是什么，强制覆盖为空！
            updated_files[init_path] = "" 

        # 注入文件树
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as tar:
            for path, content in updated_files.items():
                data = content.encode('utf-8')
                info = tarfile.TarInfo(path)
                info.size = len(data)
                info.mode = 0o666
                tar.addfile(info, io.BytesIO(data))
        stream.seek(0)
        # 🌟 核弹级清理：彻底删除目录并重建，不留任何后患
        # -mindepth 1 -delete 可以完美避开通配符扩展失败的问题
        container.exec_run("find /workspace -mindepth 1 -delete", user="root")
        container.exec_run("rm -rf /tmp/wheels", user="root")
        container.exec_run("mkdir -p /workspace /tmp/wheels", user="root")
        container.exec_run("chown -R nobody:nogroup /workspace /tmp/wheels", user="root")
        container.put_archive('/workspace', stream)

        # 注入依赖并安装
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
                user="root"
            )
            if install_res.exit_code != 0:
                return False, f"离线依赖安装失败:\n{install_res.output.decode('utf-8')}", updated_files

        # ================= 阶段三：静态检查 =================
        print("🔍 正在执行静态质量门禁 (Ruff + Mypy)...")
        
        ruff_config = 'line-length = 120\n[lint]\nignore = ["E501", "UP035", "UP006", "I001", "W293", "E722", "SIM117", "TRY004"]\n'
        config_stream = io.BytesIO()
        with tarfile.open(fileobj=config_stream, mode='w') as tar:
            data = ruff_config.encode('utf-8')
            info = tarfile.TarInfo(".ruff.toml")
            info.size = len(data)
            info.mode = 0o666
            tar.addfile(info, io.BytesIO(data))
        config_stream.seek(0)
        container.put_archive('/workspace', config_stream)

        # 1. Ruff 自动修复
        ruff_res = container.exec_run(cmd="ruff check --fix --unsafe-fixes .", workdir="/workspace", user="nobody")
        
        # 2. 同步文件（🌟 核心修复点）
        print("📥 正在从沙箱同步 Ruff 修复后的代码...")
        try:
            get_stream, _ = container.get_archive('/workspace')
            tar_bytes = io.BytesIO(b"".join(get_stream))
            with tarfile.open(fileobj=tar_bytes) as tar:
                for member in tar.getmembers():
                    if not member.isfile() or not member.name.endswith(".py"):
                        continue
                    if "__pycache__" in member.name or ".ruff_cache" in member.name:
                        continue
                    
                    # 🌟 核心修复：如果是 __init__.py，坚决不拉回！
                    if member.name.endswith("__init__.py"):
                        continue
                        
                    f = tar.extractfile(member)
                    if f:
                        clean_path = member.name
                        if clean_path.startswith("workspace/"):
                            clean_path = clean_path[len("workspace/"):]
                            
                        if clean_path in updated_files:
                            content = f.read().decode('utf-8', errors='replace')
                            updated_files[clean_path] = content
        except Exception as e:
            print(f"⚠️ 拉取沙箱文件失败: {e}")

        if ruff_res.exit_code != 0:
            return False, f"[静态检查失败 - Ruff]\n{ruff_res.output.decode('utf-8')}", updated_files

        # 3. Mypy 检查
        print("🔍 正在执行类型检查 (Mypy)...")
        mypy_res = container.exec_run(
            # 🌟 强制要求 Mypy 使用显式的包基础路径
            cmd="env MYPYPATH=/workspace mypy --ignore-missing-imports --explicit-package-bases --disable-error-code=misc --warn-unused-ignores .",
            workdir="/workspace",
            user="nobody"
        )
        if mypy_res.exit_code != 0:
            return False, f"[静态检查失败 - Mypy]\n{mypy_res.output.decode('utf-8')}", updated_files

        # ================= 阶段四：执行测试 =================
        print("⚙️ 正在执行 pytest...")
        exec_result = container.exec_run(
            cmd="pytest . -v -x",
            workdir="/workspace",
            user="nobody"
        )
        print(f"⏱️ 流水线执行总耗时: {int((time.time() - t1)*1000)} ms")
        
        return exec_result.exit_code == 0, exec_result.output.decode('utf-8'), updated_files

    except Exception as e:
        return False, f"沙箱执行异常: {str(e)}", updated_files
    finally:
        if container:
            pool.release(container)
        shutil.rmtree(deps_dir, ignore_errors=True)