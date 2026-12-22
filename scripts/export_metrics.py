#!/usr/bin/env python3
"""聚合 Trace 指标并导出 Prometheus / JSON / OTel JSONL；可选 HTTP /metrics。"""
import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from metrics_aggregator import (  # noqa: E402
    DEFAULT_TRACES_DIR,
    aggregate_metrics,
    load_task_metrics,
    to_prometheus_text,
)
from otel_exporter import export_otel_jsonl  # noqa: E402


def _serve(port: int, traces_dir: str):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/healthz":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok\n")
                return
            if self.path in ("/metrics", "/"):
                records = load_task_metrics(traces_dir)
                agg = aggregate_metrics(records)
                body = to_prometheus_text(agg).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, fmt, *args):
            pass

    print(f"📡 Prometheus exporter listening on http://0.0.0.0:{port}/metrics")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--traces-dir", default=DEFAULT_TRACES_DIR)
    p.add_argument("--out-prom", default=None)
    p.add_argument("--out-json", default=None)
    p.add_argument("--out-otel", default=None)
    p.add_argument("--serve", type=int, default=0, help="启动 HTTP /metrics 端口")
    args = p.parse_args()

    if args.serve:
        _serve(args.serve, args.traces_dir)
        return 0

    records = load_task_metrics(args.traces_dir)
    agg = aggregate_metrics(records)

    if args.out_prom:
        with open(args.out_prom, "w", encoding="utf-8") as f:
            f.write(to_prometheus_text(agg))
        print(f"✅ Prometheus 文本已写入: {args.out_prom}")

    if args.out_json:
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(agg, f, ensure_ascii=False, indent=2)
        print(f"✅ 聚合 JSON 已写入: {args.out_json}")

    if args.out_otel:
        n = export_otel_jsonl(args.traces_dir, args.out_otel)
        print(f"✅ OTel JSONL 已写入: {args.out_otel} ({n} tasks)")

    print(json.dumps({
        "total_tasks": agg["total_tasks"],
        "success_tasks": agg["success_tasks"],
        "failed_tasks": agg["failed_tasks"],
        "error_type_counts": agg["by_error_type"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())