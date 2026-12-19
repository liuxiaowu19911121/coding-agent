# executors/__init__.py
import os

from executors.base import Budget, ExecResult, Executor, TaskContext

__all__ = [
    "Budget",
    "ExecResult",
    "Executor",
    "TaskContext",
    "select_executor",
]


def select_executor(name: str | None, redis_client) -> Executor:
    """根据环境变量 / 参数选择 Executor。

    AGENT_EXECUTOR:
      - native_pipeline（默认）：现有 Planner/Coder/Tester/Fixer/Reviewer 状态机
      - headless_cli：预留外部 CLI（AGENT_HEADLESS_CLI 指定 cli 名）
    """
    name = name or os.getenv("AGENT_EXECUTOR", "native_pipeline")
    if name == "native_pipeline":
        # 延迟导入：native 依赖 tasks 里的 handler，顶层导入会循环
        from executors.native import NativePipelineExecutor
        return NativePipelineExecutor(redis_client)
    if name == "headless_cli":
        from executors.headless_cli import HeadlessCliExecutor
        return HeadlessCliExecutor(os.getenv("AGENT_HEADLESS_CLI", "claude"))
    raise ValueError(f"unknown executor: {name!r}")