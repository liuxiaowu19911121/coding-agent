#!/usr/bin/env python3
"""一次性创建 3 个增量评测项目的 base 目录结构。

幂等：重复运行会覆盖写入（视为重置到干净初始状态）。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

WORKSPACES_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")

PROJECTS: dict[str, dict[str, str]] = {
    # ============================================================
    # 项目 A：日志分析器
    # ============================================================
    "project_logstats": {
        "requirements.txt": "pytest\n",
        "src/__init__.py": "",
        "src/contracts.py": '''"""日志分析器契约。"""

from typing import TypedDict


class ParsedLog(TypedDict):
    timestamp: str
    level: str
    message: str


class AggregatedLogs(TypedDict):
    total: int
    by_level: dict[str, int]
''',
        "src/parser.py": '''from src.contracts import ParsedLog


def parse_line(raw: str) -> ParsedLog | None:
    parts = raw.strip().split(" ", 2)
    if len(parts) < 3:
        return None
    timestamp, level, message = parts
    return ParsedLog(timestamp=timestamp, level=level.upper(), message=message)
''',
        "src/aggregator.py": '''from src.contracts import AggregatedLogs, ParsedLog


def aggregate_logs(logs: list[ParsedLog]) -> AggregatedLogs:
    by_level: dict[str, int] = {}
    for log in logs:
        lvl = log["level"]
        by_level[lvl] = by_level.get(lvl, 0) + 1
    return AggregatedLogs(total=len(logs), by_level=by_level)
''',
        "tests/__init__.py": "",
        "tests/test_parser.py": '''from src.parser import parse_line


def test_parse_line_ok():
    res = parse_line("2024-01-01 INFO hello world")
    assert res is not None
    assert res["level"] == "INFO"
    assert res["message"] == "hello world"


def test_parse_line_invalid_too_few_fields():
    # 少于 3 段才应判为非法
    assert parse_line("single") is None
    assert parse_line("only two") is None
''',
        "tests/test_aggregator.py": '''from src.contracts import ParsedLog
from src.aggregator import aggregate_logs


def test_aggregate_basic():
    logs = [
        ParsedLog(timestamp="t1", level="INFO", message="a"),
        ParsedLog(timestamp="t2", level="ERROR", message="b"),
    ]
    res = aggregate_logs(logs)
    assert res["total"] == 2
    assert res["by_level"]["INFO"] == 1
    assert res["by_level"]["ERROR"] == 1
''',
    },

    # ============================================================
    # 项目 B：订单 / 库存服务
    # ============================================================
    "project_ordersvc": {
        "requirements.txt": "pytest\n",
        "src/__init__.py": "",
        "src/contracts.py": '''"""订单服务契约。"""

from enum import Enum
from typing import TypedDict


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    PAID = "PAID"
    CANCELLED = "CANCELLED"


class OrderItem(TypedDict):
    sku: str
    quantity: int


class Order(TypedDict):
    id: str
    customer_id: str
    items: list[OrderItem]
    status: str


class InsufficientStockError(Exception):
    """库存不足。"""
''',
        "src/repository.py": '''from src.contracts import Order


class StockRepo:
    def __init__(self, stock: dict[str, int]):
        self._stock = dict(stock)
        self._orders: dict[str, Order] = {}

    def get_stock(self, sku: str) -> int:
        return self._stock.get(sku, 0)

    def deduct_stock(self, sku: str, qty: int) -> None:
        self._stock[sku] = self._stock.get(sku, 0) - qty

    def add_stock(self, sku: str, qty: int) -> None:
        self._stock[sku] = self._stock.get(sku, 0) + qty

    def save_order(self, order: Order) -> None:
        self._orders[order["id"]] = order

    def get_order(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def list_orders(self) -> list[Order]:
        return list(self._orders.values())
''',
        "src/service.py": '''from src.contracts import InsufficientStockError, Order, OrderItem, OrderStatus
from src.repository import StockRepo


def create_order(
    repo: StockRepo,
    customer_id: str,
    items: list[OrderItem],
    order_id: str,
) -> Order:
    for item in items:
        if repo.get_stock(item["sku"]) < item["quantity"]:
            raise InsufficientStockError(f"insufficient stock for {item['sku']}")
    for item in items:
        repo.deduct_stock(item["sku"], item["quantity"])
    order = Order(
        id=order_id,
        customer_id=customer_id,
        items=items,
        status=OrderStatus.PENDING.value,
    )
    repo.save_order(order)
    return order
''',
        "tests/__init__.py": "",
        "tests/test_service.py": '''import pytest

from src.contracts import InsufficientStockError, OrderStatus
from src.repository import StockRepo
from src.service import create_order


def test_create_order_ok():
    repo = StockRepo({"sku1": 10})
    order = create_order(repo, "c1", [{"sku": "sku1", "quantity": 3}], "o1")
    assert order["status"] == OrderStatus.PENDING.value
    assert repo.get_stock("sku1") == 7


def test_create_order_insufficient():
    repo = StockRepo({"sku1": 1})
    with pytest.raises(InsufficientStockError):
        create_order(repo, "c1", [{"sku": "sku1", "quantity": 5}], "o1")
''',
    },

    # ============================================================
    # 项目 C：API 限流器
    # ============================================================
    "project_ratelimit": {
        "requirements.txt": "pytest\n",
        "src/__init__.py": "",
        "src/contracts.py": '''"""限流器契约。"""

from typing import TypedDict


class Rule(TypedDict):
    key: str
    limit: int
    window_seconds: int


class Decision(TypedDict):
    allowed: bool
    remaining: int
''',
        "src/limiter.py": '''from src.contracts import Decision, Rule


class SlidingWindowLimiter:
    def __init__(self, rules: list[Rule]):
        self._rules = {r["key"]: r for r in rules}
        self._buckets: dict[str, list[float]] = {}

    def check(self, key: str, now: float) -> Decision:
        rule = self._rules.get(key)
        if rule is None:
            return Decision(allowed=True, remaining=0)
        window = rule["window_seconds"]
        limit = rule["limit"]
        bucket = self._buckets.get(key, [])
        bucket = [t for t in bucket if now - t < window]
        if len(bucket) >= limit:
            self._buckets[key] = bucket
            return Decision(allowed=False, remaining=0)
        bucket.append(now)
        self._buckets[key] = bucket
        return Decision(allowed=True, remaining=limit - len(bucket))
''',
        "tests/__init__.py": "",
        "tests/test_limiter.py": '''from src.contracts import Rule
from src.limiter import SlidingWindowLimiter


def test_allow_under_limit():
    limiter = SlidingWindowLimiter([Rule(key="k1", limit=3, window_seconds=60)])
    for i in range(3):
        res = limiter.check("k1", now=float(i))
        assert res["allowed"] is True


def test_deny_over_limit():
    limiter = SlidingWindowLimiter([Rule(key="k1", limit=2, window_seconds=60)])
    limiter.check("k1", now=0.0)
    limiter.check("k1", now=1.0)
    res = limiter.check("k1", now=2.0)
    assert res["allowed"] is False
''',
    },
}

# 🌟 修复 A: 与 greenfield 一致的 Ruff 配置
# 关键：TRY004 会强制"类型错误用 TypeError"，但 LLM 生成的代码/测试期望 ValueError → 6 次震荡熔断
# 存量 base 无 .ruff.toml 时 Ruff 用默认规则 → TRY004 生效 → 需要显式 ignore
DEFAULT_RUFF_TOML = '''line-length = 120
[lint]
ignore = [
    "E501", "UP035", "UP006", "UP007", "UP045",
    "I001", "W293", "E722", "SIM117",
    "S112", "BLE001", "TRY004",
]
'''


def main() -> int:
    root = Path(WORKSPACES_ROOT)
    for proj, files in PROJECTS.items():
        proj_dir = root / proj
        base = proj_dir / "base"

        # 🌟 关键修复：彻底清空 base（agent persist 可能新增了文件，不能只覆盖 PROJECTS 里的）
        if base.exists():
            shutil.rmtree(base)
        base.mkdir(parents=True, exist_ok=True)

        # 写入初始文件
        for rel, content in files.items():
            full = base / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(content, encoding="utf-8")

        # 🌟 修复 A: 写入 .ruff.toml（与 greenfield 一致，避免 TRY004 默认规则震荡）
        (base / ".ruff.toml").write_text(DEFAULT_RUFF_TOML, encoding="utf-8")

        # 清理 sessions / snapshots 等 base 之外的残留
        for sub in proj_dir.iterdir():
            if sub.name == "base":
                continue
            if sub.is_dir():
                shutil.rmtree(sub, ignore_errors=True)
            else:
                try:
                    sub.unlink()
                except Exception:
                    pass

        # 也清理一下 base 里可能残留的 pytest/mypy 缓存（rmtree 已覆盖，此步保险）
        for cache in (".pytest_cache", ".mypy_cache", "__pycache__", ".ruff_cache"):
            cp = base / cache
            if cp.exists():
                shutil.rmtree(cp, ignore_errors=True)

        print(f"✅ {proj}/base 已创建: {base} ({len(files)} files)")

        # 自检：base 自身 pytest 必须全绿
        env = os.environ.copy()
        env["PYTHONPATH"] = str(base) + os.pathsep + env.get("PYTHONPATH", "")
        p = subprocess.run(
            [sys.executable, "-m", "pytest", ".", "-q", "-p", "no:cacheprovider"],
            cwd=str(base), env=env, text=True, capture_output=True,
        )
        if p.returncode != 0:
            print(f"❌ {proj}/base 自检失败:\n{p.stdout[-800:]}\n{p.stderr[-400:]}")
            return 1
        print(f"   ✅ 自检通过: {p.stdout.strip().splitlines()[-1] if p.stdout.strip() else 'ok'}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())