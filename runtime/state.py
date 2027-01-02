# runtime/state.py

from file_store import LazyFileStore
from repo_index import RepoIndex

# ================= AgentState（扩展） =================
class AgentState:
    def __init__(
        self,
        requirement: str,
        mode: str = "greenfield",
        workspace_dir: str | None = None,
        persist: bool = False,              # 🌟 Step 8a
    ):
        self.requirement = requirement
        self.mode = mode
        self.workspace_dir = workspace_dir
        self.persist = persist              # 🌟 Step 8a
        self.base_hash: str | None = None   # 🌟 Step 8a
        self.committed: bool = False        # 🌟 Step 8a
        self.plan = ""
        self.files: dict[str, str] = {}
        self.original_files: dict[str, str] = {}   # 🌟 新增：base 快照（diff 基准）
        self.context_files: list[str] = []
        self.target_files: list[str] = []
        self.changed_files: set[str] = set()
        self.requirements: list[str] = []
        self.phase = "ANALYZING" if mode == "existing" else "PLANNING"
        self.attempt = 1
        self.max_attempts = 5
        self.error_log = ""
        self.last_error_hash = None
        self.same_error_count = 0
        self.is_success = False
        self.baseline_signatures: set[str] = set()   # 🌟 新增
        # 🌟 Step 6b: Fixer 幻觉防御
        self.last_fixer_output_hash: str | None = None
        self.fixer_hallucination_count: int = 0
        # 🌟 Step 7b
        self.baseline_tests_generated: bool = False
        # 🌟 Step 9a: Checkpoint CAS 版本号（旧数据缺省 0）
        self.version: int = 0
        # 🌟 9c-2b: 轻量仓库索引（存量模式构建，随 checkpoint 持久化）
        self.repo_index = None
        # 🌟 stage2: 子任务 DAG 模式
        self.subtask_mode: bool = False
        self.subtask_dag: dict | None = None
        self.subtask_results: dict[str, str] = {}
        self.subtask_task_ids: dict[str, str] = {}
        self.parent_acceptance: str = ""
        self.decomposition_fallback_reason: str = ""
        # 🌟 stage3-3c: 轨迹层 attempt 结构化摘要（每轮 Fixer 后写入）
        self.attempt_summaries: list[dict] = []
        # 🌟 stage3-3c day2
        self.recent_error_logs: list[str] = []
        self.subtask_summaries: dict[str, dict] = {}
        # 🌟 stage3-3a day4
        self.context_provider_stats: list[dict] = []

    def to_dict(self):
        d = {
            "requirement": self.requirement,
            "mode": self.mode,
            "workspace_dir": self.workspace_dir,
            "plan": self.plan,
            "context_files": self.context_files,
            "target_files": self.target_files,
            "changed_files": list(self.changed_files),
            "requirements": self.requirements,
            "phase": self.phase,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "error_log": self.error_log,
            "last_error_hash": self.last_error_hash,
            "same_error_count": self.same_error_count,
            "is_success": self.is_success,
            "baseline_signatures": list(self.baseline_signatures),
            "last_fixer_output_hash": self.last_fixer_output_hash,
            "fixer_hallucination_count": self.fixer_hallucination_count,
            "baseline_tests_generated": self.baseline_tests_generated,
            "persist": self.persist,
            "base_hash": self.base_hash,
            "committed": self.committed,
            "version": self.version,
            "repo_index": (
                self.repo_index.to_dict() if self.repo_index is not None else None
            ),
            # 🌟 stage2
            "subtask_mode": self.subtask_mode,
            "subtask_dag": self.subtask_dag,
            "subtask_results": dict(self.subtask_results),
            "subtask_task_ids": dict(self.subtask_task_ids),
            "parent_acceptance": self.parent_acceptance,
            "decomposition_fallback_reason": self.decomposition_fallback_reason,
            # 🌟 stage3-3c
            "attempt_summaries": list(self.attempt_summaries),
            # 🌟 stage3-3c day2
            "recent_error_logs": list(self.recent_error_logs),
            "subtask_summaries": dict(self.subtask_summaries),
            # 🌟 stage3-3a day4
            "context_provider_stats": list(self.context_provider_stats),
        }
        # 🌟 9c-2a: files 序列化分支（LazyFileStore → persist_dict；dict → 原样）
        if isinstance(self.files, LazyFileStore):
            d["files_kind"] = "lazy"
            d["files"] = None
            d["files_persist"] = self.files.to_persist_dict()
        else:
            d["files_kind"] = "dict"
            d["files"] = self.files
            d["files_persist"] = None

        if isinstance(self.original_files, LazyFileStore):
            d["original_files_kind"] = "lazy"
            d["original_files"] = None
            d["original_files_persist"] = self.original_files.to_persist_dict()
        else:
            d["original_files_kind"] = "dict"
            d["original_files"] = self.original_files
            d["original_files_persist"] = None

        return d

    @classmethod
    def from_dict(cls, data: dict):
        state = cls(
            requirement=data["requirement"],
            mode=data.get("mode", "greenfield"),
            workspace_dir=data.get("workspace_dir"),
        )
        state.plan = data.get("plan", "")

        # 🌟 9c-2a: files 反序列化
        files_kind = data.get("files_kind", "dict")
        if files_kind == "lazy":
            persist = data.get("files_persist")
            state.files = LazyFileStore.from_persist_dict(persist) if persist else {}
        else:
            state.files = data.get("files") or {}

        of_kind = data.get("original_files_kind", "dict")
        if of_kind == "lazy":
            persist = data.get("original_files_persist")
            state.original_files = LazyFileStore.from_persist_dict(persist) if persist else {}
        else:
            state.original_files = data.get("original_files") or {}

        state.context_files = data.get("context_files", [])
        state.target_files = data.get("target_files", [])
        state.changed_files = set(data.get("changed_files", []))
        state.requirements = data.get("requirements", [])
        state.phase = data.get("phase", "PLANNING")
        state.attempt = data.get("attempt", 1)
        state.max_attempts = data.get("max_attempts", 5)
        state.error_log = data.get("error_log", "")
        state.last_error_hash = data.get("last_error_hash")
        state.same_error_count = data.get("same_error_count", 0)
        state.is_success = data.get("is_success", False)
        state.baseline_signatures = set(data.get("baseline_signatures", []))
        state.last_fixer_output_hash = data.get("last_fixer_output_hash")
        state.fixer_hallucination_count = data.get("fixer_hallucination_count", 0)
        state.baseline_tests_generated = data.get("baseline_tests_generated", False)
        state.persist = data.get("persist", False)
        state.base_hash = data.get("base_hash")
        state.committed = data.get("committed", False)
        state.version = int(data.get("version", 0))
        ri = data.get("repo_index")
        state.repo_index = RepoIndex.from_dict(ri) if ri else None
        # 🌟 stage2
        state.subtask_mode = bool(data.get("subtask_mode", False))
        state.subtask_dag = data.get("subtask_dag")
        state.subtask_results = dict(data.get("subtask_results") or {})
        state.subtask_task_ids = dict(data.get("subtask_task_ids") or {})
        state.parent_acceptance = data.get("parent_acceptance", "")
        state.decomposition_fallback_reason = data.get("decomposition_fallback_reason", "")
        # 🌟 stage3-3c
        state.attempt_summaries = list(data.get("attempt_summaries") or [])
        # 🌟 stage3-3c day2
        state.recent_error_logs = list(data.get("recent_error_logs") or [])
        state.subtask_summaries = dict(data.get("subtask_summaries") or {})
        # 🌟 stage3-3a day4
        state.context_provider_stats = list(data.get("context_provider_stats") or [])
        return state