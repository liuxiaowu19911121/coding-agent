# Architecture Deep Dive

> 按"控制面可靠性 → 沙箱隔离 → 上下文工程 → 成本治理 → 可观测与评测"五层展开。

## 1. 控制面可靠性（Step 9a）

### 1.1 项目级分布式锁（locks.py）
- `SET project_lock:<project_id> <token> NX PX ttl` 原子抢占
- value 为随机 token；释放/续期走 **Lua CAS**（值匹配才 DEL/PEXPIRE）——防锁被抢后被旧持有者误删
- watchdog 后台线程每 TTL/3 续期；TTL 是安全阀，不是进度指示
- `wait_timeout` 与 Celery 并发配合，避免死等占 worker

### 1.2 幂等键（idempotency.py）
- `sha256(mode|project_id|requirement)` → `idem:<key> -> task_id`
- 已有结果 → 直接返回 `task_result:<task_id>`；执行中 → 返回 `PENDING + 已有 task_id`
- 成功 keep TTL 3600s；失败/Ctrl+C（`except BaseException`）release 允许重试

### 1.3 Checkpoint CAS（state_store.py）
- `WATCH key → 读 version → MULTI → set(version+1) → EXEC`
- `AgentState.version` 默认 0，兼容旧 checkpoint
- 冲突时 Executor 重读最新状态继续（同 task_id 重试残留更合理）

### 1.4 为什么需要两层
- 锁 = 第一道防线（同 project 串行）
- CAS = 第二道防线（Celery 重试 + worker 异常恢复下两个 worker 写同一 task）

---

## 2. 沙箱隔离与零信任（Step 9b）

### 2.1 容器强配额（warm_pool.py）
`mem_limit=512m` + `memswap_limit=mem_limit`（禁 swap）+ `nano_cpus=1` + `pids_limit=128` +
`tmpfs /tmp size=128m` + `cap_drop=["ALL"]` + `security_opt=["no-new-privileges"]` +
`network_disabled=True` + `user=nobody`。

### 2.2 零信任路径（security.py）
- `safe_join_under(root, rel)`：拒绝绝对路径、`..`、null 字节；**realpath 必须落在 root 内**（防 symlink 逃逸）
- `validate_workspace_dir`：`project/session` 两段，拒绝 `.` `..` `\\` null
- `chmod_world_writable_safe`：**跳过 symlink**，避免 chmod 跟随到 host 外部

### 2.3 exec 三条铁律
1. **argv list 传 docker**（绕开 docker-py 对 str cmd 的 shlex.split——`&&` 会被当位置参数）
2. **`timeout -k 5 N sh -c ...` 包装**（TERM → KILL；exit 124/137 标注）
3. 关键路径 `raise_on_error=True`（静默吞 `exit 127` 会级联成 `put_archive 404` 误报）

### 2.4 两个踩过的深层坑
- **tmpfs 不可 put_archive**：daemon 侧 `/proc/<pid>/root/tmp/...` 看不到容器私有 tmpfs → wheel 缓存改 `/var/tmp/wheels`（overlayfs），`/tmp` 保留 tmpfs 做隔离
- **ownership-aware**：`cap_drop=ALL` 下 root 无 `CAP_FOWNER`/`CAP_DAC_OVERRIDE` → `/workspace`（nobody 属主）用 nobody 清，`/var/tmp/wheels`（root 属主）用 root 清

### 2.5 warm pool 治理
- acquire 前健康检查（reload + 小 exec 探测），不健康销毁重建
- release 按属主完整清理 + 复用计数（`MAX_REUSE_PER_CONTAINER=50` 达上限销毁重建）

---

## 3. 上下文工程与确定性门禁（Step 4~8）

### 3.1 契约不可变三层拦截
1. Analyzer/Planner：`contracts.py` 强制降级 context_files
2. Coder：拦截 contracts.py 写入
3. Fixer：仅当错误明确命中 `contracts.py` 自身（empty-body / Missing return / syntax / unused-ignore）且非签名不兼容类错误时条件放行

### 3.2 Baseline 回归门禁
- ANALYZING 末尾对未改动 session 跑 Mypy+Pytest，提取归一化错误签名（**忽略行号**）
- EVALUATING 自动过滤既有错误；全是既有错误 → 视为通过
- 无测试 base 自动生成基线测试（验证通过才保留，失败回滚）；pytest `collected 0 items` 存量视为通过

### 3.3 增量测试影响面
- 文件级 import 依赖图 + 传递闭包；变更涉及 `contracts.py/conftest.py/__init__.py/pyproject.toml` → 回退全量；受影响比例过高回退全量
- `test_targets` 在 executor 侧白名单校验（tests/ 前缀、.py 后缀、禁 `..`）

### 3.4 Fixer 防幻觉
- `same_error_count >= 2` 熔断；`last_fixer_output_hash` 零变化熔断
- `_detect_fixer_hallucination`：改名（`X → _X`）与 error_log 未提及的凭空新增顶层符号；连续 2 次熔断；error_log 明确缺失符号进白名单豁免

### 3.5 AST 上下文
- `RepoMapper`：符号表 + 反向调用图（import alias 还原全路径）
- `compress_multi_files`：报错行切片 + 双向溯源（正向定义 / 反向调用方）
- `stitch_multi_files`：AST 缝合 + 智能导包 + typing 兜底 + 分层导入校验（生产禁导测试、测试互不导、contracts 只导标准库）

---

## 4. 大仓扩展性（Step 9c-2）

### 4.1 LazyFileStore（9c-2a）
- `state.files` 存量模式背靠 `base` 目录（只读）+ `overlay`（变更内容）+ `deleted`
- dict-like 接口透明兼容所有 handler
- Redis 只存 `base_index`（path → sha256）+ `overlay` + `deleted`；**不存 base 文件内容**
- 读路径：overlay → base_cache → 磁盘（`safe_join_under`）
- 适配点：`stitch_multi_files` 只 copy fixed_files keys；`_stitch_and_apply` 保持类型并返回 `state.files`（防"原地修改返回 None"误用）；`_build_final_patch`/`_commit_state_to_base` 只处理 touched；`_compute_files_hash` 统一算法（dict vs lazy 结果相同）

### 4.2 RepoIndex（9c-2b）
- 轻量 JSON 索引：`file_to_module` / `module_symbols` / `local_imports` / `file_deps` / `reverse_callers` / `file_hashes`（**不含源码、不含 AST 节点**）
- 启动构建一次随 checkpoint 持久化；`update_file` 增量重解析单文件（完整替换该文件贡献）
- 热路径：`_compute_affected_tests` O(1)/O(k) 图遍历；`RepoMapper(files, repo_index=idx)` 跳过全量 AST；`resolve_symbol` 走 local_imports 快速路径
- `repo_index=None` 全部回退旧逻辑 → 纯性能优化不改语义

---

## 5. 成本治理与错误归因（Step 9c-1）

### 5.1 预算硬熔断（budget.py）
- `Budget`：`max_input_tokens / max_output_tokens / max_duration_ms / max_sandbox_seconds`（0=不限）
- `BudgetTracker` 挂 `Trace`，每任务独立；`call_llm` 调用前/后检查；状态机每轮检查 duration
- 超限 → `BudgetExceededError` → `ExecResult(FAILED, error_type=BUDGET_EXCEEDED)`，**保留 checkpoint/session、不提交 persist**

### 5.2 模型 fallback
- 仅 `RateLimitError / APITimeoutError / APIConnectionError / InternalServerError / ServiceUnavailableError`（MRO 遍历识别子类）
- 认证/参数错误**不 fallback**（换模型无用，快速失败）
- Span 记录 `model` / `fallback_from` / `error`（异常也 add_span）

### 5.3 错误归因分层
- LLM/沙箱异常 → Executor 捕获 → `ExecResult(FAILED, error_type)` + trace
- Redis/Docker 挂 → 冒泡 Celery FAILURE（任务根本无法执行，需运维介入，不伪装业务失败）
- `_classify_error(exc)`：MRO 优先 → state 计数器（幻觉）→ error_log 文本特征

---

## 6. 可观测与评测（Step 9c-3）

- `_metrics.jsonl`：每任务一行摘要（含 error_type / committed / patch_length / 熔断计数）
- `metrics_aggregator.py`：按 status/error_type/model/role/mode/project 聚合 + p50/p95
- Prometheus 文本 + 零依赖 HTTP `/metrics`（stdlib `ThreadingHTTPServer`）
- `otel_exporter.py`：OTLP 风格 `resourceSpans/scopeSpans`，确定性 traceId/spanId，`.otel.jsonl`
- `benchmark_runner.py`：suite 回放 + `git apply` + pytest 评分 → `report.json / summary.md / metrics.prom / _tasks.jsonl`