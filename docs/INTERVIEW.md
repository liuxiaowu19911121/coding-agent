# 面试故事线（Agent Runtime / Control Plane）

## 0. 开场 30 秒

> "我做的是 Coding Agent 的 **Runtime / Control Plane**，不是通用 Coding Agent 应用。
> 底层 Coding Agent（自研 Planner/Coder/Tester/Fixer 流水线，或 Claude Code / Codex CLI）
> 是可插拔 Worker；控制面负责 **状态机、分布式调度、沙箱隔离、确定性门禁、成本治理、可观测**。
> 核心判断是：**底层 Agent 能力在商品化，生产差异化在 Runtime 层**。"

一句话映射广告播控背景：
> "这和广告播控的控制面很像：投放引擎是 Worker，控制面管状态机、灰度/门禁、预算熔断、SLA 降级、监控。我把这套确定性工程方法搬到了 LLM 流水线。"

---

## 1. 高频问题 → 回答要点

### Q1：和 LangGraph / AutoGen / 直接用 Claude Code 有什么区别？
- 它们解决"Agent 怎么跑"（编排/工具调用）；我解决"Agent 在**生产**怎么可靠地跑"
- 可插拔 Executor：`NativePipelineExecutor` 包装自研流水线；`HeadlessCliExecutor` 预留对接 CLI
- Runtime 提供：锁/幂等/CAS、沙箱强隔离、baseline 回归门禁、契约不可变、预算熔断、错误归因、Benchmark 评分
- "底层可替换，控制面不重写"——这是 Infra 岗要的抽象

### Q2：分布式可靠性怎么做的？
- **两层**：项目级 Redis 锁（SET NX PX + 随机 token + Lua CAS 释放/续期 + watchdog 续期）+ Checkpoint CAS（WATCH/MULTI + version）
- 幂等键 `sha256(mode|project|requirement)`：命中结果直接返回，执行中返回 PENDING；失败/Ctrl+C（`except BaseException`）release 允许重试
- 诚实讲取舍：幂等键**不含 budget**（预算是运行时保护不是语义标识，靠 `force_rerun` 绕过）；`kill -9` 场景靠 TTL 兜底，可演进成"进行中短 TTL + 心跳 + 完成后长 TTL"

### Q3：沙箱怎么保证隔离？踩过什么坑？
- 强配额：cap_drop=ALL / no-new-privileges / network_disabled / nobody / nano_cpus / memswap 禁 swap / pids_limit / tmpfs
- 零信任：`safe_join_under` realpath 校验防 symlink 逃逸；tar 注入前 `validate_relative_paths`；chmod 跳过 symlink
- **三个真实坑（很值钱）**：
  1. docker-py 对 **str cmd 做 shlex.split**，`&&` 被当位置参数 → 一律 **argv list**
  2. **daemon 的 put_archive 看不到容器私有 tmpfs** → wheel 改 `/var/tmp/wheels`（overlayfs）
  3. **cap_drop=ALL 下 root 无 CAP_FOWNER** → ownership-aware 清理（nobody 清 /workspace，root 清 /var/tmp/wheels）
- exec 一律 `timeout -k 5 N sh -c` 包装 + 关键路径 `raise_on_error`（静默吞 exit 127 会级联成 404 误报）

### Q4：大仓（5000 文件）怎么办？
- 存储层：`LazyFileStore`（base 背靠磁盘 + overlay）→ Redis checkpoint 从全量内容降到 `base_index + overlay`，体积 ~20× 降低
- 计算层：`RepoIndex` 轻量索引（符号表/依赖图/反向调用，**不含源码**）启动构建一次持久化；`update_file` 增量；热路径 O(1)/O(k)
- 诚实讲取舍：AST 分析仍有全量解析的一次性成本；绿模式保留 dict；`repo_index=None` 全量回退保证语义不变

### Q5：怎么防止 LLM 幻觉 / 死循环烧钱？
- 确定性门禁：Ruff/Mypy/Pytest + baseline 回归过滤（既有错误不重算）
- 熔断：同错误连续 2 次、Fixer 输出零变化、幻觉检测（改名 `X→_X`、凭空新增顶层符号）连续 2 次
- 预算硬熔断：tokens/duration/sandbox_seconds；超限保留现场（checkpoint/session）不提交
- 错误归因 `error_type` 让上层做策略（`LLM_HALLUCINATION`→换强模型；`SANDBOX_FAIL`→换机器；`ENV_ERROR`→不重试告警）

### Q6：怎么保证 Agent 改代码不破坏存量？
- baseline 回归门禁（归一化错误签名，忽略行号）
- 增量测试影响面（import 依赖图传递闭包；全局文件/比例过高回退全量）
- 契约不可变三层物理拦截
- `persist` 多轮持久化：乐观锁（base hash）+ `.snapshots/<task_id>/_manifest.json` 可回滚
- Benchmark：patch 在临时 repo 副本 `git apply` + pytest，算 `patch_apply_rate` / `regression_free_rate`

### Q7：可观测怎么设计？
- 三层：Span（模型/tokens/错误）、`_metrics.jsonl`（任务摘要含 error_type）、Trace JSON（完整）
- 聚合：按 status/error_type/model/role 聚合 + p50/p95；Prometheus 文本 + 零依赖 HTTP `/metrics`
- OTel：trace JSON → OTLP 风格 `.otel.jsonl`（确定性 traceId/spanId，零依赖，未来可替换真实 SDK）
- **关键**：失败路径也必须有 trace（踩过"异常冒泡导致 trace 丢失"的坑，修复是状态机捕获异常转结构化 ExecResult）

### Q8：怎么数据驱动迭代 Prompt / 模型路由？
- Benchmark Runner：固定任务集回放 + 确定性评分
- 指标：成功率、patch_apply_rate、regression_free_rate、平均修复轮数、token 成本、熔断率、幻觉率
- 模型路由 LIGHT/HEAVY（Analyzer/Reviewer 走轻量；编码/修复走重型）+ fallback 指标

### Q9：如果让你继续做（roadmap）？
- 整沙箱总 deadline（当前 `max_sandbox_seconds` 只限 pytest）
- baseline 慢测试识别（baseline 超时不能当 clean）
- 幂等键两阶段（短 TTL + 心跳 + 长 TTL）
- 快照 GC/TTL、多租户配额、PR Bot / HITL 审批
- 真实 OTel SDK 替换零依赖 exporter

---

## 2. 追问防守（诚实讲边界）

| 追问 | 回答 |
|---|---|
| 锁性能？ | 项目级串行是有意取舍；高并发项目可演进按 project+path 分片 |
| CAS 冲突概率？ | 低（同 task_id 才冲突）；冲突重读最新继续，不失败 |
| tmpfs 限制？ | 已知；wheel 走 /var/tmp；/tmp 仍 tmpfs 做隔离 |
| pytest 收集 0 items？ | 存量无测试视为通过（baseline 生成失败已回滚） |
| 幂等命中改预算？ | 不重跑（缓存语义）；`force_rerun` 绕过；可演进预算进幂等键但 key 空间膨胀 |
| 为什么不用 K8s Job？ | 单机 warm pool 延迟低（~50ms acquire）；可演进 K8s 但沙箱预热是核心收益 |

---

## 3. 反问面试官（体现 Infra 视角）
- Runtime 的 SLA 是什么（成功率 / P95 延迟 / 成本上限）？失败重试与预算怎么协同？
- 沙箱隔离是容器还是 microVM？多租户配额怎么做？
- 可观测体系用什么（OTel / Prometheus / 自研）？失败路径的 trace 保留策略？
- 底层 Agent 是自研还是接第三方？控制面如何做可插拔与版本灰度？
- 评测闭环怎么做（固定集 / 在线 A/B / 人工评审）？