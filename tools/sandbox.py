# tools/sandbox.py
import asyncio
import json
import threading
import traceback

from concurrent.futures import ThreadPoolExecutor
from mcp import Client

# ================= MCP 异步执行器 =================
class MCPAsyncExecutor:
    def __init__(self, max_workers=5):
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="MCP_Worker")
        self._local = threading.local()

    def _get_loop(self):
        if not hasattr(self._local, "loop"):
            self._local.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._local.loop)
        return self._local.loop

    def execute(self, coro):
        def _run_in_thread():
            loop = self._get_loop()
            return loop.run_until_complete(coro)
        future = self.executor.submit(_run_in_thread)
        return future.result()


mcp_executor = MCPAsyncExecutor(max_workers=5)


def call_mcp_sandbox(
    files: dict,
    requirements: list,
    workspace_dir: str | None = None,
    test_targets: list[str] | None = None,
    sandbox_timeout: int | None = None,   # 🌟 9c-1
) -> tuple[bool, str, dict]:
    args = {"files": files, "requirements": requirements}
    if workspace_dir:
        args["workspace_dir"] = workspace_dir
    if test_targets:
        args["test_targets"] = test_targets
    if sandbox_timeout:
        args["sandbox_timeout"] = int(sandbox_timeout)

    async def _async_call():
        async with Client("http://127.0.0.1:8000/mcp") as mcp_client:
            res = await mcp_client.call_tool("run_sandbox_test", arguments=args)
            if hasattr(res, 'content') and len(res.content) > 0:
                return json.loads(res.content[0].text)
            return {"success": False, "error_log": "MCP Server 返回了空内容", "updated_files": files}

    try:
        res_dict = mcp_executor.execute(_async_call())
        return res_dict["success"], res_dict["error_log"], res_dict["updated_files"]
    except Exception as e:
        print(f"[Celery] MCP 网络调用失败:\n{traceback.format_exc()}")
        return False, f"MCP Server 网络调用失败: {str(e)}", files