# tests/test_step9a.py
import json

import pytest

from locks import LockTimeoutError, RedisProjectLock
from idempotency import (
    check_idempotency,
    compute_idempotency_key,
    get_task_result,
    register_idempotency,
    release_idempotency,
    save_task_result,
)
from state_store import cas_set_state

try:
    import fakeredis
except ImportError:
    fakeredis = None

pytestmark = pytest.mark.skipif(fakeredis is None, reason="fakeredis 未安装")


@pytest.fixture
def rc():
    return fakeredis.FakeRedis(decode_responses=True)


# ---------------------------------------------------------------- locks
def test_lock_acquire_release(rc):
    lock = RedisProjectLock(rc, "p1", ttl_ms=5000, wait_timeout=1)
    lock.acquire()
    assert rc.get("project_lock:p1") == lock.token
    lock.release()
    assert rc.get("project_lock:p1") is None


def test_lock_mutual_exclusion_and_token_safety(rc):
    l1 = RedisProjectLock(rc, "p1", ttl_ms=5000, wait_timeout=1)
    l1.acquire()

    l2 = RedisProjectLock(rc, "p1", ttl_ms=5000, wait_timeout=1)
    with pytest.raises(LockTimeoutError):
        l2.acquire()

    # l2 的 token 无法释放 l1 的锁
    res = rc.eval(
        "if redis.call('GET',KEYS[1])==ARGV[1] then "
        "return redis.call('DEL',KEYS[1]) else return 0 end",
        1, "project_lock:p1", l2.token,
    )
    assert res == 0
    assert rc.get("project_lock:p1") == l1.token

    l1.release()
    assert rc.get("project_lock:p1") is None


def test_lock_release_twice_is_idempotent(rc):
    lock = RedisProjectLock(rc, "p1", ttl_ms=5000, wait_timeout=1)
    lock.acquire()
    lock.release()
    lock.release()  # 不应抛异常
    assert rc.get("project_lock:p1") is None


# ------------------------------------------------------------ idempotency
def test_idempotency_lifecycle(rc):
    k = compute_idempotency_key("req A", "p1", "existing")
    assert check_idempotency(rc, k) is None

    register_idempotency(rc, k, "task1")
    assert check_idempotency(rc, k) == "task1"

    release_idempotency(rc, k)
    assert check_idempotency(rc, k) is None


def test_idempotency_key_varies_by_input():
    k1 = compute_idempotency_key("req", "p1", "existing")
    k2 = compute_idempotency_key("req", "p2", "existing")
    k3 = compute_idempotency_key("req", None, "greenfield")
    k4 = compute_idempotency_key("req ", "p1", "existing")  # strip 后等价
    assert k1 != k2 != k3
    assert k1 == k4
    assert len({k1, k2, k3}) == 3


def test_task_result_storage(rc):
    save_task_result(rc, "task1", {"status": "SUCCESS", "files": {"a.py": "x"}})
    r = get_task_result(rc, "task1")
    assert r == {"status": "SUCCESS", "files": {"a.py": "x"}}
    assert get_task_result(rc, "task_missing") is None


# ------------------------------------------------------------------- CAS
def test_cas_first_write(rc):
    key = "agent_state:t1"
    s = {"phase": "PLANNING", "version": 0}
    ok, new_v = cas_set_state(rc, key, s)
    assert ok is True
    assert new_v == 1
    stored = json.loads(rc.get(key))
    assert stored["version"] == 1
    assert stored["phase"] == "PLANNING"


def test_cas_conflict_detected(rc):
    key = "agent_state:t2"
    cas_set_state(rc, key, {"phase": "PLANNING", "version": 0})

    # 用旧 version 再写 → 冲突
    ok, new_v = cas_set_state(rc, key, {"phase": "PLANNING", "version": 0})
    assert ok is False
    assert new_v == 0


def test_cas_sequential_writes(rc):
    key = "agent_state:t3"
    ok, v1 = cas_set_state(rc, key, {"phase": "PLANNING", "version": 0})
    assert ok and v1 == 1

    ok, v2 = cas_set_state(rc, key, {"phase": "EVALUATING", "version": 1})
    assert ok and v2 == 2

    stored = json.loads(rc.get(key))
    assert stored["phase"] == "EVALUATING"
    assert stored["version"] == 2


def test_cas_handles_legacy_state_without_version(rc):
    """旧版 checkpoint 没有 version 字段 → 视为 0，允许首次 CAS。"""
    key = "agent_state:t4"
    rc.set(key, json.dumps({"phase": "PLANNING"}))  # 无 version

    ok, new_v = cas_set_state(rc, key, {"phase": "PLANNING", "version": 0})
    assert ok and new_v == 1