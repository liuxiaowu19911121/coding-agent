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

def is_import_allowed(from_file: str, to_file: str) -> bool:
    """
    🌟 分层架构合法性校验：
    判断 from_file 是否可以 import to_file。
    """
    # 🌟 0. 自引用豁免（文件 import 自己，通常出现在测试文件或 REPL 场景，不违反分层）
    if from_file == to_file:
        return True
    # 1. 生产代码禁止 import 测试代码
    if from_file.startswith("src/") and to_file.startswith("tests/"):
        return False
    # 2. 测试文件之间禁止互相 import
    if from_file.startswith("tests/") and to_file.startswith("tests/"):
        return False
    # 3. 契约层只能 import 标准库
    if "contracts.py" in from_file and to_file.startswith(("src/", "tests/")):
        return False
    return True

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

def compress_multi_files(
    files: dict[str, str],
    call_chains: dict[str, list[int]],
    error_log: str,
    repo_index=None,
) -> dict[str, str]:
    """
    多文件 AST 切片：保留报错涉及的文件，并自动追溯其依赖的上游/下游文件。
    """
    if "ImportError" in error_log or "ModuleNotFoundError" in error_log:
        # 🌟 修复：从 ImportError 的 Traceback 中提取涉及的文件
        import re as _re
        involved_files = _re.findall(r'(src/[\w/]+\.py|tests/[\w/]+\.py)', error_log)
        involved_files = list(set(involved_files))
        
        # 如果提取到涉及文件，只切片这些文件 + 其直接依赖
        if involved_files:
            compressed = {}
            repo_map = RepoMapper(files, repo_index=repo_index)
            for f in involved_files:
                if f in files:
                    compressed[f] = files[f]
            if compressed:
                print(f"✂️ ImportError 精准切片：{list(compressed.keys())}")
                return compressed
        
        # 如果提取不到，才降级全量
        print(f"⚠️ ImportError 无法定位文件，降级全量下发")
        return files
        
    repo_map = RepoMapper(files, repo_index=repo_index)
    compressed_files = {}
    
    # 记录需要溯源的符号（既包含全路径，也包含短名称）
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

        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
                essential_nodes.append(node)

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start_line = node.lineno
                end_line = getattr(node, 'end_lineno', start_line)
                for err_line in error_lines:
                    if start_line <= err_line <= end_line:
                        target_nodes.add(node)
                        
                        # 提取完整调用链
                        for child in ast.walk(node):
                            if isinstance(child, ast.Call):
                                if isinstance(child.func, ast.Name):
                                    required_symbols.add(child.func.id)
                                elif isinstance(child.func, ast.Attribute):
                                    chain = []
                                    curr = child.func
                                    while isinstance(curr, ast.Attribute):
                                        chain.insert(0, curr.attr)
                                        curr = curr.value
                                    if isinstance(curr, ast.Name):
                                        chain.insert(0, curr.id)
                                    
                                    full_path = ".".join(chain)
                                    required_symbols.add(full_path)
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
        # 🌟 核心修复：过滤掉 __init__.py，防止污染上下文和拓扑排序
        filtered_files = {k: v for k, v in files.items() if not k.endswith("__init__.py")}
        return filtered_files
    
    # ================= 🌟 新增：属性缺失溯源（精准提取 + 骨架降级） =================
    if "has no attribute" in error_log:
        import re
        # 升级正则：同时提取模块名和缺失的属性名
        # 例如匹配：Module "src.validators" has no attribute "PositiveIntValidator"
        missing_info = re.findall(r'Module "([^"]+)" has no attribute "([^"]+)"', error_log)
        
        for mod, missing_attr in missing_info:
            target_file = mod.replace(".", "/") + ".py"
            if target_file in files and target_file not in compressed_files:
                raw_code = files[target_file]
                
                # 🌟 进阶策略：如果文件不大（<3000字符），直接全量；如果太大，提取骨架
                if len(raw_code) < 3000:
                    compressed_files[target_file] = raw_code
                    print(f"🔗 属性缺失溯源生效，全量拉入小文件模块: {target_file} (缺失: {missing_attr})")
                else:
                    try:
                        tree = ast.parse(raw_code)
                        skeleton_nodes = []
                        
                        # 提取 import
                        for node in tree.body:
                            if isinstance(node, (ast.Import, ast.ImportFrom)):
                                skeleton_nodes.append(node)
                        
                        # 提取类/函数骨架
                        for node in tree.body:
                            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                                # 对于类，我们保留类定义，但把里面的函数体替换为 pass (剥离实现)
                                # 为了简单，这里可以直接用 ast.unparse 原样输出类/函数，或者做一个简单的清空
                                # 真实工业场景会用 LibCST 来保留签名剔除方法体
                                skeleton_nodes.append(node)
                                
                        skeleton_module = ast.Module(body=skeleton_nodes, type_ignores=[])
                        skeleton_code = ast.unparse(skeleton_module)
                        
                        # 添加占位注释提示大模型
                        skeleton_code = f"# [Infra Note] 此处缺失了类/函数: {missing_attr}，请参照现有结构在此文件中补齐。\n" + skeleton_code
                        compressed_files[target_file] = skeleton_code
                        print(f"✂️ 属性缺失溯源生效，骨架化拉入大文件模块: {target_file} (缺失: {missing_attr})")
                    except SyntaxError:
                        compressed_files[target_file] = raw_code

    # ================= 2. 🌟 核心：双向溯源（正向找定义 + 反向找调用方） =================
    additional_files_to_add = set()
    
    for filepath in list(compressed_files.keys()):
        for sym_name in required_symbols:
            # A. 正向溯源：找定义的源文件
            resolved = repo_map.resolve_symbol(filepath, sym_name)
            if resolved:
                sym_file, _ = resolved
                if sym_file not in compressed_files:
                    additional_files_to_add.add(sym_file)
                    
            # B. 反向溯源（阶段四）：找受影响的调用方
            if "incompatible type" in error_log or "has no attribute" in error_log or "argument" in error_log:
                # 这里的 sym_name 可能是全路径（如 src.utils_a.process），也可能是短名
                # 传入 get_impact_files 后，它会优先做全路径精确匹配，查不到再降级查短名
                impact_files = repo_map.get_impact_files(sym_name)
                for imp_file in impact_files:
                    if imp_file not in compressed_files:
                        additional_files_to_add.add(imp_file)
                        print(f"🔗 影响面分析生效，锁定上游调用文件: {imp_file}")

    # 3. 对溯源到的依赖文件进行二次精准切片
    for add_file in additional_files_to_add:
        if add_file in files:
            raw_dep_code = files[add_file]
            try:
                dep_tree = ast.parse(raw_dep_code)
                essential_dep_nodes = []
                
                for node in dep_tree.body:
                    if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
                        essential_dep_nodes.append(node)
                
                for node in dep_tree.body:
                    if hasattr(node, 'name') and node.name in required_symbols:
                        essential_dep_nodes.append(node)
                
                dep_module = ast.Module(body=essential_dep_nodes, type_ignores=[])
                compressed_files[add_file] = ast.unparse(dep_module)
                print(f"🔗 符号溯源生效，自动补充并精准切片依赖: {add_file}")
                
            except SyntaxError:
                compressed_files[add_file] = raw_dep_code
                print(f"🔗 符号溯源(降级全量)生效，自动补充依赖: {add_file}")

    # 在 compress_multi_files 最后返回前，统一过滤 __init__.py
    compressed_files = {k: v for k, v in compressed_files.items() if not k.endswith("__init__.py")}
    return compressed_files


def stitch_multi_files(
    original_files: dict[str, str],
    fixed_files: dict[str, str],
    repo_index=None,
) -> dict[str, str]:
    """多文件 AST 缝合器，支持自动导包、深层模块前缀匹配、typing 兜底、### DELETE 显式删除"""

    import re

    # 🌟 支持 ### DELETE: <symbol> —— 按文件抽取要删除的顶层符号名
    # 语法：在 fixed_code 内任意行写 `### DELETE: func_or_class_name`
    # （Python 语法上 `#` 后全是注释，不会污染 ast.parse）
    _delete_names_by_file: dict[str, set[str]] = {}
    for filepath, fixed_code in fixed_files.items():
        dels = set(
            re.findall(
                r'^\s*###\s*DELETE:\s*([A-Za-z_][A-Za-z0-9_]*)',
                fixed_code,
                re.MULTILINE,
            )
        )
        if dels:
            _delete_names_by_file[filepath] = dels

    # 🌟 9c-2a: LazyFileStore 只 copy 需要 stitch 的文件（避免全量读盘）
    from file_store import LazyFileStore

    if isinstance(original_files, LazyFileStore):
        stitched_files: dict[str, str] = {}
        for k in fixed_files.keys():
            if k in original_files:
                stitched_files[k] = original_files[k]
    else:
        stitched_files = original_files.copy()

    repo_map = RepoMapper(original_files, repo_index=repo_index)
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

        # 🌟 取出本文件的删除标记集合
        delete_names = _delete_names_by_file.get(filepath, set())

        try:
            original_tree = ast.parse(original_code)
            fixed_tree = ast.parse(fixed_code)
        except SyntaxError:
            stitched_files[filepath] = fixed_code
            continue

        fixed_nodes = {}
        fixed_assigns = {}      # 🌟 新增：顶层变量赋值（Assign / AnnAssign）
        new_imports = []

        def _assign_target_name(n):
            """取简单赋值的目标名（只处理单 Name 目标，忽略元组解包等复杂情况）"""
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                return n.targets[0].id
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                return n.target.id
            return None

        # 收集大模型返回的节点
        for node in fixed_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                fixed_nodes[node.name] = node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                aname = _assign_target_name(node)
                if aname:
                    fixed_assigns[aname] = node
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

        # 🌟 核心修复：contracts.py 严禁智能导包（防止循环依赖）
        is_contracts_file = "contracts.py" in filepath

        # 🌟 扫描未定义符号（包含直接变量调用和复杂的属性链调用）
        for child in ast.walk(fixed_tree):
            if is_contracts_file:
                # 契约文件只允许标准库导入，禁止任何项目内导入
                break
            # 检查直接使用变量，如 process()
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                sym_name = child.id
                if (
                    sym_name not in builtin_names
                    and sym_name not in imported_symbols
                    and sym_name not in [getattr(n, 'name', '') for n in original_tree.body]
                ):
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
                        # 🌟 修复 1: 检查首符号是否是当前文件顶层 def/class/fixture 定义
                        # 如 tests/ 里的 @pytest.fixture def parser()，不应被当缺失模块
                        _top_def_names = {
                            n.name
                            for n in original_tree.body
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                        }
                        if attr_chain and attr_chain[0] in _top_def_names:
                            continue  # 首符号已定义，不是缺失导入

                        # 如果没找到，去文件树里找缺失的最长前缀模块
                        for i in range(len(attr_chain) - 1, 0, -1):
                            prefix = ".".join(attr_chain[:i])
                            potential_file = prefix.replace(".", "/") + ".py"

                            if potential_file in repo_map.files:
                                undefined_symbols.add((prefix, potential_file))
                                break
                            # 🌟 修复 2: 严格 short_file 匹配——前缀必须是路径分隔符 + 文件名
                            # 避免 "parser" 误匹配 "log_parser.py"
                            short_file = next(
                                (
                                    f
                                    for f in repo_map.files
                                    if f == potential_file or f.endswith("/" + potential_file)
                                ),
                                None,
                            )
                            if short_file:
                                undefined_symbols.add((prefix, short_file))
                                break

        # 🌟 生成并注入缺失的 import
        for sym_name, sym_file in undefined_symbols:
            if not is_import_allowed(filepath, sym_file):
                print(f"🚫 拦截违规导入：{filepath} 试图导入 {sym_file}，违反分层架构约束！")
                continue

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

        # 🌟 1. Docstring 必须在最前（否则变成普通字符串表达式，触发 E402）
        original_has_docstring = (
            bool(original_tree.body)
            and isinstance(original_tree.body[0], ast.Expr)
            and isinstance(original_tree.body[0].value, ast.Constant)
            and isinstance(original_tree.body[0].value.value, str)
        )
        docstring_node = original_tree.body[0] if original_has_docstring else None
        if docstring_node is not None:
            final_body.append(docstring_node)

        # 🌟 2. __future__ imports 紧随 docstring
        for node in original_tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                final_body.append(node)

        # 🌟 3. 保留原树所有 import（避免重复）
        existing_import_strs = {
            ast.unparse(n).strip()
            for n in final_body
            if isinstance(n, (ast.Import, ast.ImportFrom))
        }
        for node in original_tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                    continue
                imp_str = ast.unparse(node).strip()
                if imp_str not in existing_import_strs:
                    final_body.append(node)
                    existing_import_strs.add(imp_str)

        # 🌟 4. 追加 new_imports（智能导包 + typing 兜底）—— 仍在 import 区
        for imp in new_imports:
            imp_str = ast.unparse(imp).strip()
            if imp_str not in existing_import_strs:
                final_body.append(imp)
                existing_import_strs.add(imp_str)

        # 5. 遍历原树非 import 节点（替换 / 删除 / 保留）
        replaced_count = 0
        deleted_count = 0
        original_top_names = set()
        for node in original_tree.body:
            if docstring_node is not None and node is docstring_node:
                continue
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue

            node_name = getattr(node, 'name', None)
            assign_name = _assign_target_name(node) if isinstance(node, (ast.Assign, ast.AnnAssign)) else None

            if node_name:
                original_top_names.add(node_name)
            if assign_name:
                original_top_names.add(assign_name)

            if node_name and node_name in fixed_nodes:
                final_body.append(fixed_nodes[node_name])
                replaced_count += 1
            elif assign_name and assign_name in fixed_assigns:
                # 🌟 顶层赋值替换
                final_body.append(fixed_assigns[assign_name])
                replaced_count += 1
            elif (node_name and node_name in delete_names) or (assign_name and assign_name in delete_names):
                print(f"🗑️ 显式删除旧节点：{filepath} -= {node_name or assign_name}")
                deleted_count += 1
            else:
                final_body.append(node)

        # 🌟 6. 追加 fixed_tree 中新增的顶层函数/类/赋值
        added_count = 0
        for node in fixed_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name not in original_top_names:
                    final_body.append(fixed_nodes[node.name])
                    added_count += 1
                    print(f"🪄 新增节点保留：{filepath} += {node.name}")
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                aname = _assign_target_name(node)
                if aname and aname not in original_top_names:
                    final_body.append(fixed_assigns[aname])
                    added_count += 1
                    print(f"🪄 新增顶层赋值保留：{filepath} += {aname}")

        # 7. 如果发生了替换/新增/删除/新导入，则更新原文件
        if replaced_count > 0 or added_count > 0 or deleted_count > 0 or new_imports:
            # 🌟 核心修复：全局 import 去重
            seen_imports = set()
            unique_final_body = []
            for node in final_body:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    import_str = ast.unparse(node).strip()
                    if import_str in seen_imports:
                        continue
                    seen_imports.add(import_str)
                unique_final_body.append(node)
            final_body = unique_final_body

            new_module = ast.Module(body=final_body, type_ignores=[])
            try:
                stitched_files[filepath] = ast.unparse(new_module)
            except Exception:
                stitched_files[filepath] = fixed_code
        else:
            stitched_files[filepath] = fixed_code

    return stitched_files