#!/usr/bin/env python3
"""端到端存量迭代冒烟脚本（persist=False，不修改 base）。"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import argparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tasks import HOST_WORKSPACES_ROOT, redis_client, run_agent_task  # noqa: E402


def check_prereqs() -> bool:
    try:
        redis_client.ping()
    except Exception as e:
        print(f"❌ Redis 不可用: {e}")
        return False

    with socket.socket() as s:
        s.settimeout(1)
        if s.connect_ex(("127.0.0.1", 8000)) != 0:
            print("❌ MCP Server (127.0.0.1:8000) 未启动；请先运行: python mcp_server.py")
            return False
    return True


def main() -> int:
    if not check_prereqs():
        return 2

    parser = argparse.ArgumentParser()
    parser.add_argument("--force-rerun", action="store_true",
                    help="跳过幂等检查，强制重跑")
    args = parser.parse_args()

    project_id = "project_study"
    base_dir = os.path.join(HOST_WORKSPACES_ROOT, project_id, "base")
    if not os.path.isdir(base_dir):
        print(f"❌ base 目录不存在: {base_dir}")
        return 2

    agg_path = os.path.join(base_dir, "src", "aggregator.py")
    agg_code = open(agg_path, encoding="utf-8").read() if os.path.isfile(agg_path) else ""

    if "def filter_by_level" in agg_code:
        requirement = (
            "给 log-analyzer 增加按 level 计数的能力：\n"
            "在 src/aggregator.py 中新增 count_by_level(logs, level) 函数，\n"
            "返回匹配 level 的日志条数（int）。\n"
        )
    else:
        requirement = (
            "给 log-analyzer 增加一个按 level 过滤的统计能力：\n"
            "在 src/aggregator.py 中新增 filter_by_level(logs, level) 函数，\n"
            "返回一个 list[ParsedLog]，只包含 level 匹配的日志。\n"
        )

    print("🚀 运行存量迭代冒烟任务（persist=False，不修改 base）...")
    # 调用时透传
    result = run_agent_task.apply(
        args=(requirement, project_id, False, None, args.force_rerun)
    ).get()
    print("STATUS:", result.get("status"))
    if "error" in result:
        print("ERROR:", result["error"])

    patch = result.get("patch", "")
    print("PATCH LENGTH:", len(patch))
    if result.get("status") != "SUCCESS" or not patch:
        return 1

    tmpdir = tempfile.mkdtemp(prefix="agent_smoke_")
    repo = os.path.join(tmpdir, "repo")
    shutil.copytree(base_dir, repo)
    patch_path = os.path.join(tmpdir, "agent.patch")
    with open(patch_path, "w", encoding="utf-8") as f:
        f.write(patch)

    def run(cmd, cwd):
        print(f"\n$ {' '.join(cmd)}")
        p = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
        if p.stdout:
            print(p.stdout[-2000:])
        if p.stderr:
            print(p.stderr[-1000:], file=sys.stderr)
        return p.returncode

    try:
        if run(["git", "init", "-q"], repo) != 0:
            return 1
        run(["git", "add", "-A"], repo)
        run(
            ["git", "-c", "user.email=smoke@local", "-c", "user.name=smoke",
             "commit", "-q", "-m", "base"],
            repo,
        )

        if run(["git", "apply", patch_path], repo) != 0:
            print("❌ git apply 失败")
            return 1

        env = os.environ.copy()
        env["PYTHONPATH"] = repo
        p = subprocess.run(
            [sys.executable, "-m", "pytest", ".", "-q"],
            cwd=repo, env=env, text=True, capture_output=True,
        )
        if p.stdout:
            print(p.stdout[-2000:])
        if p.stderr:
            print(p.stderr[-1000:], file=sys.stderr)
        if p.returncode != 0:
            print("❌ pytest 失败")
            return 1

        print("\n✅ 冒烟成功：任务 SUCCESS + git apply 成功 + pytest 通过")
        return 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
