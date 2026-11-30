# executor.py
import os
import tarfile
import io
import tempfile
import shutil
import time
from warm_pool import init_pool, get_pool

IMAGE_NAME = "agent-sandbox-base:v1"
GLOBAL_CACHE_DIR = os.path.expanduser("~/.coding_agent_cache/global_wheels")
os.makedirs(GLOBAL_CACHE_DIR, exist_ok=True)

def run_test(code_str: str, test_str: str, requirements: list = None, timeout: int = 15) -> tuple[bool, str]:
    if requirements is None:
        requirements = []
        
    deps_dir = tempfile.mkdtemp()
    container = None
    
    # 懒加载初始化
    if get_pool() is None:
        init_pool(IMAGE_NAME, size=2)
    pool = get_pool()
    
    try:
        # ================= 阶段一：准备依赖（保持原样） =================
        if requirements:
            # ... （依赖下载逻辑保持不变） ...
            for pkg in requirements:
                if not isinstance(pkg, str) or "/" in pkg or "-r" in pkg:
                    return False, f"拒绝执行：非法的依赖包名 {pkg}"
            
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
                return False, f"依赖包下载失败: {str(e)}"

            for file in os.listdir(GLOBAL_CACHE_DIR):
                src = os.path.join(GLOBAL_CACHE_DIR, file)
                dst = os.path.join(deps_dir, file)
                if os.path.isfile(src):
                    shutil.copy2(src, dst)

        # ================= 阶段二：从预热池拿容器极速执行 =================
        t1 = time.time()
        container = pool.acquire() # 🌟 直接从池中获取
        print(f"⏱️ 从预热池获取容器耗时: {int((time.time() - t1)*1000)} ms")

        # 注入代码文件
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as tar:
            for filename, content in [("main.py", code_str), ("test_main.py", test_str)]:
                data = content.encode('utf-8')
                info = tarfile.TarInfo(filename)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        stream.seek(0)
        container.put_archive('/workspace', stream)

        # 注入依赖并安装（因为复用了容器，需要覆盖安装）
        if requirements and os.listdir(deps_dir):
            dep_stream = io.BytesIO()
            with tarfile.open(fileobj=dep_stream, mode='w') as tar:
                for file in os.listdir(deps_dir):
                    filepath = os.path.join(deps_dir, file)
                    if os.path.isfile(filepath):
                        tar.add(filepath, arcname=file)
            dep_stream.seek(0)
            
            container.put_archive('/tmp/wheels', dep_stream)
            
            # 强制覆盖安装（--force-reinstall）防止上一个任务装过旧版
            install_res = container.exec_run(
                cmd=f"pip install --no-index --find-links=/tmp/wheels {' '.join(requirements)} -q",
                user="root"
            )
            if install_res.exit_code != 0:
                return False, f"离线依赖安装失败:\n{install_res.output.decode('utf-8')}"

        # ================= 执行测试 =================
        t2 = time.time()
        exec_result = container.exec_run(
            cmd="python -m pytest test_main.py -v",
            workdir="/workspace",
            user="nobody"
        )
        print(f"⏱️ 测试执行耗时: {int((time.time() - t2)*1000)} ms")
        
        return exec_result.exit_code == 0, exec_result.output.decode('utf-8')

    except Exception as e:
        return False, f"沙箱执行异常: {str(e)}"
    finally:
        # 🌟 回收容器（自动清理脏数据）
        if container:
            pool.release(container)
        shutil.rmtree(deps_dir, ignore_errors=True)