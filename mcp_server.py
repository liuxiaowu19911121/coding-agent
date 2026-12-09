# mcp_server.py
import json
# v1: from mcp.server.fastmcp import FastMCP
from mcp.server import MCPServer # v2 新路径
from executor import run_test

# v1: mcp = FastMCP("Agent-Sandbox")
mcp = MCPServer("Agent-Sandbox") # v2 新类名

@mcp.tool()
def run_sandbox_test(files: dict[str, str], requirements: list[str]) -> str:
    print(f"\n🚀 [MCP Server] 接收到沙箱执行请求，包含 {len(files)} 个文件！", flush=True)
    try:
        success, error_log, updated_files = run_test(files, requirements)
        result = {
            "success": success,
            "error_log": error_log,
            "updated_files": updated_files
        }
        print(f"✅ [MCP Server] 执行完毕，状态: {success}", flush=True)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        print(f"❌ [MCP Server] 执行发生异常: {e}", flush=True)
        return json.dumps({"success": False, "error_log": str(e), "updated_files": files})

if __name__ == "__main__":
    # 🌟 2.x 推荐：使用 streamable-http 模式
    mcp.run(transport='streamable-http', host="0.0.0.0", port=8000)