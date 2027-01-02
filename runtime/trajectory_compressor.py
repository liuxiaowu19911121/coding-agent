# runtime/trajectory_compressor.py
from __future__ import annotations

import hashlib
import os


def is_trajectory_compression_enabled() -> bool:
    return os.getenv("ENABLE_TRAJECTORY_COMPRESSION", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _extract_sig_strings(error_log: str) -> list[str]:
    try:
        from tools.error_signature import _extract_error_signatures, _sig_to_str
        sigs = _extract_error_signatures(error_log or "")
        return sorted(_sig_to_str(s) for s in sigs)
    except Exception:
        return []


def summarize_attempt(
    attempt: int,
    error_log: str,
    changed_files: list[str] | None = None,
    result: str = "UNKNOWN",
    same_error: bool = False,
    tokens_in: int = 0,
    tokens_out: int = 0,
    fixer_files: list[str] | None = None,
) -> dict:
    """构造单轮 attempt 结构化摘要（确定性，不调用 LLM）。"""
    sigs = _extract_sig_strings(error_log)
    return {
        "attempt": int(attempt),
        "error_signatures": sigs,
        "error_hash": hashlib.md5((error_log or "").encode("utf-8")).hexdigest()[:16],
        "changed_files": sorted(set(changed_files or [])),
        "fixer_files": sorted(set(fixer_files or [])),
        "result": str(result),
        "same_error": bool(same_error),
        "tokens_in": int(tokens_in or 0),
        "tokens_out": int(tokens_out or 0),
    }


def _fmt_attempt_line(s: dict) -> str:
    sigs = s.get("error_signatures") or []
    sig_text = "; ".join(sigs[:3]) if sigs else (s.get("error_hash") or "")
    files = ",".join((s.get("fixer_files") or s.get("changed_files") or [])[:5])
    return (
        f"#{s.get('attempt')} result={s.get('result')} "
        f"same_error={s.get('same_error')} "
        f"sig=[{sig_text}] files=[{files}] "
        f"tokens={s.get('tokens_in', 0)}/{s.get('tokens_out', 0)}"
    )


def compress_trajectory(
    requirement: str,
    attempt_summaries: list[dict] | None,
    recent_error_logs: list[str] | None = None,
    recent_n: int = 2,
    max_chars: int = 3000,
) -> str:
    """三层记忆压缩的「轨迹层」：
    - 保留系统目标（需求截断）
    - 历史 attempt 折叠为结构化摘要
    - 最近 N 轮原始错误保留
    - 输出未决关键错误签名
    """
    summaries = list(attempt_summaries or [])
    recent_logs = list(recent_error_logs or [])

    lines: list[str] = []

    goal = (requirement or "").strip().replace("\n", " ")
    if goal:
        lines.append(f"【任务目标】{goal[:300]}")

    if summaries:
        lines.append("【历史尝试摘要（折叠）】")
        for s in summaries:
            lines.append("- " + _fmt_attempt_line(s))

    if recent_logs:
        lines.append("【最近原始错误（保留）】")
        for i, log in enumerate(recent_logs[-recent_n:], 1):
            lines.append(f"--- recent_error_{i} ---")
            lines.append((log or "")[:1200])

    if summaries:
        last = summaries[-1]
        sigs = last.get("error_signatures") or []
        if sigs:
            lines.append(f"【未决关键签名】{'; '.join(sigs[:5])}")

    text = "\n".join(lines).strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n... [trajectory truncated]"
    return text