# idempotency.py
"""任务幂等键 + 结果存储。

语义：
- 幂等键 = sha256(mode | project_id | requirement)
- 提交任务时：已有键 → 命中结果直接返回，命中执行中返回 PENDING + 已有 task_id
- 执行中：先 register，成功 keep，失败 release（允许重试）
"""
import hashlib
import json

import redis


def compute_idempotency_key(
    requirement: str,
    project_id: str | None,
    mode: str,
) -> str:
    raw = f"{mode}|{project_id or ''}|{requirement.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def check_idempotency(rc: redis.Redis, key: str) -> str | None:
    return rc.get(f"idem:{key}")


def register_idempotency(rc: redis.Redis, key: str, task_id: str, ttl: int = 3600):
    rc.set(f"idem:{key}", task_id, ex=ttl)


def keep_idempotency(rc: redis.Redis, key: str, ttl: int = 3600):
    rc.expire(f"idem:{key}", ttl)


def release_idempotency(rc: redis.Redis, key: str):
    rc.delete(f"idem:{key}")


def save_task_result(rc: redis.Redis, task_id: str, result: dict, ttl: int = 3600):
    rc.set(f"task_result:{task_id}", json.dumps(result, ensure_ascii=False), ex=ttl)


def get_task_result(rc: redis.Redis, task_id: str) -> dict | None:
    raw = rc.get(f"task_result:{task_id}")
    return json.loads(raw) if raw else None