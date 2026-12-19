# executors/headless_cli.py
"""预留：对接 Claude Code / Codex CLI 等 headless 模式的 Worker。

Runtime 层统一负责锁、预算、沙箱、门禁、Trace；
Executor 只负责"把任务交给底层 CLI 并解析产物"。

接入路线（下一阶段）：
  subprocess.run([cli, "--headless", "--cwd", workspace, requirement])
  → 解析 stdout 中的 unified diff / patch
  → ExecResult(status, files, patch, tokens_in, tokens_out, duration_ms)
"""
import shutil

from executors.base import ExecResult, TaskContext


class HeadlessCliExecutor:
    name = "headless_cli"

    def __init__(self, cli_name: str = "claude"):
        self.cli_name = cli_name

    def run(self, ctx: TaskContext) -> ExecResult:
        if not shutil.which(self.cli_name):
            return ExecResult(
                status="FAILED",
                error=f"CLI {self.cli_name} 未安装",
                error_type="ENV_ERROR",
            )
        raise NotImplementedError(
            f"HeadlessCliExecutor({self.cli_name}) 待接入："
            f"未来通过 subprocess 调用 headless 模式并解析 diff"
        )