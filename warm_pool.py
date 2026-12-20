# warm_pool.py
import atexit
import os
import queue
import threading
import time

import docker

WORKSPACE_HOST_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")
WORKSPACE_CONTAINER_ROOT = "/host_workspaces"

# 🌟 9b: 容器强配额（可用环境变量覆盖）
CONTAINER_MEM_LIMIT = os.getenv("SANDBOX_MEM_LIMIT", "512m")
CONTAINER_NANO_CPUS = int(os.getenv("SANDBOX_NANO_CPUS", "1000000000"))   # 1 CPU
CONTAINER_PIDS_LIMIT = int(os.getenv("SANDBOX_PIDS_LIMIT", "128"))         # fork bomb 防护
CONTAINER_TMPFS_SIZE = os.getenv("SANDBOX_TMPFS_SIZE", "128m")
MAX_REUSE_PER_CONTAINER = int(os.getenv("SANDBOX_MAX_REUSE", "50"))
ACQUIRE_TIMEOUT = int(os.getenv("SANDBOX_ACQUIRE_TIMEOUT", "10"))


class WarmPoolManager:
    def __init__(self, image_name: str, pool_size: int = 2):
        self.client = docker.from_env()

        try:
            old_containers = self.client.containers.list(
                all=True, filters={"label": "managed_by=agent_warm_pool"}
            )
            if old_containers:
                print(f"⚠️ 发现 {len(old_containers)} 个历史遗留的僵尸容器，正在清理...")
                for c in old_containers:
                    try:
                        c.remove(force=True)
                    except Exception as e:
                        print(f"⚠️ 清理僵尸容器失败: {e}")
        except Exception:
            pass

        self.image_name = image_name
        self.pool = queue.Queue(maxsize=pool_size)
        self.pool_size = pool_size
        self.lock = threading.Lock()
        self._reuse_count: dict[str, int] = {}

        os.makedirs(WORKSPACE_HOST_ROOT, exist_ok=True)
        try:
            os.chown(WORKSPACE_HOST_ROOT, 65534, 65534)
        except (PermissionError, OSError):
            pass
        try:
            os.chmod(WORKSPACE_HOST_ROOT, 0o777)
        except OSError:
            pass

        atexit.register(self.cleanup)

        print(
            f"🔥 初始化 Warm Pool (容量={pool_size}, "
            f"mem={CONTAINER_MEM_LIMIT}, cpus={CONTAINER_NANO_CPUS / 1e9:.2f}, "
            f"pids={CONTAINER_PIDS_LIMIT}, tmpfs={CONTAINER_TMPFS_SIZE})..."
        )
        for _ in range(pool_size):
            try:
                container = self._create_warm_container()
                if container:
                    self.pool.put(container)
            except Exception as e:
                print(f"⚠️ 初始化容器失败: {e}")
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
            # 🌟 9b 强配额
            mem_limit=CONTAINER_MEM_LIMIT,
            memswap_limit=CONTAINER_MEM_LIMIT,        # 禁用 swap
            nano_cpus=CONTAINER_NANO_CPUS,            # 1 CPU
            pids_limit=CONTAINER_PIDS_LIMIT,          # fork bomb 防护
            network_disabled=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            user="nobody",
            working_dir="/workspace",
            tmpfs={"/tmp": f"size={CONTAINER_TMPFS_SIZE}"},   # /tmp 独立 tmpfs
            volumes={
                WORKSPACE_HOST_ROOT: {"bind": WORKSPACE_CONTAINER_ROOT, "mode": "rw"},
            },
            labels={"managed_by": "agent_warm_pool"},
        )
        container.start()
        # 初始化 workspace/tmp 权限（/tmp 是 tmpfs，需要显式 777）
        # 🌟 9b-fix2: /workspace 由 runc 以 nobody 身份创建，归 nobody 所有，
        # nobody 天然 rwx，无需 chmod；cap_drop=ALL 下 root 无 CAP_FOWNER，
        # chmod nobody 的目录会 Operation not permitted。
        # 只初始化 root 自己拥有的 /tmp/wheels 与 tmpfs 的 /tmp。
        container.exec_run(
            ["timeout", "10", "sh", "-c",
             "mkdir -p /workspace /var/tmp/wheels && "
             "chmod 1777 /tmp && chmod 777 /var/tmp/wheels"],
            user="root",
        )
        return container

    def _is_healthy(self, container) -> bool:
        try:
            container.reload()
            if container.status != "running":
                return False
            res = container.exec_run(["timeout", "3", "true"], user="nobody")
            return res.exit_code == 0
        except Exception:
            return False

    def _destroy(self, container):
        try:
            container.remove(force=True)
        except Exception:
            pass
        self._reuse_count.pop(container.id, None)

    def acquire(self, timeout: int = ACQUIRE_TIMEOUT):
        # 🌟 9b: 先取健康的；不健康就销毁
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                container = self.pool.get(timeout=1)
            except queue.Empty:
                continue
            if self._is_healthy(container):
                return container
            print(f"⚠️ 容器 {container.id[:12]} 不健康，销毁并重建")
            self._destroy(container)

        print("⚠️ 预热池已空，触发扩容创建新容器...")
        return self._create_warm_container()

    def release(self, container):
        if container is None:
            return
        try:
            # 🌟 9b: 完整清理——/workspace 与 /tmp 全清（/tmp 是 tmpfs，重挂更干净）
            # /workspace 归 nobody，必须以 nobody 清理（root 无 CAP_DAC_OVERRIDE 删不掉）
            # /workspace 归 nobody，以 nobody 清理
            container.exec_run(
                ["timeout", "10", "sh", "-c", "find /workspace -mindepth 1 -delete"],
                user="nobody",
            )
            # /var/tmp/wheels 归 root，只清内容保留目录（overlayfs，put_archive 可访问）
            container.exec_run(
                ["timeout", "10", "sh", "-c",
                 "find /var/tmp/wheels -mindepth 1 -delete"],
                user="root",
            )
            # /tmp 是 tmpfs，全清（nobody 属主）
            container.exec_run(
                ["timeout", "10", "sh", "-c", "find /tmp -mindepth 1 -delete"],
                user="nobody",
            )

            # 🌟 9b: 复用计数，达上限销毁重建
            cid = container.id
            count = self._reuse_count.get(cid, 0) + 1
            self._reuse_count[cid] = count
            if count >= MAX_REUSE_PER_CONTAINER:
                print(f"♻️ 容器 {cid[:12]} 达复用上限 {MAX_REUSE_PER_CONTAINER}，销毁重建")
                self._destroy(container)
                try:
                    fresh = self._create_warm_container()
                    if fresh and not self.pool.full():
                        self.pool.put(fresh)
                except Exception as e:
                    print(f"⚠️ 补充新容器失败: {e}")
                return

            if self.pool.full():
                self._destroy(container)
            else:
                self.pool.put(container)
        except Exception as e:
            print(f"⚠️ 回收容器失败，直接销毁: {e}")
            self._destroy(container)

    def cleanup(self):
        print("🧹 Worker 正在退出，开始销毁 Warm Pool 中的容器...")
        while not self.pool.empty():
            try:
                container = self.pool.get_nowait()
                self._destroy(container)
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