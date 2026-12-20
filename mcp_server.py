# mcp_server.py
import json
from mcp.server import MCPServer
from executor import run_test, init_pool, IMAGE_NAME

mcp = MCPServer("Agent-Sandbox")


@mcp.tool()
def run_sandbox_test(
    files: dict[str, str] | None = None,
    requirements: list[str] | None = None,
    workspace_dir: str | None = None,
    test_targets: list[str] | None = None,
    sandbox_timeout: int | None = None,   # 🌟 9c-1: pytest 阶段单次超时（秒）
) -> str:
    """
    执行沙箱测试。

    - files: 绿地模式=全量；存量模式=本轮 changed_files 的新内容
    - requirements: 依赖包列表
    - workspace_dir: 存量模式必填，形如 "project_x/session_abc"
    - test_targets: 存量模式增量验证目标
    - sandbox_timeout: pytest 阶段单次超时（秒）；None 用默认 15
    """
    print(
        f"\n🚀 [MCP Server] 接收到沙箱执行请求："
        f"files={len(files or {})} 个, workspace_dir={workspace_dir}, "
        f"sandbox_timeout={sandbox_timeout}",
        flush=True,
    )
    try:
        run_kwargs = {
            "files": files or {},
            "requirements": requirements or [],
            "workspace_dir": workspace_dir,
            "test_targets": test_targets,
        }
        if sandbox_timeout:
            run_kwargs["timeout"] = int(sandbox_timeout)
        success, error_log, updated_files = run_test(**run_kwargs)
        result = {
            "success": success,
            "error_log": error_log,
            "updated_files": updated_files,
        }
        print(f"✅ [MCP Server] 执行完毕，状态: {success}", flush=True)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        print(f"❌ [MCP Server] 执行发生异常: {e}", flush=True)
        return json.dumps(
            {"success": False, "error_log": str(e), "updated_files": files or {}},
            ensure_ascii=False,
        )


if __name__ == "__main__":
    init_pool(IMAGE_NAME, pool_size=2)
    mcp.run(transport='streamable-http', host="0.0.0.0", port=8000)