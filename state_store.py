# state_store.py
"""Checkpoint CAS 写入（基于 Redis WATCH/MULTI）。

语义：
- state_dict 必须带 "version" 字段（缺失默认 0）
- 当前存储的 version 与 expected 不一致 → 冲突，返回 (False, expected)
- 成功写入后 version += 1，返回 (True, new_version)
- key 不存在时允许首次写入（version 0 → 1）
"""
import json

import redis


def cas_set_state(
    rc: redis.Redis,
    key: str,
    state_dict: dict,
) -> tuple[bool, int]:
    """CAS 写入 Checkpoint。返回 (success, new_version)。"""
    expected = int(state_dict.get("version", 0))

    with rc.pipeline() as pipe:
        try:
            pipe.watch(key)
            raw = pipe.get(key)
            if raw:
                try:
                    cur = json.loads(raw)
                except json.JSONDecodeError:
                    pipe.unwatch()
                    return False, expected
                if int(cur.get("version", 0)) != expected:
                    pipe.unwatch()
                    return False, expected

            pipe.multi()
            new_dict = dict(state_dict)
            new_dict["version"] = expected + 1
            pipe.set(key, json.dumps(new_dict, ensure_ascii=False))
            pipe.execute()
            return True, expected + 1

        except redis.WatchError:
            return False, expected