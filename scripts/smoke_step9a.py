#!/usr/bin/env python3
"""Step 9a 快速冒烟（零 LLM 成本）：
- 项目级分布式锁互斥 + token 安全释放
- 幂等键 lifecycle
- Checkpoint CAS 冲突检测（真 Redis，测试后清理）

需 Redis（db=1）可用。
"""
import os
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import redis  # noqa: E402

from locks import LockTimeoutError, RedisProjectLock  # noqa: E402
from idempotency import (  # noqa: E402
    check_idempotency,
    compute_idempotency_key,
    register_idempotency,
    release_idempotency,
)
from state_store import cas_set_state  # noqa: E402


def _cleanup_keys(rc, keys):
    for k in keys:
        try:
            rc.delete(k)
        except Exception:
            pass


def main() -> int:
    rc = redis.Redis(host="localhost", port=6379, db=1, decode_responses=True)
    try:
        if rc.ping() is not True:
            print("❌ Redis 不可用")
            return 2
    except Exception as e:
        print(f"❌ Redis 连接失败: {e}")
        return 2

    suffix = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
    project = f"smoke_project_{suffix}"
    lock_key = f"project_lock:{project}"

    idem_req = f"smoke_req_{suffix}"
    idem_key = compute_idempotency_key(idem_req, "smoke_project", "existing")
    idem_redis_key = f"idem:{idem_key}"

    cas_key = f"agent_state:smoke_cas_{suffix}"

    try:
        # ---------------- 1) 分布式锁互斥 ----------------
        print("\n[1/3] 分布式锁互斥演示")
        l1 = RedisProjectLock(rc, project, ttl_ms=5000, wait_timeout=1)
        l1.acquire()
        assert rc.get(lock_key) == l1.token
        print("✅ l1 acquired")

        l2 = RedisProjectLock(rc, project, ttl_ms=5000, wait_timeout=1)
        blocked = False
        try:
            l2.acquire()
        except LockTimeoutError:
            blocked = True
        if not blocked:
            print("❌ l2 不应成功")
            l1.release()
            return 1
        print("✅ l2 被正确阻塞（互斥生效）")

        # token 安全：l2 的 token 不能删 l1 的锁（走 CAS 语义）
        if hasattr(l2, "_cas_delete_if_token"):
            deleted = l2._cas_delete_if_token()
            assert deleted is False
        assert rc.get(lock_key) == l1.token
        print("✅ token 安全：错误持有者无法删除锁")

        l1.release()
        assert rc.get(lock_key) is None
        print("✅ l1 released")

        l3 = RedisProjectLock(rc, project, ttl_ms=5000, wait_timeout=1)
        l3.acquire()
        l3.release()
        print("✅ l3 acquired after release")

        # ---------------- 2) 幂等 lifecycle ----------------
        print("\n[2/3] 幂等键 lifecycle")
        assert check_idempotency(rc, idem_key) is None
        register_idempotency(rc, idem_key, "smoke_task_1", ttl=60)
        assert check_idempotency(rc, idem_key) == "smoke_task_1"
        assert rc.get(idem_redis_key) == "smoke_task_1"
        release_idempotency(rc, idem_key)
        assert check_idempotency(rc, idem_key) is None
        print("✅ register -> hit -> release 正常")

        # ---------------- 3) Checkpoint CAS ----------------
        print("\n[3/3] Checkpoint CAS 冲突检测")
        s0 = {"phase": "PLANNING", "version": 0}
        ok1, v1 = cas_set_state(rc, cas_key, s0)
        assert ok1 is True and v1 == 1
        print("✅ 首次写成功 version=1")

        # 用旧 version 0 再写 → 应冲突
        ok2, _ = cas_set_state(rc, cas_key, {"phase": "FIXING", "version": 0})
        assert ok2 is False
        print("✅ 旧 version 写冲突被拒绝")

        # 用最新 version 1 写 → 成功
        ok3, v3 = cas_set_state(rc, cas_key, {"phase": "EVALUATING", "version": 1})
        assert ok3 is True and v3 == 2
        print("✅ 最新 version 写成功 version=2")

        print("\n✅ Step 9a smoke 全部通过")
        return 0
    finally:
        _cleanup_keys(rc, [lock_key, idem_redis_key, cas_key])


if __name__ == "__main__":
    sys.exit(main())