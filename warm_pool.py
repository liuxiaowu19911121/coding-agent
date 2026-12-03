# warm_pool.py
import atexit
import docker
import queue
import threading
import time

class WarmPoolManager:
    def __init__(self, image_name: str, pool_size: int = 2):
        self.client = docker.from_env()

        # 🌟 启动自检：清理上次异常退出留下的僵尸容器
        try:
            old_containers = self.client.containers.list(all=True, filters={"label": "managed_by=agent_warm_pool"})
            if old_containers:
                print(f"⚠️ 发现 {len(old_containers)} 个历史遗留的僵尸容器，正在清理...")
                for c in old_containers:
                    c.remove(force=True)
        except Exception as e:
            pass

        self.image_name = image_name
        self.pool = queue.Queue(maxsize=pool_size)
        self.pool_size = pool_size
        self.lock = threading.Lock()

        # 🌟 注册退出时的清理钩子
        atexit.register(self.cleanup)
        
        print(f"🔥 初始化 Warm Pool (目标容量: {pool_size})...")
        for _ in range(pool_size):
            container = self._create_warm_container()
            self.pool.put(container)
        print("✅ Warm Pool 初始化完成！")

    def _create_warm_container(self):
        """创建一个带有常驻进程的容器，保持运行状态"""
        try:
            self.client.images.get(self.image_name)
        except docker.errors.ImageNotFound:
            print(f"⬇️ 正在拉取基础镜像 {self.image_name}...")
            self.client.images.pull(self.image_name)

        container = self.client.containers.create(
            image=self.image_name,
            command="tail -f /dev/null", # 保持容器常驻
            mem_limit="512m",
            network_disabled=True,
            cap_drop=["ALL"],
            user="nobody",
            working_dir="/workspace",
            labels={"managed_by": "agent_warm_pool"}, # 🌟 打上专属标签
        )
        container.start()
        # 确保工作目录存在且权限正确
        container.exec_run("mkdir -p /workspace /tmp/wheels && chmod 777 /workspace /tmp/wheels", user="root")
        return container

    def acquire(self, timeout: int = 10):
        """从池中获取一个容器"""
        try:
            return self.pool.get(timeout=timeout)
        except queue.Empty:
            # 如果池子空了（且一直在 maxsize 限制内），临时创建一个
            print("⚠️ 预热池已空，触发扩容创建新容器...")
            return self._create_warm_container()

    def release(self, container):
        """清理环境并将容器放回池中"""
        try:
            # 🌟 核心：强力清理上一轮的垃圾数据，防止污染
            container.exec_run("rm -rf /workspace/* /workspace/.[!.]* /workspace/..?*", user="root")
            container.exec_run("rm -rf /tmp/wheels/*", user="root")
            
            if self.pool.full():
                # 池子满了，多余的直接销毁（缩容）
                container.remove(force=True)
            else:
                self.pool.put(container)
        except Exception as e:
            print(f"⚠️ 回收容器失败，直接销毁: {e}")
            try: container.remove(force=True)
            except: pass

    def cleanup(self):
        """退出时销毁所有池中容器"""
        print("🧹 Worker 正在退出，开始销毁 Warm Pool 中的容器...")
        while not self.pool.empty():
            try:
                container = self.pool.get_nowait()
                container.remove(force=True)
            except Exception as e:
                pass
        print("✅ 容器清理完毕。")

# 🌟 全局单例：在 Celery 启动时初始化
pool_manager = None

def init_pool(image_name: str, pool_size: int = 2):
    global pool_manager
    if pool_manager is None:
        pool_manager = WarmPoolManager(image_name, pool_size)

def get_pool():
    return pool_manager