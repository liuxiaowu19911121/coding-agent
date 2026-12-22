# otel_exporter.py
"""把内部 Trace JSON 转成 OTLP JSON 风格结构（零依赖）。

- 每个任务生成一个 traceId（sha256(task_id)[:32]）
- 每个 span 生成 spanId（sha256(task_id:idx:name)[:16]）
- 按 OTLP resourceSpans / scopeSpans 结构输出
- 可落盘 .otel.jsonl 供后续 collector / 离线分析消费
"""
import hashlib
import json
import os

from metrics_aggregator import DEFAULT_TRACES_DIR


def _hex(s: str, n: int) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:n]


def _attr_value(v):
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)}


def _to_otel_attributes(d: dict) -> list[dict]:
    out = []
    for k, v in (d or {}).items():
        if v is None:
            continue
        out.append({"key": str(k), "value": _attr_value(v)})
    return out


def trace_json_to_otel(
    payload: dict,
    service_name: str = "coding-agent-runtime",
) -> dict:
    """单个任务 trace JSON -> OTLP JSON resourceSpans 结构。"""
    task_id = str(payload.get("task_id") or "unknown")
    trace_id = _hex(task_id, 32)

    spans_out = []
    # 没有每个 span 的绝对时间戳时，按 duration_ms 累加一个虚拟时间轴
    cursor_ns = 0
    for idx, sp in enumerate(payload.get("spans") or []):
        name = str(sp.get("name") or "unknown")
        dur_ms = int(sp.get("duration_ms") or 0)
        start_ns = cursor_ns
        end_ns = start_ns + dur_ms * 1_000_000
        cursor_ns = end_ns

        attrs = dict(sp.get("attributes") or {})
        attrs.setdefault("agent.role", sp.get("role") or "Unknown")
        attrs.setdefault("task.id", task_id)
        if payload.get("mode"):
            attrs.setdefault("task.mode", payload["mode"])
        if payload.get("project_id"):
            attrs.setdefault("project.id", payload["project_id"])
        extra = payload.get("extra") or {}
        if extra.get("error_type"):
            attrs.setdefault("error.type", extra["error_type"])

        span_error = bool(attrs.get("error"))
        spans_out.append({
            "traceId": trace_id,
            "spanId": _hex(f"{task_id}:{idx}:{name}", 16),
            "parentSpanId": "",
            "name": name,
            "kind": 1,  # INTERNAL
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(end_ns),
            "attributes": _to_otel_attributes(attrs),
            "status": {"code": 2 if span_error else 1},
        })

    resource_attrs = [{
        "key": "service.name",
        "value": {"stringValue": service_name},
    }]
    if payload.get("status"):
        resource_attrs.append({
            "key": "task.status",
            "value": {"stringValue": str(payload["status"])},
        })
    if (payload.get("extra") or {}).get("error_type"):
        resource_attrs.append({
            "key": "error.type",
            "value": {"stringValue": str(payload["extra"]["error_type"])},
        })

    return {
        "resourceSpans": [{
            "resource": {"attributes": resource_attrs},
            "scopeSpans": [{
                "scope": {"name": "coding-agent-runtime.tracer"},
                "spans": spans_out,
            }],
        }]
    }


def export_otel_jsonl(
    traces_dir: str | None = None,
    out_path: str | None = None,
) -> int:
    """把 traces_dir 下所有任务 trace JSON 转成 OTel JSONL。返回导出的任务数。"""
    traces_dir = traces_dir or DEFAULT_TRACES_DIR
    if out_path is None:
        out_path = os.path.join(traces_dir, "_otel.jsonl")

    count = 0
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as out:
        try:
            filenames = sorted(os.listdir(traces_dir))
        except OSError:
            return 0
        for fname in filenames:
            if not fname.endswith(".json") or fname.startswith("_"):
                continue
            fpath = os.path.join(traces_dir, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            otel = trace_json_to_otel(payload)
            out.write(json.dumps(otel, ensure_ascii=False) + "\n")
            count += 1
    return count