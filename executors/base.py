# executors/base.py
"""Executor 插件化抽象层。

设计目标：
- 控制面（run_agent_task）只依赖此 Protocol，不绑定具体实现
- 底层 Worker 可替换：NativePipelineExecutor（现有状态机）↔ HeadlessCliExecutor（Claude Code / Codex CLI 等）
- TaskContext 承载 Runtime 层的调度意图（锁/幂等/预算/租户）
- ExecResult 是统一收口，供上层做幂等存储、Trace 聚合、成本计量
"""
import os
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class Budget:
    """任务级预算（9c-1 硬熔断用；9a 只做载体和参数透传）。"""
    max_input_tokens: int = 0      # 0 = 不限
    max_output_tokens: int = 0
    max_duration_ms: int = 0
    max_sandbox_seconds: int = 0

    @classmethod
    def from_env(cls) -> "Budget":
        return cls(
            max_input_tokens=int(os.getenv("BUDGET_MAX_IN_TOKENS", "0") or 0),
            max_output_tokens=int(os.getenv("BUDGET_MAX_OUT_TOKENS", "0") or 0),
            max_duration_ms=int(os.getenv("BUDGET_MAX_DURATION_MS", "0") or 0),
            max_sandbox_seconds=int(os.getenv("BUDGET_MAX_SANDBOX_SEC", "0") or 0),
        )


@dataclass
class TaskContext:
    """Runtime 下发给 Executor 的任务上下文。"""
    task_id: str
    requirement: str
    mode: str                          # "greenfield" | "existing"
    project_id: str | None = None
    workspace_dir: str | None = None   # "project_id/task_id"
    persist: bool = False
    budget: Budget = field(default_factory=Budget)
    tenant_id: str | None = None       # 9c-1 租户预算熔断预留
    enable_decomposer: bool = False    # 🌟 stage2: 子任务 DAG 模式开关（默认关闭）


@dataclass
class ExecResult:
    """Executor 统一返回值。"""
    status: str                         # "SUCCESS" | "FAILED"
    files: dict[str, str] = field(default_factory=dict)
    patch: str = ""
    error: str = ""
    error_type: str | None = None       # 9c-1: LLM_HALLUCINATION / SANDBOX_FAIL / ENV_ERROR / PIPELINE_FAILED
    tokens_in: int = 0
    tokens_out: int = 0
    duration_ms: int = 0
    committed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


class Executor(Protocol):
    """所有 Worker 的统一契约。"""
    name: str

    def run(self, ctx: TaskContext) -> ExecResult: ...