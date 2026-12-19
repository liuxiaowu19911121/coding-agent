#!/usr/bin/env python3
"""Step 9a 快速冒烟：验证项目锁 + 幂等（不依赖 LLM，用 Redis 直测）。"""
import sys
import redis
from locks import RedisProjectLock, LockTimeoutError

def main() -> int:
    rc = redis.Redis(host="localhost", port=6379, db=1, decode_responses=True)
    if rc.ping() is not True:
        print("❌ Redis 不可用")
        return 2

    l1 = RedisProjectLock(rc, "smoke_project", ttl_ms=5000, wait_timeout=1)
    l1.acquire()
    print("✅ l1 acquired")

    l2 = RedisProjectLock(rc, "smoke_project", ttl_ms=5000, wait_timeout=1)
    try:
        l2.acquire()
        print("❌ l2 不应成功")
        l1.release()
        return 1
    except LockTimeoutError:
        print("✅ l2 被正确阻塞（互斥生效）")

    l1.release()
    print("✅ l1 released")

    # 释放后 l3 可拿
    l3 = RedisProjectLock(rc, "smoke_project", ttl_ms=5000, wait_timeout=1)
    l3.acquire()
    l3.release()
    print("✅ l3 acquired after release")
    return 0

if __name__ == "__main__":
    sys.exit(main())