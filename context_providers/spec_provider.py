# context_providers/spec_provider.py
from __future__ import annotations

import hashlib
import os

from context_providers.base import (
    ContextItem,
    SearchQuery,
    SearchResult,
    estimate_tokens,
)


def _default_specs_dir() -> str:
    return os.getenv(
        "CONTEXT_SPECS_DIR",
        os.path.join(os.getcwd(), "docs", "specs"),
    )


class SpecProvider:
    name = "spec"

    def __init__(self, specs_dir: str | None = None):
        self._specs_dir = specs_dir or _default_specs_dir()
        self._items: list[dict] = []
        self._loaded = False

    def is_loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        self._items = []
        if not os.path.isdir(self._specs_dir):
            self._loaded = True
            return

        for root, dirs, files in os.walk(self._specs_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in sorted(files):
                if not (f.endswith(".md") or f.endswith(".txt") or f.endswith(".json")):
                    continue
                fpath = os.path.join(root, f)
                try:
                    with open(fpath, "r", encoding="utf-8") as fp:
                        content = fp.read()
                except OSError:
                    continue
                rel = os.path.relpath(fpath, self._specs_dir).replace("\\", "/")
                version = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
                title = rel
                for line in content.splitlines():
                    s = line.strip()
                    if s.startswith("# "):
                        title = s[2:].strip()
                        break
                self._items.append({
                    "item_id": f"spec:{rel}",
                    "title": title,
                    "content": content,
                    "source": fpath,
                    "version": version,
                    "path": rel,
                })
        self._loaded = True

    def search(self, query: SearchQuery) -> SearchResult:
        if not self._loaded:
            self.load()

        q_text_lower = (query.text or "").lower()
        q_tokens = set(
            w for w in q_text_lower.replace("\n", " ").split() if len(w) >= 3
        )

        items: list[ContextItem] = []
        for entry in self._items:
            content_lower = entry["content"].lower()
            score = 0.0

            if q_tokens:
                title_hits = sum(1 for t in q_tokens if t in entry["title"].lower())
                content_hits = sum(1 for t in q_tokens if t in content_lower)
                score += title_hits * 2.0 + min(content_hits, 5) * 0.5

            for f in (query.file_paths or []):
                if f in content_lower:
                    score += 1.5
                    break

            if score <= 0:
                continue

            items.append(ContextItem(
                item_id=entry["item_id"],
                kind="spec",
                title=entry["title"],
                content=entry["content"],
                score=score,
                metadata={"path": entry["path"], "source": entry["source"]},
                version=entry["version"],
                source=entry["source"],
            ))

        items.sort(key=lambda x: x.score, reverse=True)
        items = items[: query.top_k or 5]
        total = sum(estimate_tokens(it.content) for it in items)
        return SearchResult(items=items, tokens_estimated=total, provider=self.name)