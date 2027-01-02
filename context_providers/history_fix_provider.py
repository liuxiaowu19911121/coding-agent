# context_providers/history_fix_provider.py
from __future__ import annotations

import json
import os

from context_providers.base import (
    ContextItem,
    SearchQuery,
    SearchResult,
    estimate_tokens,
)

DEFAULT_TRACES_DIR = os.path.join(
    os.path.expanduser("~/.coding_agent_cache"), "traces"
)
DEFAULT_INDEX_PATH = os.path.join(
    os.path.expanduser("~/.coding_agent_cache"), "context_index", "history_fix.jsonl"
)


def _index_path() -> str:
    return os.getenv("HISTORY_FIX_INDEX_PATH", DEFAULT_INDEX_PATH)


def _traces_dir() -> str:
    return os.getenv("HISTORY_FIX_TRACES_DIR", DEFAULT_TRACES_DIR)


class HistoryFixProvider:
    name = "history_fix"

    def __init__(self, index_path: str | None = None, traces_dir: str | None = None):
        self._index_path = index_path or _index_path()
        self._traces_dir = traces_dir or _traces_dir()
        self._entries: list[dict] = []
        self._loaded = False

    def is_loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        self._entries = []
        if os.path.isfile(self._index_path):
            with open(self._index_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self._entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        self._loaded = True

    def rebuild_index(self) -> int:
        """从 traces_dir 重建索引。返回写入条数。"""
        os.makedirs(os.path.dirname(os.path.abspath(self._index_path)), exist_ok=True)
        entries: list[dict] = []
        if os.path.isdir(self._traces_dir):
            for fname in sorted(os.listdir(self._traces_dir)):
                if not fname.endswith(".json") or fname.startswith("_"):
                    continue
                fpath = os.path.join(self._traces_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as fp:
                        payload = json.load(fp)
                except Exception:
                    continue
                if not isinstance(payload, dict):
                    continue
                tid = str(payload.get("task_id") or fname[:-5])
                if "::" in tid:
                    continue  # 子任务 trace 跳过，父任务条目已覆盖
                entries.extend(self._entries_from_trace(payload))
        with open(self._index_path, "w", encoding="utf-8") as out:
            for entry in entries:
                out.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._loaded = False
        return len(entries)

    @staticmethod
    def _entries_from_trace(payload: dict) -> list[dict]:
        entries: list[dict] = []
        tid = str(payload.get("task_id") or "")
        project_id = payload.get("project_id")
        mode = payload.get("mode")
        extra = payload.get("extra") or {}
        error_type = extra.get("error_type")
        status = payload.get("status")
        attempt_summaries = payload.get("attempt_summaries") or []
        for summ in attempt_summaries:
            sigs = list(summ.get("error_signatures") or [])
            if not sigs:
                continue
            files = list(summ.get("fixer_files") or summ.get("changed_files") or [])
            entry_id = f"hist:{tid}:{summ.get('attempt')}"
            content = (
                f"error_signatures: {sigs[:3]}\n"
                f"files: {files[:5]}\n"
                f"result: {summ.get('result')} same_error={summ.get('same_error')} "
                f"tokens={summ.get('tokens_in', 0)}/{summ.get('tokens_out', 0)}"
            )
            entries.append({
                "entry_id": entry_id,
                "kind": "history_fix",
                "title": f"{summ.get('attempt')}th try: {sigs[0] if sigs else 'unknown'}",
                "content": content,
                "error_signatures": sigs,
                "changed_files": files,
                "project_id": project_id,
                "mode": mode,
                "task_id": tid,
                "attempt": summ.get("attempt"),
                "result": summ.get("result"),
                "error_type": error_type,
                "final_status": status,
                "version": "1",
                "source": tid,
            })
        return entries

    def search(self, query: SearchQuery) -> SearchResult:
        if not self._loaded:
            self.load()

        items: list[ContextItem] = []
        q_sigs = set(query.error_signatures or [])
        q_files = set(query.file_paths or [])
        q_text_lower = (query.text or "").lower()
        q_tokens = set(
            w for w in q_text_lower.replace("\n", " ").split() if len(w) >= 3
        )

        for entry in self._entries:
            e_proj = entry.get("project_id")
            if query.project_id and e_proj and e_proj != query.project_id:
                continue
            e_mode = entry.get("mode")
            if query.mode and e_mode and e_mode != query.mode:
                continue

            e_sigs = set(entry.get("error_signatures") or [])
            e_files = set(entry.get("changed_files") or [])

            score = 0.0
            if q_sigs & e_sigs:
                score += 3.0 * len(q_sigs & e_sigs)
            if q_files & e_files:
                score += 2.0 * len(q_files & e_files)
            if q_tokens:
                e_text_lower = (entry.get("content") or "").lower()
                overlap = sum(1 for t in q_tokens if t in e_text_lower)
                score += min(overlap, 5) * 0.5

            if score <= 0:
                continue

            items.append(ContextItem(
                item_id=entry.get("entry_id", ""),
                kind="history_fix",
                title=entry.get("title", ""),
                content=entry.get("content", ""),
                score=score,
                metadata={
                    "task_id": entry.get("task_id"),
                    "attempt": entry.get("attempt"),
                    "result": entry.get("result"),
                    "error_type": entry.get("error_type"),
                    "error_signatures": entry.get("error_signatures") or [],
                    "changed_files": entry.get("changed_files") or [],
                },
                version=entry.get("version", "1"),
                source=entry.get("source", ""),
            ))

        items.sort(key=lambda x: x.score, reverse=True)
        items = items[: query.top_k or 5]
        total = sum(estimate_tokens(it.content) for it in items)
        return SearchResult(items=items, tokens_estimated=total, provider=self.name)