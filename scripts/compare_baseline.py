#!/usr/bin/env python3
"""对比最新 Benchmark / Iterative Suite 与 baseline_v0 的 delta。

用法：
  # 默认：对比最新绿地 + 最新存量
  python scripts/compare_baseline.py

  # 只对比绿地 / 只对比存量
  python scripts/compare_baseline.py --only greenfield
  python scripts/compare_baseline.py --only iterative

  # 指定某次绿地 run（调试/回溯用）
  python scripts/compare_baseline.py \
    --bench-dir ~/.coding_agent_cache/benchmarks/bench_20261225_011244_56922c

  # 指定某次存量 run
  python scripts/compare_baseline.py \
    --iter-dir ~/.coding_agent_cache/iterative_benchmarks/iter_20261225_015205_a81537

  # 机器可读（CI/表格用）
  python scripts/compare_baseline.py --json > /tmp/delta.json
"""
import argparse
import glob
import json
import os
import sys

DEFAULT_BASELINE = "baseline_v0/baseline_v0.json"
DEFAULT_BENCH_ROOT = os.path.expanduser("~/.coding_agent_cache/benchmarks")
DEFAULT_ITER_ROOT = os.path.expanduser("~/.coding_agent_cache/iterative_benchmarks")


def _latest_dir(root: str) -> str | None:
    if not os.path.isdir(root):
        return None
    dirs = [d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d)]
    if not dirs:
        return None
    return sorted(dirs, key=os.path.getmtime)[-1]


def _load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _delta(new, old):
    if new is None or old is None:
        return None
    try:
        return new - old
    except TypeError:
        return None


def _fmt(v, pct=False):
    if v is None:
        return "-"
    if pct:
        try:
            return f"{float(v) * 100:.1f}%"
        except Exception:
            return str(v)
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def compare_greenfield(baseline: dict, bench_dir: str | None) -> dict | None:
    b = baseline.get("greenfield_benchmark_13")
    if not b:
        print("⚠️ baseline 缺少 greenfield_benchmark_13")
        return None
    if bench_dir is None:
        bench_dir = _latest_dir(DEFAULT_BENCH_ROOT)
    if not bench_dir:
        print("⚠️ 未找到 bench_* 目录")
        return None

    report_path = os.path.join(bench_dir, "report.json")
    if not os.path.isfile(report_path):
        print(f"⚠️ 缺少 {report_path}")
        return None
    new = _load_json(report_path).get("summary", {}) or {}

    print(f"\n=== 绿地 Benchmark 对比 (latest: {os.path.basename(bench_dir)}) ===")
    rows = [
        ("success_rate", b.get("success_rate"), new.get("success_rate"), True),
        ("patch_apply_rate", b.get("patch_apply_rate"), new.get("patch_apply_rate"), True),
        ("regression_free_rate", b.get("regression_free_rate"), new.get("regression_free_rate"), True),
        ("avg_attempts", b.get("avg_attempts"), new.get("avg_attempts"), False),
        ("tokens_in", b.get("tokens_in"), new.get("total_tokens_in"), False),
        ("tokens_out", b.get("tokens_out"), new.get("total_tokens_out"), False),
        ("avg_ms", b.get("avg_ms"), new.get("avg_ms"), False),
        ("p95_ms", b.get("p95_ms"), new.get("p95_ms"), False),
    ]
    out = {"bench_dir": bench_dir}
    for name, old_v, new_v, is_pct in rows:
        d = _delta(new_v, old_v)
        print(
            f"  {name:<22} {_fmt(old_v, is_pct):>10} -> {_fmt(new_v, is_pct):>10}"
            f"   delta: {_fmt(d, is_pct)}"
        )
        out[name] = {"baseline": old_v, "latest": new_v, "delta": d}

    old_et = b.get("error_type_counts") or {}
    new_et = new.get("error_type_counts") or {}
    if old_et or new_et:
        print("  error_type_counts:")
        keys = sorted(set(old_et) | set(new_et))
        for k in keys:
            print(f"    {k:<22} {old_et.get(k, 0)} -> {new_et.get(k, 0)}")
        out["error_type_counts"] = {"baseline": old_et, "latest": new_et}
    return out


def compare_iterative(baseline: dict, iter_dir: str | None) -> dict | None:
    e = baseline.get("existing_iterative_15")
    if not e:
        print("⚠️ baseline 缺少 existing_iterative_15")
        return None
    if iter_dir is None:
        iter_dir = _latest_dir(DEFAULT_ITER_ROOT)
    if not iter_dir:
        print("⚠️ 未找到 iter_* 目录")
        return None

    summary_path = os.path.join(iter_dir, "summary.json")
    if not os.path.isfile(summary_path):
        print(f"⚠️ 缺少 {summary_path}")
        return None
    new = _load_json(summary_path).get("totals", {}) or {}

    print(f"\n=== 存量多轮 Benchmark 对比 (latest: {os.path.basename(iter_dir)}) ===")
    rows = [
        ("round_success_rate", e.get("round_success_rate"), new.get("round_success_rate"), True),
        ("round_pytest_pass_rate", e.get("round_pytest_pass_rate"), new.get("round_pytest_pass_rate"), True),
        ("regressions_introduced", e.get("regressions_introduced"), new.get("regressions_introduced"), False),
        ("avg_attempts", e.get("avg_attempts"), new.get("avg_attempts"), False),
        ("tokens_in", e.get("tokens_in"), new.get("total_tokens_in"), False),
        ("tokens_out", e.get("tokens_out"), new.get("total_tokens_out"), False),
        ("avg_ms", e.get("avg_ms"), new.get("avg_ms"), False),
    ]
    out = {"iter_dir": iter_dir}
    for name, old_v, new_v, is_pct in rows:
        d = _delta(new_v, old_v)
        print(
            f"  {name:<24} {_fmt(old_v, is_pct):>10} -> {_fmt(new_v, is_pct):>10}"
            f"   delta: {_fmt(d, is_pct)}"
        )
        out[name] = {"baseline": old_v, "latest": new_v, "delta": d}
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="Compare latest benchmark runs with baseline_v0")
    p.add_argument("--baseline", default=DEFAULT_BASELINE)
    p.add_argument("--bench-dir", default=None, help="指定 bench_* 目录（默认取最新）")
    p.add_argument("--iter-dir", default=None, help="指定 iter_* 目录（默认取最新）")
    p.add_argument("--only", choices=["greenfield", "iterative", "all"], default="all")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = p.parse_args()

    if not os.path.isfile(args.baseline):
        print(f"❌ 找不到 baseline: {args.baseline}")
        return 2
    baseline = _load_json(args.baseline)

    result = {}
    if args.only in ("greenfield", "all"):
        g = compare_greenfield(baseline, args.bench_dir)
        if g is not None:
            result["greenfield"] = g
    if args.only in ("iterative", "all"):
        it = compare_iterative(baseline, args.iter_dir)
        if it is not None:
            result["iterative"] = it

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())