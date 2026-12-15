# warm_pool.py
import atexit
import os                       # 🌟 新增
import docker
import queue
import threading
import time

# 🌟 新增：workspace 挂载根（host 侧）
WORKSPACE_HOST_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")
WORKSPACE_CONTAINER_ROOT = "/host_workspaces"

class WarmPoolManager:
    def __init__(self, image_name: str, pool_size: int = 2):
        self.client = docker.from_env()

        try:
            old_containers = self.client.containers.list(all=True, filters={"label": "managed_by=agent_warm_pool"})
            if old_containers:
                print(f"⚠️ 发现 {len(old_containers)} 个历史遗留的僵尸容器，正在清理...")
                for c in old_containers:
                    c.remove(force=True)
        except Exception:
            pass

        self.image_name = image_name
        self.pool = queue.Queue(maxsize=pool_size)
        self.pool_size = pool_size
        self.lock = threading.Lock()

        # 🌟 新增：确保挂载根存在且 nobody(65534) 可读写
        os.makedirs(WORKSPACE_HOST_ROOT, exist_ok=True)
        try:
            os.chown(WORKSPACE_HOST_ROOT, 65534, 65534)
        except (PermissionError, OSError):
            pass
        try:
            os.chmod(WORKSPACE_HOST_ROOT, 0o777)  # 兜底（比如 Windows/rootless docker）
        except OSError:
            pass

        atexit.register(self.cleanup)

        print(f"🔥 初始化 Warm Pool (目标容量: {pool_size})...")
        for _ in range(pool_size):
            container = self._create_warm_container()
            self.pool.put(container)
        print("✅ Warm Pool 初始化完成！")

    def _create_warm_container(self):
        try:
            self.client.images.get(self.image_name)
        except docker.errors.ImageNotFound:
            print(f"⬇️ 正在拉取基础镜像 {self.image_name}...")
            self.client.images.pull(self.image_name)

        container = self.client.containers.create(
            image=self.image_name,
            command="tail -f /dev/null",
            mem_limit="512m",
            network_disabled=True,
            cap_drop=["ALL"],
            user="nobody",
            working_dir="/workspace",
            # 🌟 新增：挂载 workspace 根目录（存量项目用）
            volumes={
                WORKSPACE_HOST_ROOT: {"bind": WORKSPACE_CONTAINER_ROOT, "mode": "rw"},
            },
            labels={"managed_by": "agent_warm_pool"},
        )
        container.start()
        container.exec_run("mkdir -p /workspace /tmp/wheels && chmod 777 /workspace /tmp/wheels", user="root")
        return container

    # acquire / release / cleanup 与原文完全一致，不改
    def acquire(self, timeout: int = 10):
        try:
            return self.pool.get(timeout=timeout)
        except queue.Empty:
            print("⚠️ 预热池已空，触发扩容创建新容器...")
            return self._create_warm_container()

    def release(self, container):
        try:
            # 只清 /workspace（绿地临时区），不动 /host_workspaces
            container.exec_run("find /workspace -mindepth 1 -delete", user="root")
            container.exec_run("rm -rf /tmp/wheels /tmp/mypy_cache", user="root")  # 🌟 加 /tmp/mypy_cache
            if self.pool.full():
                container.remove(force=True)
            else:
                self.pool.put(container)
        except Exception as e:
            print(f"⚠️ 回收容器失败，直接销毁: {e}")
            try:
                container.remove(force=True)
            except Exception:
                pass

    def cleanup(self):
        print("🧹 Worker 正在退出，开始销毁 Warm Pool 中的容器...")
        while not self.pool.empty():
            try:
                container = self.pool.get_nowait()
                container.remove(force=True)
            except Exception:
                pass
        print("✅ 容器清理完毕。")

pool_manager = None

def init_pool(image_name: str, pool_size: int = 2):
    global pool_manager
    if pool_manager is None:
        pool_manager = WarmPoolManager(image_name, pool_size)

def get_pool():
    return pool_manager