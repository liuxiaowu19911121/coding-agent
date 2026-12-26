# tools/error_signature.py
import re


def extract_error_trace(error_log: str, max_chars: int = 3000) -> str:
    if not error_log:
        return "未知错误"
    lines = error_log.split('\n')
    critical_lines = []
    last_extracted_idx = -1
    for i, line in enumerate(lines):
        if (
            line.strip().startswith("E ")
            or "Traceback (most recent call last)" in line
            or re.search(r'(Error|Exception|Failed):', line)
            or re.search(r'\.py:\d+', line)
            or re.search(r'^[a-zA-Z]\d{3}', line.strip())
            or re.search(r'error:', line, re.IGNORECASE)
        ):
            start_idx = max(0, i - 2)
            end_idx = min(len(lines), i + 2)
            actual_start = max(start_idx, last_extracted_idx + 1)
            if actual_start < end_idx:
                critical_lines.extend(lines[actual_start:end_idx])
                last_extracted_idx = end_idx - 1
    if not critical_lines:
        fallback_lines = [
            line for line in lines
            if re.search(r'(error|failed|exception|fatal)', line, re.IGNORECASE)
        ]
        if fallback_lines:
            critical_lines = fallback_lines[-10:]
        else:
            critical_lines = ["[未找到明确异常关键字，展示日志尾部]"] + error_log[-1000:].split('\n')
    result = '\n'.join(critical_lines)
    return result[:max_chars] if len(result) > max_chars else result


# ================= 🌟 新增：Baseline 错误签名（回归门禁） =================
def _sig_to_str(sig: tuple) -> str:
    """把签名 tuple 转成可序列化的字符串，用于 set 存储和 JSON 持久化。"""
    return "|".join(str(x) for x in sig)


def _extract_error_signatures(error_log: str) -> set[tuple]:
    """
    从 error_log 提取归一化错误签名。**忽略行号**（代码改动会挪行号）。

    支持两类格式：
    - Mypy: "file.py:LINE: error: MESSAGE [code]"  →  ("mypy", file, code, message)
    - Pytest: "FAILED tests/test_x.py::test_y - ..."  →  ("pytest", test_id)

    Ruff 不在处理范围内（baseline 采集时 Ruff 被跳过，永远不会出现在 baseline 中）。
    """
    sigs: set[tuple] = set()
    if not error_log:
        return sigs

    for line in error_log.split('\n'):
        s = line.strip()
        # Mypy
        m = re.match(r'^([^:\s]+\.py):\d+: error: (.+?)\s+\[([\w-]+)\]$', s)
        if m:
            sigs.add(('mypy', m.group(1), m.group(3), m.group(2).strip()))
            continue
        # Pytest FAILED
        m = re.match(r'^FAILED\s+(\S+)\s+-', s)
        if m:
            sigs.add(('pytest', m.group(1)))
            continue

    return sigs


def _filter_error_log(error_log: str, baseline_sig_strs: set[str]) -> str:
    """
    从 error_log 中过滤掉所有 baseline 已有的错误行，只保留新增错误。
    仅处理 Mypy 和 Pytest 的错误摘要行（其余行原样保留）。
    """
    if not error_log or not baseline_sig_strs:
        return error_log

    kept = []
    for line in error_log.split('\n'):
        s = line.strip()
        # Mypy
        m = re.match(r'^([^:\s]+\.py):\d+: error: (.+?)\s+\[([\w-]+)\]$', s)
        if m:
            sig = ('mypy', m.group(1), m.group(3), m.group(2).strip())
            if _sig_to_str(sig) in baseline_sig_strs:
                continue
        # Pytest FAILED
        m = re.match(r'^FAILED\s+(\S+)\s+-', s)
        if m:
            sig = ('pytest', m.group(1))
            if _sig_to_str(sig) in baseline_sig_strs:
                continue
        kept.append(line)

    return '\n'.join(kept)