# ast_compressor.py
import ast
import re

def clean_llm_markdown(code_str: str) -> str:
    code_str = code_str.strip()
    code_str = re.sub(r'^```(?:python)?\n', '', code_str)
    code_str = re.sub(r'\n```$', '', code_str)
    return code_str.strip()

def extract_multi_file_call_chains(error_log: str) -> dict[str, list[int]]:
    lines = error_log.split('\n')
    file_lines = {}
    
    # 🌟 核心修复1：加入 . 和冒号，防止截断 python3.10
    # 匹配绝对路径或相对路径
    pattern = re.compile(r'([a-zA-Z0-9_\-\./]+\.py):(\d+)')
    
    for line in lines:
        matches = pattern.findall(line)
        for filepath, lineno in matches:
            if filepath.startswith("workspace/"):
                filepath = filepath[len("workspace/"):]
            
            # 🌟 核心修复2：强力黑名单过滤
            if any(x in filepath for x in ["lib/python", "site-packages", "dist-packages", "importlib"]):
                continue
                
            if filepath not in file_lines:
                file_lines[filepath] = []
            line_num = int(lineno)
            if line_num not in file_lines[filepath]:
                file_lines[filepath].append(line_num)
                
    return file_lines

# ast_compressor.py

def compress_multi_files(files: dict[str, str], call_chains: dict[str, list[int]], error_log: str) -> dict[str, str]:
    """
    多文件 AST 切片：保留报错涉及的文件，并自动追溯其依赖的上游文件。
    """
    # 如果是导入错误，AST 找不到行号，直接给全量
    if "ImportError" in error_log or "ModuleNotFoundError" in error_log:
        return files
        
    compressed_files = {}
    
    # 1. 先根据行号进行基础切片
    for filepath, error_lines in call_chains.items():
        if filepath not in files:
            # 🌟 增加排障日志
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

        # 提取所有的 import 和全局变量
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
                        break

        if not target_nodes:
            compressed_files[filepath] = code_str # 没命中，返回全量
            continue

        for node in tree.body:
            if node in target_nodes:
                essential_nodes.append(node)

        new_module = ast.Module(body=essential_nodes, type_ignores=[])
        try:
            compressed_files[filepath] = ast.unparse(new_module)
        except Exception:
            compressed_files[filepath] = code_str

    # 🌟 核心修复 1：如果什么都没切出来（0 字符），降级返回全量，绝不能发空代码给大模型！
    if not compressed_files:
        print("⚠️ AST 切片未命中任何代码，降级为全量下发。")
        return files

    # 🌟 核心修复 2：依赖追溯（把报错文件 import 的其他项目文件也带上）
    import_pattern = re.compile(r'from\s+([a-zA-Z0-9_\.]+)\s+import|import\s+([a-zA-Z0-9_\.]+)')
    additional_files = set()

    for filepath, code_str in compressed_files.items():
        matches = import_pattern.findall(code_str)
        for match in matches:
            module_path = match[0] or match[1]
            # 将 src.parser 转换为 src/parser.py
            if module_path and "." in module_path:
                potential_path = module_path.replace(".", "/") + ".py"
                if potential_path in files and potential_path not in compressed_files:
                    additional_files.add(potential_path)

    # 将追溯到的依赖文件全量加入上下文（不切片，保留全貌）
    for dep_path in additional_files:
        compressed_files[dep_path] = files[dep_path]
        print(f"🔗 依赖追溯生效，主动补充关联文件: {dep_path}")

    return compressed_files

def stitch_multi_files(original_files: dict[str, str], fixed_files: dict[str, str]) -> dict[str, str]:
    """
    多文件 AST 缝合器：
    遍历大模型返回的 fixed_files，如果有同名函数，就替换掉原文件中的节点。
    如果大模型新建了文件，直接加入到 original_files 中。
    """
    stitched_files = original_files.copy()
    
    for filepath, fixed_code in fixed_files.items():
        # 如果这是一个新文件，直接新增
        if filepath not in stitched_files:
            stitched_files[filepath] = fixed_code
            continue
            
        original_code = stitched_files[filepath]
        fixed_code = clean_llm_markdown(fixed_code)
        
        try:
            original_tree = ast.parse(original_code)
            fixed_tree = ast.parse(fixed_code)
        except SyntaxError:
            # 如果大模型改出了语法错误，直接覆盖原文件，让接下来的 Linter 去报错
            stitched_files[filepath] = fixed_code
            continue

        # 提取大模型修复的节点
        fixed_nodes = {}
        for node in fixed_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                fixed_nodes[node.name] = node
                
        if not fixed_nodes:
            continue

        # 执行节点级替换
        new_body = []
        replaced_count = 0
        for node in original_tree.body:
            if hasattr(node, 'name') and node.name in fixed_nodes:
                new_body.append(fixed_nodes[node.name])
                replaced_count += 1
            else:
                new_body.append(node)

        if replaced_count > 0:
            new_module = ast.Module(body=new_body, type_ignores=[])
            try:
                stitched_files[filepath] = ast.unparse(new_module)
            except Exception:
                stitched_files[filepath] = fixed_code
        else:
            # 如果大模型返回的代码里没有匹配的函数，可能它全改了，直接覆盖
            stitched_files[filepath] = fixed_code
            
    return stitched_files