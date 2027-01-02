# tests/test_stage3_context_providers.py
import ast
import json
import os

from context_providers import (
    ContextItem,
    ProviderRegistry,
    SearchQuery,
    SearchResult,
    estimate_tokens,
    format_context_items,
    is_context_providers_enabled,
)
from context_providers.history_fix_provider import HistoryFixProvider
from context_providers.spec_provider import SpecProvider


def test_enabled_switch_default_off(monkeypatch):
    monkeypatch.delenv("ENABLE_CONTEXT_PROVIDERS", raising=False)
    assert is_context_providers_enabled() is False
    monkeypatch.setenv("ENABLE_CONTEXT_PROVIDERS", "true")
    assert is_context_providers_enabled() is True


def test_estimate_tokens():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("a" * 400) == 100


def _write_trace(traces_dir, tid, payload):
    os.makedirs(traces_dir, exist_ok=True)
    with open(os.path.join(traces_dir, f"{tid}.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def test_history_fix_rebuild_and_search(tmp_path):
    traces = tmp_path / "traces"
    index = tmp_path / "index.jsonl"

    _write_trace(traces, "t1", {
        "task_id": "t1",
        "project_id": "proj1",
        "mode": "existing",
        "status": "SUCCESS",
        "extra": {"error_type": None},
        "attempt_summaries": [{
            "attempt": 1,
            "error_signatures": ["mypy|src/a.py|attr-defined|Module 'x' has no attribute 'y'"],
            "changed_files": ["src/a.py"],
            "fixer_files": ["src/a.py"],
            "result": "FAILED",
            "same_error": False,
            "tokens_in": 100,
            "tokens_out": 200,
        }],
    })
    _write_trace(traces, "t2", {
        "task_id": "t2",
        "project_id": "proj2",
        "mode": "existing",
        "status": "FAILED",
        "extra": {"error_type": "LLM_HALLUCINATION"},
        "attempt_summaries": [{
            "attempt": 2,
            "error_signatures": ["pytest|tests/test_b.py::test_b"],
            "changed_files": ["src/b.py"],
            "fixer_files": ["src/b.py"],
            "result": "FAILED",
            "same_error": True,
            "tokens_in": 50,
            "tokens_out": 60,
        }],
    })

    p = HistoryFixProvider(index_path=str(index), traces_dir=str(traces))
    assert p.rebuild_index() == 2

    p2 = HistoryFixProvider(index_path=str(index), traces_dir=str(traces))
    p2.load()
    res = p2.search(SearchQuery(
        error_signatures=["mypy|src/a.py|attr-defined|Module 'x' has no attribute 'y'"],
        project_id="proj1",
        top_k=5,
    ))
    assert len(res.items) == 1
    assert res.items[0].kind == "history_fix"
    assert res.items[0].score > 0

    res2 = p2.search(SearchQuery(
        error_signatures=["mypy|src/a.py|attr-defined|Module 'x' has no attribute 'y'"],
        project_id="proj2",
    ))
    assert len(res2.items) == 0


def test_history_fix_empty_index(tmp_path):
    p = HistoryFixProvider(index_path=str(tmp_path / "nonexistent.jsonl"))
    p.load()
    res = p.search(SearchQuery(text="anything"))
    assert res.items == []


def test_spec_provider_load_and_search(tmp_path):
    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "coding_standards.md").write_text(
        "# Coding Standards\n\n## 绝对导入\n使用 from src.xxx import yyy，禁止相对导入。\n",
        encoding="utf-8",
    )
    (specs / "error_handling.md").write_text(
        "# Error Handling\n\n禁止 except Exception，优先精确捕获。\n",
        encoding="utf-8",
    )

    p = SpecProvider(specs_dir=str(specs))
    p.load()
    res = p.search(SearchQuery(text="绝对导入 from src 禁止相对导入", top_k=3))
    assert len(res.items) >= 1
    assert any("Coding Standards" in it.title for it in res.items)


def test_spec_provider_missing_dir(tmp_path):
    p = SpecProvider(specs_dir=str(tmp_path / "no_such_dir"))
    p.load()
    assert p.search(SearchQuery(text="x")).items == []


class _DummyProvider:
    def __init__(self, name, items):
        self.name = name
        self._items = items
        self._loaded = False

    def load(self):
        self._loaded = True

    def is_loaded(self):
        return self._loaded

    def search(self, query):
        return SearchResult(items=self._items[: query.top_k], provider=self.name)


def test_registry_lazy_and_search_all():
    reg = ProviderRegistry()
    p1 = _DummyProvider("p1", [
        ContextItem(item_id="a", kind="spec", title="A", content="x" * 40, score=1.0),
        ContextItem(item_id="b", kind="spec", title="B", content="y" * 40, score=1.0),
    ])
    reg.register_factory("p1", lambda: p1)
    assert reg.get("p1") is p1
    assert p1.is_loaded() is False

    items, stats = reg.search_all(SearchQuery(text="x", top_k=5), token_budget=1000)
    assert p1.is_loaded() is True
    assert len(items) == 2
    assert stats["providers"] == ["p1"]
    assert stats["hits_by_provider"]["p1"] == 2
    assert stats["truncated"] is False


def test_registry_token_budget_truncation():
    reg = ProviderRegistry()
    p1 = _DummyProvider("p1", [
        ContextItem(item_id="a", kind="spec", title="A", content="x" * 400, score=1.0),
        ContextItem(item_id="b", kind="spec", title="B", content="y" * 400, score=1.0),
    ])
    reg.register(p1)

    items, stats = reg.search_all(SearchQuery(text="x", top_k=5), token_budget=150)
    assert len(items) == 1
    assert stats["truncated"] is True
    assert stats["tokens_estimated"] <= 150


def test_format_context_items():
    items = [
        ContextItem(item_id="a", kind="spec", title="A", content="hello"),
        ContextItem(item_id="b", kind="history_fix", title="B", content="world"),
    ]
    out = format_context_items(items, max_chars=1000)
    assert "[spec] A" in out
    assert "[history_fix] B" in out
    out2 = format_context_items(items, max_chars=10)
    assert "context truncated" in out2


def test_context_providers_do_not_import_upper_layers():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cp_dir = os.path.join(root, "context_providers")
    forbidden = {"tasks", "runtime", "agents"}
    for fname in os.listdir(cp_dir):
        if not fname.endswith(".py"):
            continue
        fpath = os.path.join(cp_dir, fname)
        with open(fpath, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    top = a.name.split(".")[0]
                    assert top not in forbidden, f"{fname} imports {top}"
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    top = node.module.split(".")[0]
                    assert top not in forbidden, f"{fname} imports {top}"