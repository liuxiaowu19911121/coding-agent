# tools/hallucination.py
import ast
import re


# ================= 🌟 新增：Fixer 幻觉检测（Step 6b） =================
def _detect_fixer_hallucination(
    original_files: dict[str, str],
    fixed_files: dict[str, str],
    error_log: str,
) -> list[str]:
    """
    检测 Fixer 输出中可疑的顶层符号变更，返回可疑项描述列表。
    不物理拦截，只供上层做"警告 + 计数熔断"。

    检测两类幻觉：
    1. 改名：原有顶层 X 消失，出现 _X（前导下划线版本）
    2. 凭空新增：出现 error_log 未提到的顶层符号

    exempt（豁免白名单）：
    - error_log 中明确提到"缺失"的符号（has no attribute / Undefined name / is not defined）
    - error_log 是 REVIEW_FAIL 时，审查意见里提到的所有标识符
    """
    import ast as _ast

    # ===== 白名单：从 error_log 提取"明确需要处理的符号" =====
    exempt: set[str] = set()
    for pattern in (
        r'has no attribute "([^"]+)"',
        r"Undefined name `([^`]+)`",
        r"name '([^']+)' is not defined",
    ):
        for m in re.finditer(pattern, error_log or ""):
            exempt.add(m.group(1))

    # REVIEW_FAIL 场景：审查意见里的标识符（反引号 / 引号包裹的都算）
    if "代码审查未通过" in (error_log or ""):
        for m in re.finditer(r'[`"\']([A-Za-z_][A-Za-z0-9_.]*)[`"\']', error_log):
            exempt.add(m.group(1).split('.')[-1])

    suspicious: list[str] = []

    for filepath, fixed_code in fixed_files.items():
        orig = original_files.get(filepath)
        if orig is None:
            continue  # 新增文件（原本不存在），无基准可对比，跳过

        try:
            orig_tree = _ast.parse(orig)
            fix_tree = _ast.parse(fixed_code)
        except SyntaxError:
            continue

        orig_names = {n.name for n in orig_tree.body if hasattr(n, 'name')}
        fix_names = {n.name for n in fix_tree.body if hasattr(n, 'name')}

        # ===== 检测 1：改名信号（X 消失 + _X 出现） =====
        for orig_name in orig_names:
            if orig_name.startswith("_"):
                continue  # 已是下划线开头，不参与改名检测（避免 _x → __x 误报）
            if orig_name in fix_names:
                continue  # 原符号还在，不算改名
            underscored = f"_{orig_name}"
            if underscored in fix_names:
                suspicious.append(
                    f"@{filepath}: 疑似改名 {orig_name} → {underscored}"
                )

        # ===== 检测 2：凭空新增顶层符号（不在白名单） =====
        added = fix_names - orig_names
        for name in added:
            # 改名信号的另一面，已经在检测 1 报过，跳过
            if name.startswith("_") and name[1:] in orig_names:
                continue
            if name in exempt:
                continue
            suspicious.append(
                f"@{filepath}: 可疑新增顶层符号 {name}（error_log 未提及）"
            )

    return suspicious