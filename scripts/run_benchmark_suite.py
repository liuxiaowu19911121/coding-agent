#!/usr/bin/env python3
"""运行 Benchmark Suite（固定任务集回放 + 评分）。

suite JSON 示例：
[
  {
    "id": "existing_filter_by_level",
    "requirement": "在 src/aggregator.py 新增 filter_by_level...",
    "project_id": "project_study",
    "base_dir": "~/.coding_agent_cache/workspaces/project_study/base",
    "persist": false
  },
  {
    "id": "greenfield_binary_search",
    "requirement": "实现二分查找 binary_search(arr, target)",
    "project_id": null
  }
]
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from benchmark_runner import run_benchmark_suite  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--suite", required=True, help="suite JSON 文件路径")
    p.add_argument("--run-id", default=None)
    p.add_argument("--traces-dir", default=None)
    p.add_argument("--out-dir", default=None)
    p.add_argument("--no-eval-patch", action="store_true",
                   help="跳过 git apply / pytest 评分")
    args = p.parse_args()

    with open(args.suite, "r", encoding="utf-8") as f:
        specs = json.load(f)

    for s in specs:
        if s.get("base_dir"):
            s["base_dir"] = os.path.expanduser(s["base_dir"])

    report = run_benchmark_suite(
        specs,
        run_id=args.run_id,
        traces_dir=args.traces_dir,
        out_dir=args.out_dir,
        evaluate_patch=not args.no_eval_patch,
    )
    print("\n" + "=" * 50)
    print("📊 Benchmark Summary")
    print("=" * 50)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("\n📁 输出:")
    for k, v in report.get("paths", {}).items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())