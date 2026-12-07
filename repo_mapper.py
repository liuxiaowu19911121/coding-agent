# repo_mapper.py
import ast

class RepoMapper:
    def __init__(self, files: dict[str, str]):
        self.files = files
        self.module_symbols = {}
        self.build_map()

    def build_map(self):
        """构建基于模块路径的符号表（node.name 永远只是纯函数名）"""
        for filepath, code in self.files.items():
            if not filepath.endswith(".py"):
                continue
            
            module_name = filepath.replace("/", ".").replace(".py", "").lstrip(".")
            self.module_symbols[module_name] = {}
            
            try:
                tree = ast.parse(code)
                for node in tree.body:
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.module_symbols[module_name][node.name] = node
            except SyntaxError:
                continue

    def resolve_symbol(self, current_filepath: str, symbol_name: str):
        """
        基于当前文件路径，精准解析字面量符号（如 utils_a.process）到底属于哪个文件。
        """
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