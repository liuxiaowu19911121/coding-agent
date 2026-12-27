# tools/dag.py
from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_SUBTASKS = 5
DECOMPOSER_RESERVE_RATIO = 0.15
MIN_PER_SUBTASK_TOKENS = 1000

_ID_RE = re.compile(r"^st\d+$")
_BUDGET_FIELDS = (
    "max_input_tokens",
    "max_output_tokens",
    "max_duration_ms",
    "max_sandbox_seconds",
)


@dataclass
class Subtask:
    id: str
    description: str
    depends_on: list[str] = field(default_factory=list)
    target_files: list[str] = field(default_factory=list)
    acceptance: str = ""
    budget: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "description": self.description,
            "depends_on": list(self.depends_on),
            "target_files": list(self.target_files),
            "acceptance": self.acceptance,
            "budget": dict(self.budget),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Subtask":
        return cls(
            id=str(d.get("id", "")),
            description=str(d.get("description", "")),
            depends_on=list(d.get("depends_on") or []),
            target_files=list(d.get("target_files") or []),
            acceptance=str(d.get("acceptance", "")),
            budget=dict(d.get("budget") or {}),
        )


@dataclass
class SubtaskDAG:
    subtasks: list[Subtask] = field(default_factory=list)
    parent_acceptance: str = ""
    reasoning: str = ""

    def to_dict(self) -> dict:
        return {
            "subtasks": [s.to_dict() for s in self.subtasks],
            "parent_acceptance": self.parent_acceptance,
            "reasoning": self.reasoning,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SubtaskDAG":
        return cls(
            subtasks=[Subtask.from_dict(x) for x in (d.get("subtasks") or [])],
            parent_acceptance=str(d.get("parent_acceptance", "")),
            reasoning=str(d.get("reasoning", "")),
        )


def _is_valid_target_path(p: str) -> tuple[bool, str]:
    if not isinstance(p, str) or not p:
        return False, "empty path"
    if p.startswith("/") or "\\" in p or "\x00" in p:
        return False, f"illegal path: {p!r}"
    parts = p.split("/")
    if ".." in parts or "." in parts:
        return False, f"path traversal: {p!r}"
    if "contracts.py" in p:
        return False, f"contracts.py immutable: {p!r}"
    if not (p.startswith("src/") or p.startswith("tests/")):
        return False, f"target must be under src/ or tests/: {p!r}"
    if not p.endswith(".py"):
        return False, f"target must be .py: {p!r}"
    return True, ""


def _subtasks_of(dag) -> list[Subtask]:
    if isinstance(dag, SubtaskDAG):
        return dag.subtasks
    return [Subtask.from_dict(x) for x in ((dag or {}).get("subtasks") or [])]


def topo_sort(dag) -> list[str] | None:
    """按 depends_on 拓扑排序，返回 id 序列；有环返回 None。"""
    subtasks = _subtasks_of(dag)
    indeg: dict[str, int] = {s.id: 0 for s in subtasks}
    children: dict[str, list[str]] = {s.id: [] for s in subtasks}
    for s in subtasks:
        for dep in s.depends_on:
            if dep not in indeg:
                return None
            indeg[s.id] += 1
            children[dep].append(s.id)

    order_idx = {s.id: i for i, s in enumerate(subtasks)}
    ready = sorted([sid for sid, d in indeg.items() if d == 0], key=lambda x: order_idx[x])
    out: list[str] = []
    while ready:
        cur = ready.pop(0)
        out.append(cur)
        newly = []
        for ch in children[cur]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                newly.append(ch)
        if newly:
            newly.sort(key=lambda x: order_idx[x])
            ready.extend(newly)
            ready.sort(key=lambda x: order_idx[x])

    if len(out) != len(indeg):
        return None
    return out


def validate_dag(dag) -> tuple[bool, str]:
    """校验 DAG 结构与冲突。返回 (ok, reason)。"""
    if isinstance(dag, SubtaskDAG):
        d = dag.to_dict()
    elif isinstance(dag, dict):
        d = dag
    else:
        return False, "dag must be dict"

    subs_raw = d.get("subtasks")
    if not isinstance(subs_raw, list):
        return False, "subtasks must be list"
    if len(subs_raw) == 0:
        return False, "no_split"
    if len(subs_raw) > MAX_SUBTASKS:
        return False, f"too many subtasks: {len(subs_raw)} > {MAX_SUBTASKS}"

    ids: list[str] = []
    for s in subs_raw:
        if not isinstance(s, dict):
            return False, "subtask must be dict"
        sid = s.get("id")
        if not isinstance(sid, str) or not _ID_RE.match(sid):
            return False, f"invalid subtask id: {sid!r}"
        ids.append(sid)
        desc = s.get("description")
        if not isinstance(desc, str) or not desc.strip():
            return False, f"subtask {sid} has empty description"
        deps = s.get("depends_on") or []
        if not isinstance(deps, list):
            return False, f"subtask {sid} depends_on must be list"
        tfs = s.get("target_files") or []
        if not isinstance(tfs, list):
            return False, f"subtask {sid} target_files must be list"
        for p in tfs:
            ok, reason = _is_valid_target_path(p)
            if not ok:
                return False, f"subtask {sid} bad target_file {p!r}: {reason}"

    if len(set(ids)) != len(ids):
        return False, "duplicate subtask id"

    idset = set(ids)
    for s in subs_raw:
        sid = s["id"]
        for dep in (s.get("depends_on") or []):
            if dep == sid:
                return False, f"subtask {sid} depends on itself"
            if dep not in idset:
                return False, f"subtask {sid} depends on unknown {dep!r}"

    if topo_sort(d) is None:
        return False, "cycle detected in depends_on"

    # 冲突检测：无依赖关系（含传递）的子任务不能共享 target_files
    dag_obj = SubtaskDAG.from_dict(d)
    by_id = {s.id: s for s in dag_obj.subtasks}
    trans: dict[str, set[str]] = {}

    def _ancestors(sid: str) -> set[str]:
        if sid in trans:
            return trans[sid]
        acc: set[str] = set()
        for dep in by_id[sid].depends_on:
            acc.add(dep)
            acc |= _ancestors(dep)
        trans[sid] = acc
        return acc

    for s in dag_obj.subtasks:
        _ancestors(s.id)

    for i, a in enumerate(dag_obj.subtasks):
        for b in dag_obj.subtasks[i + 1:]:
            inter = set(a.target_files) & set(b.target_files)
            if not inter:
                continue
            related = (b.id in trans[a.id]) or (a.id in trans[b.id])
            if not related:
                return False, (
                    f"subtasks {a.id} and {b.id} share target_files {sorted(inter)} "
                    f"without dependency relation"
                )

    return True, ""


def split_budget(parent_budget: dict, subtask_ids: list[str]) -> dict[str, dict] | None:
    """按 15% 预留 + 均分切分子任务预算。

    - 父预算全 0（不限）→ 子任务全 0
    - tokens 子预算低于 MIN_PER_SUBTASK_TOKENS → 返回 None（调用方 fallback 单流程）
    """
    if not subtask_ids:
        return None
    n = len(subtask_ids)
    pb = {f: int((parent_budget or {}).get(f) or 0) for f in _BUDGET_FIELDS}

    if all(v == 0 for v in pb.values()):
        return {sid: {f: 0 for f in _BUDGET_FIELDS} for sid in subtask_ids}

    usable: dict[str, int] = {}
    for f in _BUDGET_FIELDS:
        v = pb[f]
        if v == 0:
            usable[f] = 0
            continue
        per = int(v * (1.0 - DECOMPOSER_RESERVE_RATIO)) // n
        if f in ("max_input_tokens", "max_output_tokens") and per < MIN_PER_SUBTASK_TOKENS:
            return None
        usable[f] = per

    return {sid: dict(usable) for sid in subtask_ids}