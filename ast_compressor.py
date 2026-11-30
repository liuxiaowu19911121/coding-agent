# ast_compressor.py
import ast
import re

def clean_llm_markdown(code_str: str) -> str:
    """清理大模型可能附带的 Markdown 标记"""
    code_str = code_str.strip()
    code_str = re.sub(r'^```(?:python)?\n', '', code_str)
    code_str = re.sub(r'\n```$', '', code_str)
    return code_str.strip()

def extract_call_chain_lines(error_log: str) -> list[int]:
    """从报错日志中提取完整的调用链行号（去重且保持顺序）"""
    # 匹配 xxx.py:10 或者 xxx.py:10: 或者 xxx.py:10: in xxx
    matches = re.findall(r'\.py:(\d+)', error_log)
    return list(dict.fromkeys([int(m) for m in matches]))

def compress_code_with_ast(code_str: str, error_lines: list[int]) -> str:
    """
    AST 切片：提取报错行号涉及的所有函数/类，同时强制保留所有的 import 和全局变量。
    """
    if not error_lines:
        return code_str

    try:
        tree = ast.parse(code_str)
    except SyntaxError:
        return code_str

    essential_nodes = []
    target_nodes = set()

    # 1. 提取所有的 import 和全局变量 (保证上下文完整)
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
            essential_nodes.append(node)

    # 2. 寻找所有命中报错行号的函数或类
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start_line = node.lineno
            end_line = getattr(node, 'end_lineno', start_line)
            
            for err_line in error_lines:
                if start_line <= err_line <= end_line:
                    target_nodes.add(node)
                    break

    if not target_nodes:
        return code_str # 没找到，降级返回全量

    # 3. 按原顺序组装代码
    for node in tree.body:
        if node in target_nodes:
            essential_nodes.append(node)

    new_module = ast.Module(body=essential_nodes, type_ignores=[])
    try:
        return ast.unparse(new_module)
    except Exception:
        return code_str

def stitch_code_with_ast(original_code: str, fixed_code: str) -> str:
    """
    AST 缝合器：不依赖行号。直接将大模型修复的同名函数/类，精准替换回原完整代码树中。
    """
    fixed_code = clean_llm_markdown(fixed_code)
    
    try:
        original_tree = ast.parse(original_code)
        fixed_tree = ast.parse(fixed_code)
    except SyntaxError as e:
        print(f"⚠️ AST 缝合失败，代码存在语法错误，丢弃大模型返回代码: {e}")
        return original_code # 语法错误，直接放弃覆盖

    # 1. 从大模型返回的代码中提取修复好的 Function / Class
    fixed_nodes = {}
    for node in fixed_tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            fixed_nodes[node.name] = node
            
    if not fixed_nodes:
        print("⚠️ 大模型未返回有效的函数/类，放弃缝合")
        return original_code 

    # 2. 直接执行节点级替换，不再检查 error_lines
    new_body = []
    replaced_count = 0
    for node in original_tree.body:
        if hasattr(node, 'name') and node.name in fixed_nodes:
            # 替换为目标节点
            new_body.append(fixed_nodes[node.name])
            replaced_count += 1
        else:
            # 保持原样
            new_body.append(node)

    if replaced_count == 0:
        print("⚠️ 大模型返回的函数名在原代码中找不到，放弃缝合")
        return original_code

    # 3. 重新生成代码
    new_module = ast.Module(body=new_body, type_ignores=[])
    try:
        return ast.unparse(new_module)
    except Exception:
        return original_code