# budget.py
"""任务级预算追踪与硬熔断。

挂在 Trace 上，供 call_llm / handler / executor 在关键点检查。
一旦超限抛 BudgetExceededError，由 Executor 上层捕获并熔断。
"""
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from executors.base import Budget


class BudgetExceededError(RuntimeError):
    """预算超限（硬熔断）。"""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"[BudgetExceeded:{kind}] {detail}")
        self.kind = kind
        self.detail = detail


class BudgetTracker:
    """任务预算追踪器。0 表示该维度不限。"""

    def __init__(self, budget: "Budget"):
        self.budget = budget
        self.start_time = time.time()

    def check_tokens(self, used_in: int, used_out: int) -> None:
        if self.budget.max_input_tokens and used_in > self.budget.max_input_tokens:
            raise BudgetExceededError(
                "tokens_in",
                f"输入 token 超限: {used_in} > {self.budget.max_input_tokens}",
            )
        if self.budget.max_output_tokens and used_out > self.budget.max_output_tokens:
            raise BudgetExceededError(
                "tokens_out",
                f"输出 token 超限: {used_out} > {self.budget.max_output_tokens}",
            )

    def check_duration(self) -> None:
        if not self.budget.max_duration_ms:
            return
        elapsed = int((time.time() - self.start_time) * 1000)
        if elapsed > self.budget.max_duration_ms:
            raise BudgetExceededError(
                "duration",
                f"任务耗时超限: {elapsed}ms > {self.budget.max_duration_ms}ms",
            )

    def elapsed_ms(self) -> int:
        return int((time.time() - self.start_time) * 1000)