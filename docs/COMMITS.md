# Git 时间线（面试 show git log 用）

| Tag / Commit | Step | 主题 |
|---|---|---|
| v0.4 ~ v0.8c | 4 ~ 8c | 存量迭代全链路、MCP+warm pool、契约三层拦截、AST 切片/缝合、baseline 门禁、Reviewer diff、增量测试、Patch 导出、persist 乐观锁+快照、Trace |
| v0.9a | 9a | Executor 插件化 + 分布式锁 + 幂等 + Checkpoint CAS |
| v0.9b | 9b | 沙箱零信任 + 强配额 + warm pool 治理（+ argv/tmpfs/ownership 三回归修复） |
| v0.9c1 | 9c-1 | 预算硬熔断 + 模型 fallback + 错误归因（+ LLM 异常转结构化 ExecResult） |
| v0.9c2 | 9c-2 | LazyFileStore（9c-2a）+ RepoIndex 增量索引（9c-2b） |
| v0.9c3 | 9c-3 | Benchmark Runner + 错误归因聚合 + Prometheus/OTel 导出 |

演示命令：

```bash
git log --oneline --decorate
git show --stat v0.9b
```