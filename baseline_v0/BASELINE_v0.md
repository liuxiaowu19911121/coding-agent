# baseline_v0（冻结基线）

- 冻结日期：2026-12-26T18:12:18
- 模型：deepseek-flash / 执行器：native_pipeline
- 口径：单次全量重跑（修复后），产物与指标一致；存量 base 备份含 `.ruff.toml`

## 1) 绿地 Benchmark（13 条，run baseline_v0_gf）
- total=13 success=11 failed=2 success_rate=0.8461538461538461
- patch_apply_rate=0.8461538461538461
- regression_free_rate=0.8461538461538461
- avg_attempts=1.9230769230769231
- tokens in/out=166100/296815
- avg_ms=124025.92307692308 p95_ms=218429
- hallucination_tasks=0 circuit_breaker_tasks=1
- error_type_counts={'LLM_HALLUCINATION': 2}
- failed_cases=[{"spec_id": "greenfield_cart", "task_id": "9e115017-5a82-4417-99bb-66760c40f00c", "status": "FAILED", "patch_applied": false, "regression_passed": false, "eval_error": "", "error_type": "LLM_HALLUCINATION"}, {"spec_id": "greenfield_payment_strategy", "task_id": "bf7be492-39ab-414e-8bb9-1fde0231061c", "status": "FAILED", "patch_applied": false, "regression_passed": false, "eval_error": "", "error_type": "LLM_HALLUCINATION"}]

## 2) 存量多轮 Benchmark（3 项目 × 5 轮，run baseline_v0_iter）
- rounds_total=15 rounds_success=15 (1.0)
- rounds_pytest_passed=15 (1.0)
- regressions_introduced=0
- avg_attempts=1.3333333333333333
- tokens in/out=221448/214556
- avg_ms=87782.26666666666
- error_type_counts={}
- projects=[{"project_id": "project_logstats", "rounds_total": 5, "rounds_run": 5, "rounds_success": 5, "avg_attempts": 1.2}, {"project_id": "project_ordersvc", "rounds_total": 5, "rounds_run": 5, "rounds_success": 5, "avg_attempts": 1.6}, {"project_id": "project_ratelimit", "rounds_total": 5, "rounds_run": 5, "rounds_success": 5, "avg_attempts": 1.2}]

## Delta 对比命令
- python scripts/compare_baseline.py
- python scripts/compare_baseline.py --only greenfield
- python scripts/compare_baseline.py --only iterative
- python scripts/compare_baseline.py --json > /tmp/delta.json

口径：基线读 `baseline_v0/baseline_v0.json`；绿地读 `bench_*/report.json` 的 `summary`；存量读 `iter_*/summary.json` 的 `totals`。
