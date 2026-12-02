# executor.py
import os
import tarfile
import io
import tempfile
import shutil
import time
from warm_pool import init_pool, get_pool

IMAGE_NAME = "agent-sandbox-base:v2"
GLOBAL_CACHE_DIR = os.path.expanduser("~/.coding_agent_cache/global_wheels")
os.makedirs(GLOBAL_CACHE_DIR, exist_ok=True)

def run_test(code_str: str, test_str: str, requirements: list = None, timeout: int = 15) -> tuple[bool, str, str, str]:
    if requirements is None:
        requirements = []
        
    deps_dir = tempfile.mkdtemp()
    container = None
    
    # 懒加载初始化
    if get_pool() is None:
        init_pool(IMAGE_NAME, size=2)
    pool = get_pool()

    updated_code = code_str
    updated_test_code = test_str
    
    try:
        # ================= 阶段一：准备依赖（保持原样） =================
        if requirements:
            # ... （依赖下载逻辑保持不变） ...
            for pkg in requirements:
                if not isinstance(pkg, str) or "/" in pkg or "-r" in pkg:
                    return False, f"拒绝执行：非法的依赖包名 {pkg}", updated_code, updated_test_code
            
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
                return False, f"依赖包下载失败: {str(e)}", updated_code, updated_test_code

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
            # 🌟 修复 Ruff 新版配置语法（lint.ignore），并忽略 SIM117（拒绝强迫症）
            ruff_config = (
                'line-length = 120\n'
                '[lint]\n'
                'ignore = ["E501", "UP035", "UP006", "I001", "W293", "E722", "SIM117", "TRY004"]\n'
            )
            
            files_to_inject = [
                ("main.py", code_str), 
                ("test_main.py", test_str),
                (".ruff.toml", ruff_config)
            ]

            for filename, content in files_to_inject:
                data = content.encode('utf-8')
                info = tarfile.TarInfo(filename)
                info.size = len(data)
                # 🌟 核心修复：赋予最高读写权限，允许 nobody 用户修改
                info.mode = 0o666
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
                return False, f"离线依赖安装失败:\n{install_res.output.decode('utf-8')}", updated_code, updated_test_code

        # ================= 执行测试 (加入质量门禁) =================
        t2 = time.time()
        
        # 🌟 1. 前置门禁：静态检查 (Ruff + Mypy)
        print("🔍 正在执行静态质量门禁 (Ruff + Mypy)...")

        # 🌟 关键升级：加上 --fix 参数，让 Ruff 自动把 import 排序好、去掉无用 import
        # Ruff 检查语法和明显的逻辑错误
        ruff_res = container.exec_run(
            cmd="ruff check --fix --unsafe-fixes main.py test_main.py",
            workdir="/workspace",
            user="nobody"
        )

        # 🌟 核心修复：无论 Ruff 是否报错，只要执行了 --fix，就把容器内的最新文件拉回来
        print("📥 正在从沙箱同步 Ruff 修复后的代码...")
        try:
            # 使用 Docker 的 get_archive 获取 tar 流，解压出文件内容
            # 拉取 main.py
            stream, stat = container.get_archive('/workspace/main.py')
            tar_bytes = io.BytesIO(b"".join(stream))
            with tarfile.open(fileobj=tar_bytes) as tar:
                updated_code = tar.extractfile('main.py').read().decode('utf-8')
                
            # 拉取 test_main.py
            stream, stat = container.get_archive('/workspace/test_main.py')
            tar_bytes = io.BytesIO(b"".join(stream))
            with tarfile.open(fileobj=tar_bytes) as tar:
                updated_test_code = tar.extractfile('test_main.py').read().decode('utf-8')
        except Exception as e:
            print(f"⚠️ 拉取沙箱文件失败: {e}")

        if ruff_res.exit_code != 0:
            err_msg = ruff_res.output.decode('utf-8')
            # 🌟 Infra 层拦截：如果是 Ruff 工具本身坏了，不让大模型修，直接报错退出
            if "ruff failed" in err_msg:
                return False, f"[Infra 异常 - Ruff 执行失败]\n{err_msg}", updated_code, updated_test_code
            return False, f"[静态检查失败 - Ruff]\n{err_msg}", updated_code, updated_test_code

        # 🌟 2. Mypy 检查：去掉 --strict，允许基础类型检查通过即可，不再死抠 Any 返回
        print("🔍 正在执行类型检查 (Mypy)...")
        mypy_res = container.exec_run(
            # 去掉了 --strict，让大模型在 pandas 这种动态库里能喘口气
            cmd="mypy --ignore-missing-imports --disable-error-code=no-any-return main.py",
            workdir="/workspace",
            user="nobody"
        )
        if mypy_res.exit_code != 0:
            err_msg = mypy_res.output.decode('utf-8')
            return False, f"[静态检查失败 - Mypy]\n{err_msg}", updated_code, updated_test_code

        # 🌟 2. 核心门禁：运行测试并计算覆盖率
        print("⚙️ 静态检查通过，正在执行 pytest 并计算覆盖率...")
        
        # --cov=main 表示统计 main.py 的覆盖率
        # --cov-fail-under=80 表示如果覆盖率低于 80%，则 exit_code 非 0
        # -x 表示遇到第一个测试失败就停止
        exec_result = container.exec_run(
            cmd="pytest test_main.py -v -x --cov=main --cov-fail-under=80",
            workdir="/workspace",
            user="nobody"
        )
        
        print(f"⏱️ 流水线执行总耗时: {int((time.time() - t2)*1000)} ms")
        
        # 统一返回结果，不管是静态报错、测试报错还是覆盖率不足，都会带上完整日志
        return exec_result.exit_code == 0, exec_result.output.decode('utf-8'), updated_code, updated_test_code

    except Exception as e:
        return False, f"沙箱执行异常: {str(e)}", updated_code, updated_test_code
    finally:
        if container:
            try: 
                # 确保这里不会抛出异常卡住
                pool.release(container)
            except Exception as e:
                print(f"⚠️ 释放容器失败: {e}")
        shutil.rmtree(deps_dir, ignore_errors=True)