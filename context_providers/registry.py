# context_providers/registry.py
from __future__ import annotations

import os
from typing import Callable

from context_providers.base import (
    ContextItem,
    ContextProvider,
    SearchQuery,
    estimate_tokens,
)


def is_context_providers_enabled() -> bool:
    return os.getenv("ENABLE_CONTEXT_PROVIDERS", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def get_token_budget() -> int:
    try:
        return int(os.getenv("CONTEXT_TOKEN_BUDGET", "2000") or 2000)
    except ValueError:
        return 2000


def get_top_k() -> int:
    try:
        return int(os.getenv("CONTEXT_TOP_K", "5") or 5)
    except ValueError:
        return 5


class ProviderRegistry:
    def __init__(self):
        self._providers: dict[str, ContextProvider] = {}
        self._factories: dict[str, Callable[[], ContextProvider]] = {}

    def register_factory(self, name: str, factory: Callable[[], ContextProvider]) -> None:
        self._factories[name] = factory
        self._providers.pop(name, None)

    def register(self, provider: ContextProvider) -> None:
        self._providers[provider.name] = provider

    def get(self, name: str) -> ContextProvider | None:
        if name in self._providers:
            return self._providers[name]
        f = self._factories.get(name)
        if f is None:
            return None
        p = f()
        self._providers[name] = p
        return p

    def list_names(self) -> list[str]:
        return sorted(set(self._providers) | set(self._factories))

    def search_all(
        self,
        query: SearchQuery,
        token_budget: int | None = None,
        provider_names: list[str] | None = None,
    ) -> tuple[list[ContextItem], dict]:
        """按 provider 顺序检索，累计到 token_budget 截断。

        返回 (items, stats)：
          stats = {
            "providers": [name, ...],
            "hits_by_provider": {name: count},
            "tokens_estimated": total,
            "truncated": bool,
            "items_count": len(items),
          }
        """
        if token_budget is None:
            token_budget = get_token_budget()

        names = provider_names or self.list_names()
        all_items: list[ContextItem] = []
        hits: dict[str, int] = {}
        total_tokens = 0
        truncated = False

        for name in names:
            p = self.get(name)
            if p is None:
                continue
            if not p.is_loaded():
                try:
                    p.load()
                except Exception as e:
                    print(f"⚠️ ContextProvider {name} load 失败: {e}")
                    continue

            try:
                res = p.search(query)
            except Exception as e:
                print(f"⚠️ ContextProvider {name} search 失败: {e}")
                continue

            hits[name] = len(res.items)

            for item in res.items:
                t = estimate_tokens(item.content)
                if total_tokens + t > token_budget:
                    truncated = True
                    break
                all_items.append(item)
                total_tokens += t

            if truncated:
                break

        stats = {
            "providers": names,
            "hits_by_provider": hits,
            "tokens_estimated": total_tokens,
            "truncated": truncated,
            "items_count": len(all_items),
        }
        return all_items, stats


_default_registry: ProviderRegistry | None = None


def _register_builtin(reg: ProviderRegistry) -> None:
    from context_providers.history_fix_provider import HistoryFixProvider
    from context_providers.spec_provider import SpecProvider

    reg.register_factory("history_fix", lambda: HistoryFixProvider())
    reg.register_factory("spec", lambda: SpecProvider())


def get_registry() -> ProviderRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = ProviderRegistry()
        _register_builtin(_default_registry)
    return _default_registry


def reset_default_registry() -> None:
    """测试用：清空单例。"""
    global _default_registry
    _default_registry = None


def format_context_items(items: list[ContextItem], max_chars: int = 3000) -> str:
    """把检索到的 items 格式化为 LLM 可读文本（带 token/字符上限截断）。"""
    if not items:
        return ""
    parts: list[str] = []
    total = 0
    for it in items:
        block = f"[{it.kind}] {it.title}\n{it.content}"
        if total + len(block) > max_chars:
            parts.append("... [context truncated]")
            break
        parts.append(block)
        total += len(block)
    return "\n\n".join(parts)