#!/usr/bin/env bash
# scripts/demo.sh —— 分阶段 demo（零成本 → 低成本 → 可选）
set -euo pipefail
cd "$(dirname "$0")/.."

echo "=============================================="
echo "🤖 Coding Agent Runtime Demo"
echo "=============================================="

# ---------- 阶段 0：单测（零成本） ----------
echo -e "\n[0/5] 单测（零成本）"
pytest tests/ -q

# ---------- 阶段 1：锁并发（零成本，需 Redis） ----------
echo -e "\n[1/5] 分布式锁互斥演示"
python scripts/smoke_step9a.py || echo "⚠️ 跳过（需 Redis）"

# ---------- 阶段 2：指标聚合 + OTel（零成本） ----------
echo -e "\n[2/5] 指标聚合 / Prometheus / OTel 导出"
python scripts/export_metrics.py \
  --out-prom /tmp/agent_metrics.prom \
  --out-json /tmp/agent_metrics.json \
  --out-otel /tmp/agent_otel.jsonl || true
echo "--- Prometheus 片段 ---"
head -20 /tmp/agent_metrics.prom 2>/dev/null || true
echo "--- 错误归因聚合 ---"
python - <<'PY'
import json
try:
    d = json.load(open("/tmp/agent_metrics.json"))
    print("total_tasks:", d.get("total_tasks"))
    print("by_error_type:", d.get("by_error_type"))
    print("tokens:", d.get("tokens", {}).get("total_in"), "/", d.get("tokens", {}).get("total_out"))
except Exception as e:
    print("(skip)", e)
PY

# ---------- 阶段 3：预算硬熔断（低成本 1 次 LLM 调用） ----------
echo -e "\n[3/5] 预算硬熔断演示（BUDGET_MAX_IN_TOKENS=100）"
read -r -p "运行预算熔断 demo？会消耗少量 LLM token [y/N] " ans
if [[ "${ans:-N}" =~ ^[Yy]$ ]]; then
  redis-cli -n 1 --scan --pattern "idem:*" | xargs -r redis-cli -n 1 DEL || true
  redis-cli -n 1 --scan --pattern "task_result:*" | xargs -r redis-cli -n 1 DEL || true
  BUDGET_MAX_IN_TOKENS=100 python scripts/smoke_existing.py --force-rerun || true
  LATEST=$(ls -t ~/.coding_agent_cache/traces/*.json 2>/dev/null | head -1 || true)
  if [[ -n "$LATEST" ]]; then
    echo "最新 trace: $LATEST"
    python - "$LATEST" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
print("status:", d.get("status"))
print("error_type:", (d.get("extra") or {}).get("error_type"))
PY
  fi
fi

# ---------- 阶段 4：端到端冒烟（低成本） ----------
echo -e "\n[4/5] 端到端冒烟（存量迭代）"
read -r -p "运行端到端冒烟？会消耗 LLM token，需 MCP Server + Celery [y/N] " ans2
if [[ "${ans2:-N}" =~ ^[Yy]$ ]]; then
  redis-cli -n 1 --scan --pattern "idem:*" | xargs -r redis-cli -n 1 DEL || true
  redis-cli -n 1 --scan --pattern "task_result:*" | xargs -r redis-cli -n 1 DEL || true
  python scripts/smoke_existing.py --force-rerun
fi

# ---------- 阶段 5：Benchmark（可选） ----------
echo -e "\n[5/5] Benchmark Suite（可选）"
SUITE_FILE=""
if [[ -f "suite.json" ]]; then
  SUITE_FILE="suite.json"
elif [[ -f "scripts/suite.example.json" ]]; then
  SUITE_FILE="scripts/suite.example.json"
fi

if [[ -n "$SUITE_FILE" ]]; then
  echo "使用 suite: $SUITE_FILE"
  read -r -p "运行 benchmark suite？会消耗 LLM token，需 MCP Server [y/N] " ans3
  if [[ "${ans3:-N}" =~ ^[Yy]$ ]]; then
    python scripts/run_benchmark_suite.py --suite "$SUITE_FILE"
  fi
else
  echo "（无 suite 文件，跳过）"
fi

echo -e "\n✅ Demo 完成"