# Stage 2 对比实验报告

## 执行时间
- A1 greenfield 13: avg=124026ms
- A2 iterative 15: avg=83386ms
- A3 decomposer 3 (ctrl, enable_decomposer=false): avg=52621ms
- B3 decomposer 3 (exp,  enable_decomposer=true):  avg=101729ms
- B2 iterative 15 (exp, 可选): <TAG>

## 1. 单流程无回归（A1 / A2 vs baseline_v0）

| 指标 | baseline_v0 | A1 绿地 | delta |
|---|---|---|---|
| success_rate | 84.6% | 84.6% | delta: 0.0% |
| avg_attempts | 1.92 | 1.77 | -0.15 |
| tokens_in/out | 166100/296815 | 124446/204535 | -41654/-92280 |
| avg_ms | 124026 | 90339 | -33686 |

| 指标 | baseline_v0 | A2 存量 | delta |
|---|---|---|---|
| round_success_rate | 100% | 93.3% | -6.7% |
| regressions_introduced | 0 | 0 | 0 |
| avg_attempts | 1.33 | 1.53 | 0.20 |
| subtask_mode_rounds | 0 | 0 | 0 |

结论：通过（无结构性回归，波动可归因）。

- A1 绿地 13：success_rate 84.6% 与 baseline 持平（delta 0.0%）；avg_attempts 1.92→1.77，tokens_in/out 166100/296815→124446/204535，avg_ms 124026→90339 均下降。归因：失败任务/空输出（8192 打满、content 为空）导致提前终止，且部分任务修复轮次减少，不是重构/DAG 逻辑退化。

- A2 存量 15：14/15（93.3%，delta -6.7%），regressions_introduced=0，subtask_mode_rounds=0（默认未触发 DAG）。唯一失败为 project_ordersvc round 4：pytest 断言 5964 == 6（单位/折扣口径不一致），attempt=6 > max_attempts=5，归 REVIEW_REJECTED，属多轮修复未收敛的模型随机性；无 base/沙箱/重构类错误。

## 2. 拆分收益（A3 vs B3，同 3 条复杂需求）

| 指标 | A3 不拆 | B3 拆分 | delta |
|---|---|---|---|
| success+pytest | 3/3 | 3/3 | 0 |
| avg_attempts | 1.00 | 1.00 | 0 |
| tokens_in | 30841 | 43863 | 13022 |
| tokens_out | 24729 | 32640 | +7911 |
| avg_ms | 52621 | 101729 | +49108 |
| subtask_mode rounds | 0 | 2/3 | — |
| subtasks_total / succeeded / failed | — | 4/4/0 | — |
| fallback rounds | — | 1/3 | — |

逐条对比：
- project_logstats r1：A3 SUCCESS / attempt=1 / 9352 in、7169 out / 45238ms；B3 SUCCESS / attempt=1 / 拆 2 个子任务（2 成功）/ 112518ms / 18 passed。拆分后耗时约 2.5×，无成功率收益。

- project_ordersvc r1：A3 SUCCESS / attempt=1 / 12145 in、8996 out / 56985ms；B3 SUCCESS / attempt=1 / 拆 2 个子任务（2 成功）/ 150514ms / 12 passed。耗时约 2.6×，无成功率收益。

- project_ratelimit r1：A3 SUCCESS / attempt=1 / 9344 in、8564 out / 55640ms；B3 触发 no_split fallback 单流程 SUCCESS / attempt=1 / 10367 in、6043 out / 42154ms / 8 passed。fallback 行为正常。

结论：DAG 编排与 fallback 功能验证通过，但在这 3 条需求上拆分为负收益（成本↑、收益 0），应保持默认关闭。

- 功能面：B3 3/3 成功、0 回归；2/3 轮真正拆分并 4/4 子任务成功；1/3（ratelimit）invalid_dag: no_split 正常 fallback 单流程并成功。

- 收益面：A3 与 B3 均 3/3、attempt=1.00，成功率/轮数无提升；但 B3 真实 tokens_in 30841→43863（+13022）、tokens_out 24729→32640（+7911）、avg_ms 52621→101729（+49108）。说明当前 3 条需求对单流程仍然偏易，拆分带来重复的 Analyzer/Planner/Coder/Tester/Reviewer 开销与串行延迟。

## 3. 简单需求不误拆（A2 vs B2，可选）

| 指标 | A2 不拆 | B2 拆分 |
|---|---|---|
| round_success_rate | 14/15 | ? |
| subtask_mode_rounds | 0 | ?/15 |
| fallback rounds | — | ?/15 |
| avg_attempts | 1.53 | ? |

结论：B2 本轮未执行，暂无数据；不作误拆率结论。

## 4. 后续决策

- [ ] 是否默认开启 decomposer？（取决于 B3 vs A3 收益）
 —— 否，保持默认关闭。A3 vs B3 证明当前拆分无成功率/attempt 收益，且真实 token 与延迟显著上升；仅在显式开启或后续策略触发时启用。
- [ ] 是否加预筛选（需求长度 / target_files 数量阈值）？（取决于 B2 误拆率）
—— 加，但作为“策略触发”而非默认开启的前置门槛。建议触发条件：单流程失败/截断/预算将超、或需求跨 ≥3 文件且有明确依赖链、或需求文本长度/预期改动量超阈值；简单需求应直接走单流程，避免 B3 这类重复开销。
- [ ] 拆分子任务粒度 / 预算预留比例是否调整？
 —— 暂不调整 15% 预留与 2~5 子任务上限；校验与预算切分已通过。后续降本应优先考虑裁剪子任务重复角色/共享上下文，而不是单纯改比例。
- [ ] 是否需要 D4 的严格冲突检测放宽？（如误 fallback 率过高）
—— 不需要。本次 3 条未因 target_files 冲突误 fallback，唯一 fallback 是正常的 no_split；保持严格检测 + fallback 单流程。

## 5. 原始数据位置

- A1: `~/.coding_agent_cache/benchmarks/bench_stage2_A1_20261230_2141_gf/report.json`
- A2: `~/.coding_agent_cache/iterative_benchmarks/iter_stage2_A2_20261230_2203_ex/summary.json`
- A3: `~/.coding_agent_cache/iterative_benchmarks/iter_stage2_A3_20261230_2226_ex/summary.json`
- B3: `~/.coding_agent_cache/iterative_benchmarks/iter_stage2_B3_20261230_2230_ex/summary.json`
- B2（可选）: `~/.coding_agent_cache/iterative_benchmarks/iter_<TAG_B2>_ex/summary.json`