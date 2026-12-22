# Coding Agent Runtime / Control Plane

> 工业级 Coding Agent **控制面**：把 Coding Agent / LLM 流水线当成可插拔 Worker，
> 控制面负责状态机、分布式调度、沙箱隔离、确定性门禁、成本治理与可观测。

**不是**"更强的 Coding Agent 应用"，而是 **Agent Runtime** —— 底层执行器（自研流水线 /
Claude Code CLI / Codex CLI）可替换，Runtime 负责锁、预算、沙箱、门禁、Trace。

---

## 定位（一句话）

> **底层 Coding Agent 正在商品化；生产级 Agent 的差异化在 Runtime 层：
> 状态机可靠性、分布式锁与幂等、沙箱隔离、确定性门禁、成本治理、可观测与评测闭环。**

---

## 核心能力（Step 4 ~ 9c）

| 能力域 | 关键实现 | 面试支柱 |
|---|---|---|
| **状态机与编排** | Celery + Redis checkpoint，`ANALYZING → PLANNING → EVALUATING → REVIEWING → FIXING → SUCCESS/FAILED`；断点恢复 | 控制面可靠性 |
| **执行器插件化** | `Executor Protocol` + `NativePipelineExecutor` + `HeadlessCliExecutor`（预留） | 控制面解耦 |
| **分布式调度** | 项目级 Redis 分布式锁（SET NX PX + token + Lua CAS + watchdog）、幂等键、Checkpoint CAS（WATCH/MULTI） | 分布式可靠性 |
| **沙箱隔离** | Docker warm pool、`cap_drop=ALL`、`no-new-privileges`、`network_disabled`、`user=nobody`、nano_cpus / memswap / pids_limit / tmpfs | 隔离与资源治理 |
| **零信任边界** | `safe_join_under`（realpath 校验防 symlink 逃逸）、`validate_workspace_dir`、`validate_relative_paths`、exec 走 argv list + timeout | 安全边界 |
| **确定性门禁** | Ruff + Mypy + Pytest 三层门禁；baseline 回归门禁（base 既有错误签名过滤）；增量测试影响面（import 依赖图传递闭包）；无测试 base 自动生成基线测试 | 门禁确定性 |
| **契约不可变** | 三层物理拦截：Analyzer/Planner 降级 context、Coder 拦截写入、Fixer 条件放行（仅 contracts.py 自身错误） | 边界纪律 |
| **AST 上下文工程** | `RepoMapper` 符号表/反向调用图、`ast_compressor` 切片+缝合+智能导包、`_skeletonize` context 骨架化 | 规模化上下文 |
| **大仓扩展性** | `LazyFileStore`（base 背靠磁盘 + overlay，Redis 只存 base_index + overlay）、`RepoIndex`（符号表/依赖图缓存，增量 update_file） | 大规模状态减负 |
| **防幻觉熔断** | Fixer 输出零变化熔断、`_detect_fixer_hallucination`（改名 `X → _X` / 凭空新增顶层符号，连续 2 次熔断）、`same_error_count >= 2` | 成本护栏 |
| **成本治理** | `Budget` 硬熔断（tokens_in/out、duration、sandbox_seconds）、`LLM_MODEL_FALLBACK`（仅服务端/网络错误触发）、错误归因分类 | SLA / 成本 |
| **可观测** | Trace JSON + `_metrics.jsonl`、错误归因聚合、Prometheus 文本导出 + 零依赖 HTTP `/metrics`、OTel 风格 `.otel.jsonl` | 可观测 |
| **评测闭环** | Benchmark Runner（固定任务集回放 + `git apply` + pytest 确定性评分：patch_apply_rate / regression_free_rate） | 数据驱动迭代 |
| **多轮持久化** | `persist=True` 写回 base；乐观锁（base hash）；`.snapshots/<task_id>/_manifest.json` 支持回滚 | 生产治理 |

---

## 架构图

### 全景（控制面 / 执行面 / 数据面）

```
┌───────────────────────────────────────────────────────────────────────────┐
│  Entry: scripts/smoke_existing.py · benchmark_runner.py · agent.py        │
└──────────────────────────────┬────────────────────────────────────────────┘
                               │ Celery task
┌──────────────────────────────▼────────────────────────────────────────────┐
│                  Control Plane（tasks.py + executors/）                    │
│                                                                            │
│  run_agent_task（瘦身入口）                                                 │
│    ├─ 幂等检查（idempotency.py: sha256(mode|project|requirement)）          │
│    ├─ 项目级分布式锁（locks.py: SET NX PX + token + Lua CAS + watchdog）    │
│    ├─ Executor 路由（executors/__init__.py）                               │
│    │     ├─ NativePipelineExecutor（现有状态机）                            │
│    │     └─ HeadlessCliExecutor（预留 Claude Code / Codex CLI）             │
│    └─ 结果落盘 + 幂等键处理（成功 keep / 失败 release）                     │
│                                                                            │
│  NativePipelineExecutor（状态机）                                          │
│    ANALYZING → PLANNING → EVALUATING → REVIEWING → FIXING → SUCCESS/FAILED │
│    ├─ Checkpoint CAS（state_store.py: Redis WATCH/MULTI + version）        │
│    ├─ BudgetTracker（budget.py: tokens / duration 硬熔断）                 │
│    ├─ Trace（tracer.py: Span / token / budget_tracker）                    │
│    └─ RepoIndex / LazyFileStore（大仓状态减负）                             │
└───────────────┬──────────────────────────────────┬────────────────────────┘
                │ call_llm（模型路由 + fallback）   │ call_mcp_sandbox
                ▼                                  ▼
┌───────────────────────────────┐   ┌───────────────────────────────────────┐
│  LLM Provider（DeepSeek 等）   │   │  MCP Server（mcp_server.py）           │
│  LIGHT / HEAVY 路由             │   │    └─ executor.py::run_test            │
│  LLM_MODEL_FALLBACK             │   │         ├─ warm_pool.py（Docker pool） │
└───────────────────────────────┘   │         ├─ security.py（零信任路径）    │
                                    │         ├─ Ruff / Mypy / Pytest        │
                                    │         └─ /var/tmp/wheels + pip 离线   │
                                    └───────────────────────────────────────┘
                                                │
┌───────────────────────────────────────────────▼───────────────────────────┐
│  Data Plane（Redis db=1 / ~/.coding_agent_cache/）                         │
│  - agent_state:<task_id>（CAS checkpoint，RepoIndex 持久化）               │
│  - project_lock:<project_id>（分布式锁）                                    │
│  - idem:<key> / task_result:<task_id>（幂等 + 结果）                        │
│  - workspaces/<project>/base + <project>/<session>（host 挂载 rw）         │
│  - traces/<task_id>.json + _metrics.jsonl + _otel.jsonl                    │
│  - benchmarks/<run_id>/report.json / metrics.prom / summary.md             │
└───────────────────────────────────────────────────────────────────────────┘
```

### 状态机

```
        ┌──────────────┐
        │  (existing)  │
        │  ANALYZING   │ ── RepoIndex 构建 / baseline 采集 / 基线测试生成
        └──────┬───────┘
               ▼
┌─────────┐  PLANNING  ┌─────────┐
│ (green) │ ─────────► │ (exist) │ ── Planner → Coder → Tester（契约拦截 + AST 缝合）
└────┬────┘            └────┬────┘
     │                      │
     └──────────┬───────────┘
                ▼
         ┌────────────┐  success  ┌────────────┐  PASS  ┌─────────┐
         │ EVALUATING │ ────────► │ REVIEWING  │ ─────► │ SUCCESS │
         │ (MCP 沙箱)  │           │  (diff 审查)│        └─────────┘
         └─────┬──────┘           └─────┬──────┘
               │ fail                   │ FAIL
               ▼                        ▼
         ┌────────────┐            ┌─────────┐
         │   FIXING   │ ◄──────────┘         │
         │ (AST 切片)  │ ──► attempt++ ──► EVALUATING
         └─────┬──────┘
               │ 熔断（same_error / 幻觉 / 预算 / attempt>max）
               ▼
           ┌────────┐
           │ FAILED │（保留 checkpoint/session 供排查）
           └────────┘
```

### 沙箱流水线（MCP + Warm Pool）

```
run_test(files, requirements, workspace_dir, test_targets, timeout)
  │
  ├─ [零信任] validate_relative_paths
  ├─ [依赖下载] pip download → GLOBAL_CACHE_DIR → deps_dir
  ├─ [池获取]   warm_pool.acquire()（健康检查 + 扩容兜底）
  ├─ [FS 准备]  _prepare_container_fs（ownership-aware，nobody/root 分用户）
  ├─ [注入]
  │    ├─ existing: host 侧写 session 目录（safe_join_under，777/666）
  │    └─ greenfield: put_archive /workspace
  ├─ [依赖安装] put_archive /var/tmp/wheels → pip install --no-index
  ├─ [静态门禁] Ruff（changed_files only）→ Mypy（全量 + baseline 过滤）
  ├─ [动态门禁] Pytest（existing: 受影响目标；greenfield: 全量）
  └─ [回收]     warm_pool.release（ownership-aware 清理 + 复用计数）
```

---

## 快速开始

```bash
# 0) 依赖
pip install -r requirements.txt
# Docker + Redis 就绪；~/.coding_agent_cache/workspaces/<project>/base 存在（存量模式）

# 1) 单测（零成本）
pytest tests/ -v

# 2) 启动 MCP Server + Celery Worker（另开终端）
python mcp_server.py
celery -A tasks worker --loglevel=info --concurrency=2

# 3) 端到端冒烟（存量迭代，1 次任务）
python scripts/smoke_existing.py --force-rerun

# 4) 可观测导出（零成本）
python scripts/export_metrics.py \
  --out-prom /tmp/agent_metrics.prom \
  --out-json /tmp/agent_metrics.json \
  --out-otel /tmp/agent_otel.jsonl

# 5) 一键 demo（分阶段，见 scripts/demo.sh）
bash scripts/demo.sh
```

---

## 关键设计决策（面试速查）

| 决策 | 选择 | 备选 | 理由 |
|---|---|---|---|
| 执行器抽象 | `Executor Protocol` + 路由 | 硬编码流水线 | 底层可替换；控制面不绑死 Prompt |
| 锁粒度 | 项目级串行 | 任务级/文件级 | 避免同 repo 并发写 base；文件级复杂度高收益小 |
| 幂等键 | `sha256(mode\|project\|requirement)` | 含 budget / 时间戳 | 预算属运行时保护不是语义标识；靠 `force_rerun` 绕过 |
| Checkpoint | Redis CAS（version） | 裸 set / 外部锁 | 第二道防线，防 Celery 重试 + worker 恢复脑裂 |
| 大仓状态 | `LazyFileStore` + `RepoIndex` | 全量 dict 进 Redis | 5000 文件 Redis 体积降 ~20×；索引不含源码 |
| 预算 | 硬熔断 + 保留 checkpoint | 仅告警 | 生产 Runtime 要经济护栏；失败现场要保留 |
| Fallback | 仅 5xx/限流/网络触发 | 全部错误 | 认证/参数错换模型无用，快速失败 |
| 错误归因 | `ExecResult.error_type` 枚举 | 自由文本 | 上层可做策略：换模型/换机器/告警 |
| 沙箱 wheel 路径 | `/var/tmp/wheels`（overlayfs） | `/tmp/wheels`（tmpfs） | daemon put_archive 无法访问容器私有 tmpfs |
| exec 形式 | argv list + timeout 包装 | str cmd | 绕开 docker-py shlex.split 歧义；防挂死 |
| 契约不可变 | 三层物理拦截 | 靠 Prompt 约束 | Prompt 约束不可靠，必须代码拦截 |

---

## 指标（`_metrics.jsonl` / Prometheus）

- `agent_tasks_total{status}` / `agent_tasks_by_mode_total{mode}`
- `agent_errors_total{error_type}`（`BUDGET_EXCEEDED / LLM_AUTH_ERROR / LLM_RATE_LIMITED / LLM_NETWORK / LLM_SERVER_ERROR / LLM_BAD_REQUEST / LLM_HALLUCINATION / SANDBOX_FAIL / ENV_ERROR / REVIEW_REJECTED / PIPELINE_FAILED`）
- `agent_tokens_total{model|role, direction}`
- `agent_task_duration_ms`（summary：sum/count + p50/p95/max）
- `agent_hallucination_tasks_total` / `agent_committed_tasks_total`

Benchmark 评分：`patch_apply_rate`、`regression_free_rate`、`avg_attempts`、`hallucination_tasks`、`circuit_breaker_tasks`。

---

## 目录结构（核心）

```
coding_agent_v1/
├── tasks.py                  # 控制面：状态机 + handler + 指标导出
├── executors/
│   ├── base.py               # Executor Protocol / TaskContext / ExecResult / Budget
│   ├── native.py             # NativePipelineExecutor（状态机包装 + 错误归因）
│   └── headless_cli.py       # HeadlessCliExecutor（预留）
├── locks.py / idempotency.py / state_store.py   # 分布式锁 / 幂等 / Checkpoint CAS
├── budget.py                 # BudgetTracker + BudgetExceededError
├── tracer.py                 # Span / Trace
├── file_store.py             # LazyFileStore（磁盘-backed）
├── repo_index.py             # RepoIndex（符号表/依赖图缓存 + 增量更新）
├── repo_mapper.py            # RepoMapper（支持 repo_index 快速路径）
├── ast_compressor.py         # 切片 / 缝合 / 智能导包
├── executor.py               # 沙箱执行（Ruff/Mypy/Pytest + 注入）
├── warm_pool.py              # Docker warm pool（强配额 + 健康检查）
├── security.py               # 零信任路径校验
├── mcp_server.py             # MCP tool 入口
├── prompts.py                # Planner/Coder/Tester/Fixer/Reviewer/Analyzer prompts
├── metrics_aggregator.py     # 聚合 + Prometheus 文本
├── otel_exporter.py          # OTLP JSON 风格导出
├── benchmark_runner.py       # 固定任务集回放 + 确定性评分
├── scripts/                  # smoke_existing / export_metrics / run_benchmark_suite / demo.sh
└── tests/                    # 87 个单测
```