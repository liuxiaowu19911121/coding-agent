# locks.py
"""项目级 Redis 分布式锁。

关键设计：
- SET NX PX 原子抢占（避免 GET-then-SET 竞态）
- value 用随机 token，释放走 Lua 校验（防止锁被抢后被旧持有者误删）
- watchdog 后台线程续期（避免长任务锁过期脑裂）
- 所有操作均幂等，release 可安全多次调用
"""
import threading
import time
import uuid

import redis

_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
else
    return 0
end
"""

_RENEW_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
else
    return 0
end
"""


class LockTimeoutError(RuntimeError):
    """等待项目锁超时。"""


class RedisProjectLock:
    def __init__(
        self,
        redis_client: redis.Redis,
        project_id: str,
        ttl_ms: int = 1_800_000,
        wait_timeout: int = 120,
    ):
        self.redis = redis_client
        self.key = f"project_lock:{project_id}"
        self.ttl_ms = ttl_ms
        self.wait_timeout = wait_timeout
        self.token = uuid.uuid4().hex
        self._renewer: threading.Thread | None = None
        self._stop = threading.Event()
        self._held = False

    def acquire(self):
        deadline = time.time() + self.wait_timeout
        while True:
            # SET key token NX PX ttl —— 原子
            if self.redis.set(self.key, self.token, nx=True, px=self.ttl_ms):
                self._held = True
                self._start_renewer()
                return
            if time.time() >= deadline:
                raise LockTimeoutError(
                    f"等待项目锁超时（{self.wait_timeout}s）: {self.key}"
                )
            time.sleep(0.5)

    def _start_renewer(self):
        def _run():
            # 每 ttl/3 续期一次（留足重试空间）
            interval = max(1.0, self.ttl_ms / 3000.0)
            while not self._stop.wait(interval):
                try:
                    self.redis.eval(_RENEW_LUA, 1, self.key, self.token, self.ttl_ms)
                except Exception:
                    # 续期失败不中断主流程；锁过期会被其他 worker 抢，属预期安全兜底
                    pass

        self._renewer = threading.Thread(target=_run, daemon=True)
        self._renewer.start()

    def release(self):
        if not self._held:
            return
        self._stop.set()
        try:
            self.redis.eval(_RELEASE_LUA, 1, self.key, self.token)
        finally:
            self._held = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()