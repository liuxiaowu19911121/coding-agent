# baseline_v0（冻结基线）

- 冻结日期：2026-12-25
- 模型：deepseek-flash（LIGHT/HEAVY 默认）
- 执行器：native_pipeline
- 单测：pytest tests/ -q 全绿（87+）
- 口径：全量结果按修复后口径固化，不再保留修复前/局部复测对照记录

## 口径
- success_rate = status==SUCCESS / total
- patch_apply_rate = git apply 成功 / total
- regression_free_rate = git apply + pytest 通过 / total
- avg_attempts / tokens_in,out / avg_ms, p95_ms
- error_type_counts / hallucination_tasks / circuit_breaker_tasks

## 1) 绿地单次（agent.py 参考）
- SUCCESS, attempt=1（Reviewer 2 轮）
- total_ms=124,291；tokens in/out=18,844/34,437
- patch_length=8,246；changed_files=6

## 2) 绿地 Benchmark（13 条，修复后全量）
- success_rate=84.6% (11/13)；patch_apply_rate=84.6%
- regression_free_rate=84.6% (11/13)
- avg_attempts=1.85；tokens in/out=159,354/255,804
- avg_ms=77,307；p95_ms=120,392
- hallucination_tasks=3；circuit_breaker_tasks=3
- error_type_counts={PIPELINE_FAILED:2}
- 失败案例：aggregate_logs（Coder_Init tail_outside_block 未重试）；api_client（Coder_Init+Retry 双 8192 打满）

## 3) 存量多轮 Benchmark（3 项目 × 5 轮，修复后全量）
- rounds_total=15；rounds_success=15 (100%)
- rounds_pytest_passed=15 (100%)
- regressions_introduced=0
- avg_attempts=1.6
- tokens in/out=173,137/200,158
- avg_ms=77,083
- error_type_counts={}
- 分项目：logstats 5/5、ordersvc 5/5、ratelimit 5/5

## 后续每个阶段对比必须报告
- success_rate / patch_apply_rate / regression_free_rate
- avg_attempts / tokens_in,out / avg_ms / p95_ms
- error_type_counts / hallucination_tasks / circuit_breaker_tasks
- 与 baseline_v0 的 delta（+/-）

## Delta 对比命令

```bash
# 最新绿地 + 最新存量
python scripts/compare_baseline.py

# 只绿地 / 只存量
python scripts/compare_baseline.py --only greenfield
python scripts/compare_baseline.py --only iterative

# 指定历史 run 回溯
python scripts/compare_baseline.py --bench-dir ~/.coding_agent_cache/benchmarks/bench_20261225_011244_56922c

# 机器可读（CI/表格）
python scripts/compare_baseline.py --json > /tmp/delta.json
```

口径：基线读 `baseline_v0/baseline_v0.json`；绿地读最新 `bench_*/report.json` 的 `summary`；存量读最新 `iter_*/summary.json` 的 `totals`。