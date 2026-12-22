# tests/test_step9c.py
import pytest

from budget import BudgetExceededError, BudgetTracker
from executors.base import Budget


# ---------------------------------------------------------- BudgetTracker
def test_budget_tokens_in_exceeded():
    t = BudgetTracker(Budget(max_input_tokens=100))
    t.check_tokens(50, 0)             # 未超
    with pytest.raises(BudgetExceededError) as ei:
        t.check_tokens(101, 0)
    assert ei.value.kind == "tokens_in"


def test_budget_tokens_out_exceeded():
    t = BudgetTracker(Budget(max_output_tokens=50))
    with pytest.raises(BudgetExceededError) as ei:
        t.check_tokens(0, 51)
    assert ei.value.kind == "tokens_out"


def test_budget_zero_means_unlimited():
    t = BudgetTracker(Budget(0, 0, 0, 0))
    t.check_tokens(10**9, 10**9)       # 不应抛
    t.check_duration()


def test_budget_duration_exceeded(monkeypatch):
    import budget as budget_mod

    fake_t = [1000.0]
    monkeypatch.setattr(budget_mod.time, "time", lambda: fake_t[0])

    t = BudgetTracker(Budget(max_duration_ms=1000))
    fake_t[0] = 1001.5   # 超 1.5s
    with pytest.raises(BudgetExceededError) as ei:
        t.check_duration()
    assert ei.value.kind == "duration"


# -------------------------------------------------- call_llm fallback 逻辑
def test_is_fallback_eligible():
    from tasks import _is_fallback_eligible

    class RateLimitError(Exception): pass
    class APITimeoutError(Exception): pass
    class APIConnectionError(Exception): pass
    class InternalServerError(Exception): pass
    class SomeRateLimitSubclass(RateLimitError): pass
    class AuthenticationError(Exception): pass

    assert _is_fallback_eligible(RateLimitError("x"))
    assert _is_fallback_eligible(APITimeoutError("x"))
    assert _is_fallback_eligible(APIConnectionError("x"))
    assert _is_fallback_eligible(InternalServerError("x"))
    assert _is_fallback_eligible(SomeRateLimitSubclass("x"))  # MRO 继承
    assert not _is_fallback_eligible(AuthenticationError("x"))


def test_call_llm_fallback_on_rate_limit(monkeypatch):
    import tasks as tasks_mod
    from tracer import Trace

    monkeypatch.setenv("LLM_MODEL_FALLBACK", "backup-model")
    monkeypatch.setattr(tasks_mod, "_select_model", lambda s: "primary-model")

    calls = []

    class RateLimitError(Exception): pass

    def fake_create(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "primary-model":
            raise RateLimitError("rate limited")

        class Usage:
            prompt_tokens = 10
            completion_tokens = 5

        class Choice:
            class Message:
                content = "hello-from-backup"
            message = Message()

        class Response:
            usage = Usage()
            choices = [Choice()]

        return Response()

    monkeypatch.setattr(tasks_mod.client.chat.completions, "create", fake_create)

    trace = Trace(task_id="t1")
    trace.budget_tracker = None

    out = tasks_mod.call_llm("sys", "user", trace, "Test")
    assert out == "hello-from-backup"
    assert calls == ["primary-model", "backup-model"]


def test_call_llm_no_fallback_for_auth_error(monkeypatch):
    import tasks as tasks_mod
    from tracer import Trace

    monkeypatch.setenv("LLM_MODEL_FALLBACK", "backup-model")
    monkeypatch.setattr(tasks_mod, "_select_model", lambda s: "primary-model")

    calls = []

    class AuthenticationError(Exception): pass

    def fake_create(**kwargs):
        calls.append(kwargs["model"])
        raise AuthenticationError("bad key")

    monkeypatch.setattr(tasks_mod.client.chat.completions, "create", fake_create)

    trace = Trace(task_id="t1")
    trace.budget_tracker = None

    with pytest.raises(AuthenticationError):
        tasks_mod.call_llm("sys", "user", trace, "Test")
    assert calls == ["primary-model"]   # 不 fallback


def test_call_llm_budget_exceeded_before_call(monkeypatch):
    import tasks as tasks_mod
    from tracer import Trace

    trace = Trace(task_id="t1")
    trace.total_prompt_tokens = 100
    trace.budget_tracker = BudgetTracker(Budget(max_input_tokens=50))

    with pytest.raises(BudgetExceededError):
        tasks_mod.call_llm("sys", "user", trace, "Test")


def test_call_llm_budget_exceeded_after_call(monkeypatch):
    import tasks as tasks_mod
    from tracer import Trace

    monkeypatch.setattr(tasks_mod, "_select_model", lambda s: "m1")

    class Usage:
        prompt_tokens = 100
        completion_tokens = 50

    class Choice:
        class Message:
            content = "ok"
        message = Message()

    class Response:
        usage = Usage()
        choices = [Choice()]

    monkeypatch.setattr(
        tasks_mod.client.chat.completions, "create",
        lambda **kwargs: Response(),
    )

    trace = Trace(task_id="t1")
    trace.total_prompt_tokens = 0
    trace.budget_tracker = BudgetTracker(Budget(max_input_tokens=50))

    with pytest.raises(BudgetExceededError) as ei:
        tasks_mod.call_llm("sys", "user", trace, "Test")
    assert ei.value.kind == "tokens_in"


# -------------------------------------------------------- error 归因分类
def test_classify_error():
    from executors.native import NativePipelineExecutor
    from tasks import AgentState

    class _DummyRedis:
        pass

    ex = NativePipelineExecutor(_DummyRedis())

    # 幻觉
    s = AgentState("r", mode="greenfield")
    s.same_error_count = 2
    assert ex._classify_error(s) == "LLM_HALLUCINATION"

    s = AgentState("r", mode="greenfield")
    s.fixer_hallucination_count = 2
    assert ex._classify_error(s) == "LLM_HALLUCINATION"

    # 沙箱
    s = AgentState("r", mode="greenfield")
    s.error_log = "MCP Server 网络调用失败: connection refused"
    assert ex._classify_error(s) == "SANDBOX_FAIL"

    s = AgentState("r", mode="greenfield")
    s.error_log = "沙箱执行异常: xxx"
    assert ex._classify_error(s) == "SANDBOX_FAIL"

    # 环境
    s = AgentState("r", mode="existing", workspace_dir="p/t")
    s.error_log = "base 目录 p/base 为空或不存在"
    assert ex._classify_error(s) == "ENV_ERROR"

    # Reviewer
    s = AgentState("r", mode="greenfield")
    s.error_log = "【代码审查未通过】\n..."
    assert ex._classify_error(s) == "REVIEW_REJECTED"

    # 默认
    s = AgentState("r", mode="greenfield")
    s.error_log = "unknown boom"
    assert ex._classify_error(s) == "PIPELINE_FAILED"


def test_classify_error_llm_exception_types():
    from executors.native import NativePipelineExecutor
    from tasks import AgentState

    class _DummyRedis:
        pass

    ex = NativePipelineExecutor(_DummyRedis())
    s = AgentState("r", mode="greenfield")

    class AuthenticationError(Exception): pass
    class RateLimitError(Exception): pass
    class APITimeoutError(Exception): pass
    class InternalServerError(Exception): pass
    class BadRequestError(Exception): pass

    assert ex._classify_error(s, exc=AuthenticationError("401")) == "LLM_AUTH_ERROR"
    assert ex._classify_error(s, exc=RateLimitError("429")) == "LLM_RATE_LIMITED"
    assert ex._classify_error(s, exc=APITimeoutError("timeout")) == "LLM_NETWORK"
    assert ex._classify_error(s, exc=InternalServerError("500")) == "LLM_SERVER_ERROR"
    assert ex._classify_error(s, exc=BadRequestError("400")) == "LLM_BAD_REQUEST"

    # 兼容旧签名（不传 exc）
    s2 = AgentState("r", mode="greenfield")
    s2.error_log = "Authentication Fails, Your api key is invalid"
    assert ex._classify_error(s2) == "LLM_AUTH_ERROR"


def test_native_executor_catches_llm_exception_and_returns_execresult(monkeypatch, tmp_path):
    """验证 LLM 异常被 Executor 捕获，返回结构化 ExecResult 而非冒泡，
    且 trace JSON 含 error_type。"""
    import json

    import fakeredis

    from executors.base import Budget, TaskContext
    from executors.native import NativePipelineExecutor
    import tasks as tasks_mod

    rc = fakeredis.FakeRedis(decode_responses=True)
    ex = NativePipelineExecutor(rc)

    monkeypatch.setattr(tasks_mod, "TRACES_DIR", str(tmp_path))

    ctx = TaskContext(
        task_id="t_llm_err",
        requirement="test",
        mode="greenfield",   # 初始 phase = PLANNING
        budget=Budget(),
    )

    class AuthenticationError(Exception):
        pass

    # 🌟 关键修复：greenfield 模式走 handle_planning，不是 handle_analyzing
    def fake_handle_planning(state, trace):
        raise AuthenticationError("401 invalid api key")

    monkeypatch.setattr("executors.native.handle_planning", fake_handle_planning)

    res = ex.run(ctx)

    # 断言 1：Executor 捕获异常，返回结构化 ExecResult
    assert res.status == "FAILED"
    assert res.error_type == "LLM_AUTH_ERROR"
    assert "AuthenticationError" in res.error

    # 断言 2：trace JSON 已落盘且含 error_type（可观测性不因异常丢失）
    trace_path = tmp_path / "t_llm_err.json"
    assert trace_path.exists(), f"trace 未导出: {trace_path}"
    data = json.loads(trace_path.read_text(encoding="utf-8"))
    assert data["extra"]["error_type"] == "LLM_AUTH_ERROR"
    assert "AuthenticationError" in data["extra"]["error"]


def test_native_executor_catches_llm_exception_existing_mode(monkeypatch, tmp_path):
    """存量模式：ANALYZING 阶段 LLM 认证异常应被捕获成 LLM_AUTH_ERROR。"""
    import json

    import fakeredis

    from executors.base import Budget, TaskContext
    from executors.native import NativePipelineExecutor
    import tasks as tasks_mod

    # 🌟 9c-2a-fix: 造真实 base 目录（9c-2a 后 native.py 走 LazyFileStore 读盘，
    # 不再调 load_base_files；mock 那个函数已失效）
    workspaces = tmp_path / "workspaces"
    (workspaces / "proj1" / "base" / "src").mkdir(parents=True)
    (workspaces / "proj1" / "base" / "src" / "a.py").write_text(
        "x = 1\n", encoding="utf-8"
    )

    # native.py 顶层 import 了 HOST_WORKSPACES_ROOT（已绑定引用），
    # 必须 monkeypatch 它而不是 tasks.HOST_WORKSPACES_ROOT
    monkeypatch.setattr(
        "executors.native.HOST_WORKSPACES_ROOT", str(workspaces)
    )
    monkeypatch.setattr(tasks_mod, "TRACES_DIR", str(tmp_path / "traces"))

    rc = fakeredis.FakeRedis(decode_responses=True)
    ex = NativePipelineExecutor(rc)

    ctx = TaskContext(
        task_id="t_llm_err_existing",
        requirement="test",
        mode="existing",
        project_id="proj1",
        workspace_dir="proj1/t1",
        budget=Budget(),
    )

    # _detect_base_dependencies 走真实也可，mock 掉更稳（避免读 tomllib / AST 扫描）
    monkeypatch.setattr(
        "executors.native._detect_base_dependencies",
        lambda f, p: [],
    )

    class AuthenticationError(Exception):
        pass

    def fake_handle_analyzing(state, trace):
        raise AuthenticationError("401 invalid api key")

    monkeypatch.setattr("executors.native.handle_analyzing", fake_handle_analyzing)

    res = ex.run(ctx)

    assert res.status == "FAILED"
    assert res.error_type == "LLM_AUTH_ERROR"
    assert "AuthenticationError" in res.error

    trace_path = tmp_path / "traces" / "t_llm_err_existing.json"
    assert trace_path.exists(), f"trace 未导出: {trace_path}"
    data = json.loads(trace_path.read_text(encoding="utf-8"))
    assert data["extra"]["error_type"] == "LLM_AUTH_ERROR"