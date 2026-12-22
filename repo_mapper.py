# repo_mapper.py
import ast

class RepoMapper:
    def __init__(self, files: dict[str, str], repo_index=None):
        self.files = files
        self.repo_index = repo_index
        self.module_symbols = {}
        self.reverse_callers = {}
        if repo_index is not None:
            self._load_from_index(repo_index)
        else:
            self.build_map()

    def _load_from_index(self, idx) -> None:
        self.module_symbols = {
            mod: dict.fromkeys(syms.keys(), None)
            for mod, syms in idx.module_symbols.items()
        }
        self.reverse_callers = {k: set(v) for k, v in idx.reverse_callers.items()}

    def build_map(self):
        """构建基于模块路径的符号表与高精度反向调用图"""
        for filepath, code in self.files.items():
            if not filepath.endswith(".py"):
                continue
            
            module_name = filepath.replace("/", ".").replace(".py", "").lstrip(".")
            self.module_symbols[module_name] = {}
            
            try:
                tree = ast.parse(code)
            except SyntaxError:
                continue

            # 1. 收集当前文件的所有定义
            for node in tree.body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.module_symbols[module_name][node.name] = node
            
            # 2. 提取当前文件的导入别名映射表
            local_imports = {}
            for node in tree.body:
                if isinstance(node, ast.ImportFrom):
                    # from src.utils import process as p
                    for alias in node.names:
                        local_name = alias.asname or alias.name
                        # 记录: p -> src.utils.process
                        local_imports[local_name] = f"{node.module}.{alias.name}"
                elif isinstance(node, ast.Import):
                    # import src.utils_a as ua
                    for alias in node.names:
                        local_name = alias.asname or alias.name
                        # 记录: ua -> src.utils_a
                        local_imports[local_name] = alias.name

            # 3. 提取当前文件的所有 Call 节点，并结合导入表还原全路径
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    called_name = None
                    
                    # 情况 A：直接调用 process()
                    if isinstance(node.func, ast.Name):
                        func_name = node.func.id
                        # 🌟 查导入表还原全路径，查不到就保留原样
                        called_name = local_imports.get(func_name, func_name)
                    
                    # 情况 B：属性调用 utils_a.process() 或 src.utils_a.process()
                    elif isinstance(node.func, ast.Attribute):
                        chain = []
                        curr = node.func
                        while isinstance(curr, ast.Attribute):
                            chain.insert(0, curr.attr)
                            curr = curr.value
                        if isinstance(curr, ast.Name):
                            chain.insert(0, curr.id)
                        
                        # 拼出字面量（如 ua.process）
                        raw_call = ".".join(chain)
                        root_name = chain[0]
                        
                        # 🌟 查导入表还原根节点，比如 ua 换成 src.utils_a
                        if root_name in local_imports:
                            real_root = local_imports[root_name]
                            real_call = real_root + "." + ".".join(chain[1:])
                            called_name = real_call
                        else:
                            called_name = raw_call
                            
                    if called_name:
                        if called_name not in self.reverse_callers:
                            self.reverse_callers[called_name] = set()
                        self.reverse_callers[called_name].add(filepath)
                        
                        # 🌟 兜底：保留短名映射，防止因为写错路径导致查不到
                        short_name = called_name.split('.')[-1]
                        if short_name not in self.reverse_callers:
                            self.reverse_callers[short_name] = set()
                        self.reverse_callers[short_name].add(filepath)

    def get_impact_files(self, symbol_name: str) -> list[str]:
        """获取所有调用了该符号的文件路径（支持全路径精确匹配）"""
        # 优先尝试全路径精确匹配
        if symbol_name in self.reverse_callers:
            return list(self.reverse_callers[symbol_name])
        
        # 退化到短名称匹配
        short_name = symbol_name.split('.')[-1]
        return list(self.reverse_callers.get(short_name, set()))

    def resolve_symbol(self, current_filepath: str, symbol_name: str):
        """
        基于当前文件路径，精准解析字面量符号（如 utils_a.process）到底属于哪个文件。
        """
        if self.repo_index is not None:
            idx = self.repo_index
            current_module = idx.file_to_module.get(current_filepath, "")
            if current_module and symbol_name in idx.module_symbols.get(current_module, {}):
                return current_filepath, None

            li = idx.local_imports.get(current_filepath, {})
            # 精确别名：from src.x import y as alias
            if symbol_name in li:
                full = li[symbol_name]
                if "." in full:
                    mod_part, sym_part = full.rsplit(".", 1)
                    tf = idx.module_to_file.get(mod_part)
                    if tf and sym_part in idx.module_symbols.get(mod_part, {}):
                        return tf, None
                tf = idx.module_to_file.get(full)
                if tf:
                    return tf, None

            # 前缀别名：utils_a.process
            for alias, full in li.items():
                if symbol_name.startswith(alias + "."):
                    real_sym = symbol_name[len(alias) + 1:]
                    tf = idx.module_to_file.get(full)
                    if tf and real_sym in idx.module_symbols.get(full, {}):
                        return tf, None

            # 全局唯一兜底（与旧逻辑一致，用完整 symbol_name）
            matches = []
            for mod, syms in idx.module_symbols.items():
                if symbol_name in syms:
                    tf = idx.module_to_file.get(mod)
                    if tf:
                        matches.append(tf)
            if len(matches) == 1:
                return matches[0], None
            return None
        current_module = current_filepath.replace("/", ".").replace(".py", "").lstrip(".")
        
        # 1. 优先查当前文件自己有没有定义该名字
        if current_module in self.module_symbols and symbol_name in self.module_symbols[current_module]:
            return current_filepath, self.module_symbols[current_module][symbol_name]

        # 2. 解析当前文件的 import 别名
        current_code = self.files.get(current_filepath, "")
        try:
            tree = ast.parse(current_code)
        except SyntaxError:
            return None

        for node in tree.body:
            # ================= 处理 from ... import ... =================
            if isinstance(node, ast.ImportFrom):
                target_module = node.module  # 例如 "src"
                for alias in node.names:
                    local_name = alias.asname or alias.name # 例如 "utils_a"
                    
                    # 🌟 修复点 1：如果是 from src import utils_a 这种导入模块的
                    if symbol_name.startswith(local_name + "."):
                        real_sym = symbol_name[len(local_name)+1:] # 剥离出 "process"
                        full_module = f"{target_module}.{alias.name}" # "src.utils_a"
                        
                        if full_module in self.module_symbols and real_sym in self.module_symbols[full_module]:
                            target_file = full_module.replace(".", "/") + ".py"
                            if target_file not in self.files:
                                target_file = next((f for f in self.files if f.endswith(full_module.replace(".", "/") + ".py")), None)
                            if target_file:
                                return target_file, self.module_symbols[full_module][real_sym]

                    # 处理 from src.utils_a import process 这种导入函数的
                    elif local_name == symbol_name:
                        if target_module in self.module_symbols and alias.name in self.module_symbols[target_module]:
                            target_file = target_module.replace(".", "/") + ".py"
                            if target_file not in self.files:
                                target_file = next((f for f in self.files if f.endswith(target_module.replace(".", "/") + ".py")), None)
                            if target_file:
                                return target_file, self.module_symbols[target_module][alias.name]
                                
            # ================= 处理 import ... =================
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    real_module = alias.name # 例如 "src.utils_a"
                    local_prefix = alias.asname or alias.name # 例如 "ua" 或 "src.utils_a"
                    
                    # 🌟 修复点 2：剥离最长前缀，处理 import src.utils_a 及别名
                    if symbol_name.startswith(local_prefix + "."):
                        real_sym = symbol_name[len(local_prefix)+1:] # 剥离出 "process"
                        if real_module in self.module_symbols and real_sym in self.module_symbols[real_module]:
                            target_file = real_module.replace(".", "/") + ".py"
                            if target_file not in self.files:
                                target_file = next((f for f in self.files if f.endswith(real_module.replace(".", "/") + ".py")), None)
                            if target_file:
                                return target_file, self.module_symbols[real_module][real_sym]

        # 3. 全局兜底：如果全仓库只有一个同名函数，就是它了
        found = []
        for mod, syms in self.module_symbols.items():
            if symbol_name in syms:
                target_file = mod.replace(".", "/") + ".py"
                if target_file not in self.files:
                    target_file = next((f for f in self.files if f.endswith(mod.replace(".", "/") + ".py")), None)
                if target_file:
                    found.append((target_file, syms[symbol_name]))
                    
        if len(found) == 1:
            return found[0]
            
        return None