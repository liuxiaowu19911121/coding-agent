# context_providers/base.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ContextItem:
    item_id: str
    kind: str                       # "history_fix" | "spec"
    title: str
    content: str
    score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    version: str = "1"
    source: str = ""


@dataclass
class SearchQuery:
    text: str = ""
    error_signatures: list[str] = field(default_factory=list)
    file_paths: list[str] = field(default_factory=list)
    project_id: str | None = None
    mode: str | None = None
    top_k: int = 5
    max_chars: int = 2000


@dataclass
class SearchResult:
    items: list[ContextItem] = field(default_factory=list)
    tokens_estimated: int = 0
    truncated: bool = False
    provider: str = ""


class ContextProvider(Protocol):
    name: str

    def load(self) -> None: ...

    def is_loaded(self) -> bool: ...

    def search(self, query: SearchQuery) -> SearchResult: ...


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数：4 chars ≈ 1 token。"""
    if not text:
        return 0
    return max(1, len(text) // 4)


def truncate_to_chars(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "\n... [truncated]", True