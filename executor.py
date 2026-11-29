# executor.py
import os
import tarfile
import io
import docker
import tempfile
import shutil
import time
from docker.errors import APIError

client = docker.from_env()
IMAGE_NAME = "agent-sandbox-base:v1"
GLOBAL_CACHE_DIR = os.path.expanduser("~/.coding_agent_cache/global_wheels")
os.makedirs(GLOBAL_CACHE_DIR, exist_ok=True)

def run_test(code_str: str, test_str: str, requirements: list = None, timeout: int = 15) -> tuple[bool, str]:
    if requirements is None:
        requirements = []
        
    container = None
    deps_dir = tempfile.mkdtemp()
    
    try:
        # ================= 阶段一：准备依赖与冲突拦截 =================
        if requirements:
            t0 = time.time()
            for pkg in requirements:
                if not isinstance(pkg, str) or "/" in pkg or "-r" in pkg:
                    return False, f"拒绝执行：非法的依赖包名 {pkg}"

            print(f"⬇️ 阶段一：检查并补齐依赖包 {requirements}...")
            
            # 将 requirements 拼成命令行参数
            req_str = " ".join(requirements)
            download_cmd = f"pip download {req_str} -d /deps -i https://mirrors.aliyun.com/pypi/simple/"
            
            try:
                # 尝试下载
                client.containers.run(
                    image="python:3.10-slim",
                    command=download_cmd,
                    volumes={GLOBAL_CACHE_DIR: {'bind': '/deps', 'mode': 'rw'}},
                    remove=True,
                    network_mode="bridge"
                )
            except docker.errors.ContainerError as e:
                # 🌟 关键架构升级：捕获 pip 解析冲突
                error_output = e.stderr.decode('utf-8') if e.stderr else str(e)
                # 提取出关键报错给大模型看（通常 pip 的报错在 ERROR: 之后）
                print(f"⚠️ 依赖解析冲突！准备交回大模型重新规划...")
                return False, f"依赖包版本冲突或下载失败：\n{error_output}"

            # 复制全局池中的包到当前临时目录
            for file in os.listdir(GLOBAL_CACHE_DIR):
                src = os.path.join(GLOBAL_CACHE_DIR, file)
                dst = os.path.join(deps_dir, file)
                if os.path.isfile(src):
                    shutil.copy2(src, dst)

            print(f"⏱️ 依赖准备耗时: {int((time.time() - t0)*1000)} ms")

        # ================= 阶段二：离线沙箱安全执行 =================
        t1 = time.time()
        print("🐳 阶段二：启动 Docker 沙箱...")
        container = client.containers.create(
            image=IMAGE_NAME,
            command="tail -f /dev/null",
            mem_limit="512m", # pandas 比较吃内存，临时调到 512m
            network_disabled=True,
            cap_drop=["ALL"],
            user="nobody",
            working_dir="/workspace",
        )
        container.start()

        # 注入代码文件
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as tar:
            for filename, content in [("main.py", code_str), ("test_main.py", "from main import *\n\n" + test_str)]:
                data = content.encode('utf-8')
                info = tarfile.TarInfo(filename)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            # 🌟 同时把 requirements.txt 写进沙箱
            req_content = "\n".join(requirements)
            req_info = tarfile.TarInfo("requirements.txt")
            req_data = req_content.encode('utf-8')
            req_info.size = len(req_data)
            tar.addfile(req_info, io.BytesIO(req_data))
            
        stream.seek(0)
        container.put_archive('/workspace', stream)

        # 注入依赖并安装
        if requirements and os.listdir(deps_dir):
            print(f"📦 向沙箱注入离线依赖池，准备精准安装...")
            dep_stream = io.BytesIO()
            with tarfile.open(fileobj=dep_stream, mode='w') as tar:
                for file in os.listdir(deps_dir):
                    filepath = os.path.join(deps_dir, file)
                    if os.path.isfile(filepath):
                        tar.add(filepath, arcname=file)
            dep_stream.seek(0)
            
            container.exec_run("mkdir -p /tmp/wheels && chmod 777 /tmp/wheels", user="root")
            container.put_archive('/tmp/wheels', dep_stream)
            
            # 🌟 核心升级：强制读取 requirements.txt，并指定 --no-index 离线安装
            install_res = container.exec_run(
                cmd="pip install --no-index --find-links=/tmp/wheels -r requirements.txt",
                workdir="/workspace",
                user="root"
            )
            if install_res.exit_code != 0:
                err_log = install_res.output.decode('utf-8')
                return False, f"沙箱内离线安装失败:\n{err_log}"
        
        print(f"⏱️ 沙箱准备与依赖安装耗时: {int((time.time() - t1)*1000)} ms")

        # ================= 执行测试 =================
        t2 = time.time()
        print("⚙️ 在沙箱内执行测试...")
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
        if container:
            try: container.remove(force=True)
            except: pass
        shutil.rmtree(deps_dir, ignore_errors=True)