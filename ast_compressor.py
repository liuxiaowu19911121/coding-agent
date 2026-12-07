# ast_compressor.py
import ast
import re
import builtins
from repo_mapper import RepoMapper

def clean_llm_markdown(code_str: str) -> str:
    """清理大模型可能附带的 Markdown 标记"""
    code_str = code_str.strip()
    code_str = re.sub(r'^```(?:python)?\n', '', code_str)
    code_str = re.sub(r'\n```$', '', code_str)
    return code_str.strip()

def extract_multi_file_call_chains(error_log: str) -> dict[str, list[int]]:
    """从报错日志中提取多文件调用链，自动过滤系统库和第三方库"""
    lines = error_log.split('\n')
    file_lines = {}
    # 匹配 file.py:行号
    pattern = re.compile(r'([a-zA-Z0-9_\-\./]+\.py):(\d+)')
    
    for line in lines:
        matches = pattern.findall(line)
        for filepath, lineno in matches:
            if filepath.startswith("workspace/"):
                filepath = filepath[len("workspace/"):]
                
            # 强力黑名单：过滤系统库和包管理器缓存
            if any(x in filepath for x in ["lib/python", "site-packages", "dist-packages", "importlib"]):
                continue
                
            if filepath not in file_lines:
                file_lines[filepath] = []
            line_num = int(lineno)
            if line_num not in file_lines[filepath]:
                file_lines[filepath].append(line_num)
                
    return file_lines

def compress_multi_files(files: dict[str, str], call_chains: dict[str, list[int]], error_log: str) -> dict[str, str]:
    """
    多文件 AST 切片：保留报错涉及的文件，并自动追溯其依赖的上游文件。
    """
    # 如果是导入错误，AST 找不到行号，直接给全量，让大模型自己找路径
    if "ImportError" in error_log or "ModuleNotFoundError" in error_log:
        return files
        
    repo_map = RepoMapper(files)
    compressed_files = {}
    
    # 记录需要溯源的符号（全路径，如 src.utils_a.processor）
    required_symbols = set()

    # 1. 基础切片：根据行号切出报错函数
    for filepath, error_lines in call_chains.items():
        if filepath not in files:
            print(f"⚠️ 警告：报错文件 {filepath} 不在本次生成的文件树中（可能是环境残留），跳过切片。")
            continue
            
        code_str = files[filepath]
        try:
            tree = ast.parse(code_str)
        except SyntaxError:
            compressed_files[filepath] = code_str
            continue

        essential_nodes = []
        target_nodes = set()

        # 保留所有 import 和全局变量
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
                essential_nodes.append(node)

        # 寻找命中行号的函数/类
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start_line = node.lineno
                end_line = getattr(node, 'end_lineno', start_line)
                for err_line in error_lines:
                    if start_line <= err_line <= end_line:
                        target_nodes.add(node)
                        # 🌟 提取完整调用链（处理直接调用和属性调用）
                        for child in ast.walk(node):
                            if isinstance(child, ast.Call):
                                if isinstance(child.func, ast.Name):
                                    required_symbols.add(child.func.id)
                                elif isinstance(child.func, ast.Attribute):
                                    # 顺着属性链向上爬，拼接完整路径
                                    chain = []
                                    curr = child.func
                                    while isinstance(curr, ast.Attribute):
                                        chain.insert(0, curr.attr)
                                        curr = curr.value
                                    if isinstance(curr, ast.Name):
                                        chain.insert(0, curr.id)
                                    
                                    full_path = ".".join(chain)
                                    required_symbols.add(full_path)
                                    # 同时也把最后的函数名加进去（提高兜底命中率）
                                    if len(chain) > 1:
                                        required_symbols.add(chain[-1])
                            elif isinstance(child, ast.Name):
                                required_symbols.add(child.id)
                        break

        if not target_nodes:
            compressed_files[filepath] = code_str
            continue

        for node in tree.body:
            if node in target_nodes:
                essential_nodes.append(node)

        new_module = ast.Module(body=essential_nodes, type_ignores=[])
        try:
            compressed_files[filepath] = ast.unparse(new_module)
        except Exception:
            compressed_files[filepath] = code_str

    if not compressed_files:
        print("⚠️ AST 切片未命中任何代码，降级为全量下发。")
        return files

    # 2. 🌟 跨文件精准溯源
    additional_files_to_add = set()
    for filepath in list(compressed_files.keys()):
        for sym_name in required_symbols:
            # 调用最新的最长前缀匹配方法
            resolved = repo_map.resolve_symbol(filepath, sym_name)
            if resolved:
                sym_file, _ = resolved
                if sym_file not in compressed_files:
                    additional_files_to_add.add(sym_file)

    # 3. 对溯源到的依赖文件进行二次精准切片
    for add_file in additional_files_to_add:
        if add_file in files:
            raw_dep_code = files[add_file]
            try:
                dep_tree = ast.parse(raw_dep_code)
                essential_dep_nodes = []
                
                # 保留 import 和全局变量
                for node in dep_tree.body:
                    if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
                        essential_dep_nodes.append(node)
                
                # 只保留被调用的真实函数/类
                for node in dep_tree.body:
                    if hasattr(node, 'name') and node.name in required_symbols:
                        essential_dep_nodes.append(node)
                
                dep_module = ast.Module(body=essential_dep_nodes, type_ignores=[])
                compressed_files[add_file] = ast.unparse(dep_module)
                print(f"🔗 符号溯源(作用域感知)生效，自动补充并精准切片依赖: {add_file}")
                
            except SyntaxError:
                compressed_files[add_file] = raw_dep_code
                print(f"🔗 符号溯源(降级全量)生效，自动补充依赖: {add_file}")

    return compressed_files

def stitch_multi_files(original_files: dict[str, str], fixed_files: dict[str, str]) -> dict[str, str]:
    """多文件 AST 缝合器，支持自动导包、深层模块前缀匹配、typing 兜底"""
    stitched_files = original_files.copy()
    repo_map = RepoMapper(original_files)
    builtin_names = set(dir(builtins))
    
    # typing 标准库兜底映射表
    TYPING_MAP = {
        "Optional": "from typing import Optional",
        "List": "from typing import List",
        "Dict": "from typing import Dict",
        "Any": "from typing import Any",
        "Union": "from typing import Union",
        "Callable": "from typing import Callable",
    }
    
    for filepath, fixed_code in fixed_files.items():
        if filepath not in stitched_files:
            stitched_files[filepath] = fixed_code
            continue
            
        original_code = stitched_files[filepath]
        fixed_code = clean_llm_markdown(fixed_code)
        
        try:
            original_tree = ast.parse(original_code)
            fixed_tree = ast.parse(fixed_code)
        except SyntaxError:
            stitched_files[filepath] = fixed_code
            continue

        fixed_nodes = {}
        new_imports = []
        
        # 收集大模型返回的节点
        for node in fixed_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                fixed_nodes[node.name] = node
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                new_imports.append(node)

        existing_imports = set()
        imported_symbols = set()
        
        # 🌟 构建已有导入符号表（同时记录根节点和全路径）
        for node in original_tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                existing_imports.add(ast.unparse(node).strip())
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        imported_symbols.add(alias.asname or alias.name)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        # 如果写了 as，存别名；如果没有，存完整路径（如 src.utils_a）
                        imported_symbols.add(alias.asname or alias.name)

        undefined_symbols = set()
        
        # 🌟 扫描未定义符号（包含直接变量调用和复杂的属性链调用）
        for child in ast.walk(fixed_tree):
            # 检查直接使用变量，如 process()
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                sym_name = child.id
                if (sym_name not in builtin_names and 
                    sym_name not in imported_symbols and
                    sym_name not in [getattr(n, 'name', '') for n in original_tree.body]):
                    
                    resolved = repo_map.resolve_symbol(filepath, sym_name)
                    if resolved and resolved[0] != filepath:
                        undefined_symbols.add((sym_name, resolved[0]))
            
            # 检查属性调用，如 ua.process() 或 src.utils_b.processor()
            elif isinstance(child, ast.Attribute) and isinstance(child.ctx, ast.Load):
                # 提取完整的属性链
                attr_chain = []
                current = child
                while isinstance(current, ast.Attribute):
                    attr_chain.insert(0, current.attr)
                    current = current.value
                
                if isinstance(current, ast.Name):
                    attr_chain.insert(0, current.id)
                    
                    # 从最长前缀开始往下找，看是否已经有导入
                    module_found = False
                    for i in range(len(attr_chain) - 1, 0, -1):
                        prefix = ".".join(attr_chain[:i])
                        if prefix in imported_symbols:
                            module_found = True
                            break
                        
                    if not module_found:
                        # 如果没找到，去文件树里找缺失的最长前缀模块
                        for i in range(len(attr_chain) - 1, 0, -1):
                            prefix = ".".join(attr_chain[:i])
                            potential_file = prefix.replace(".", "/") + ".py"
                            
                            if potential_file in repo_map.files:
                                undefined_symbols.add((prefix, potential_file))
                                break
                            short_file = next((f for f in repo_map.files if f.endswith(potential_file)), None)
                            if short_file:
                                undefined_symbols.add((prefix, short_file))
                                break

        # 🌟 生成并注入缺失的 import
        for sym_name, sym_file in undefined_symbols:
            module_path = sym_file.replace("/", ".").replace(".py", "")
            
            # 如果是完整的模块路径缺失，用 import xxx；如果是具体的函数名，用 from xxx import yyy
            if sym_name == module_path or sym_name == module_path.split('.')[-1]:
                import_stmt = f"import {module_path}"
            else:
                import_stmt = f"from {module_path} import {sym_name}"
                
            if import_stmt not in existing_imports:
                print(f"🪄 智能导包生效：自动为 {filepath} 补全 {import_stmt}")
                new_imports.append(ast.parse(import_stmt).body[0])
                existing_imports.add(import_stmt)

        # typing 兜底
        for typing_name, import_str in TYPING_MAP.items():
            if re.search(rf'\b{typing_name}\b', fixed_code) and import_str not in existing_imports:
                print(f"🪄 标准库兜底：自动为 {filepath} 补全 {import_str}")
                new_imports.append(ast.parse(import_str).body[0])
                existing_imports.add(import_str)

        # ================= 重新组装 AST 树 =================
        final_body = []
        
        # 1. 优先保留 __future__
        for node in original_tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                final_body.append(node)
                
        # 2. 插入新导入的节点
        for imp in new_imports:
            if ast.unparse(imp).strip() not in [ast.unparse(n).strip() for n in final_body]:
                final_body.append(imp)
                
        # 3. 遍历原树替换节点
        replaced_count = 0
        for node in original_tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            if hasattr(node, 'name') and node.name in fixed_nodes:
                final_body.append(fixed_nodes[node.name])
                replaced_count += 1
            else:
                final_body.append(node)

        # 如果发生了替换，或者有新导入的包，则更新原文件
        if replaced_count > 0 or new_imports:
            new_module = ast.Module(body=final_body, type_ignores=[])
            try:
                stitched_files[filepath] = ast.unparse(new_module)
            except Exception:
                stitched_files[filepath] = fixed_code
        else:
            stitched_files[filepath] = fixed_code
            
    return stitched_files