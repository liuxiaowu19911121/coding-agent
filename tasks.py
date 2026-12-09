# tasks.py
import os
import re
import hashlib
from celery import Celery
from openai import OpenAI
from dotenv import load_dotenv

import asyncio
import json
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from mcp import Client # v2 的一等公民
import ast
import prompts
from tracer import Trace, Span
from ast_compressor import extract_multi_file_call_chains, compress_multi_files, stitch_multi_files

load_dotenv()
app = Celery('agent_tasks', broker='redis://localhost:6379/0', backend='redis://localhost:6379/0')
app.conf.update(worker_concurrency=2, worker_prefetch_multiplier=1)
client = OpenAI(api_key=os.getenv("DEEPSEEK_API_KEY"), base_url="https://api.deepseek.com/v1")

class AgentState:
    def __init__(self, requirement):
        self.requirement = requirement
        self.plan = ""
        self.files = {}
        self.error_log = ""
        self.requirements = []

def parse_multi_files(text: str) -> dict:
    files = {}
    pattern = r'### FILE:\s*(.+?)\n```(?:python)?\n(.*?)\n```'
    matches = re.findall(pattern, text, re.DOTALL)
    for path, content in matches:
        path = path.strip()
        if path.endswith("__init__.py"):
            continue
        
        # 🌟 核心修复：规范化路径，统一去掉开头的 "./" 或 "/"
        if path.startswith("./"):
            path = path[2:]
        elif path.startswith("/"):
            path = path[1:]
            
        files[path] = content.strip()
    return files

def extract_error_trace(error_log: str, max_chars: int = 3000) -> str:
    # ... (保持你之前的日志提取代码不变) ...
    if not error_log: return "未知错误"
    lines = error_log.split('\n')
    critical_lines = []
    last_extracted_idx = -1 
    for i, line in enumerate(lines):
        if (line.strip().startswith("E ") or "Traceback (most recent call last)" in line or re.search(r'(Error|Exception|Failed):', line) or re.search(r'\.py:\d+', line) or re.search(r'^[a-zA-Z]\d{3}', line.strip()) or re.search(r'error:', line, re.IGNORECASE)):
            start_idx = max(0, i - 2)
            if start_idx > last_extracted_idx: critical_lines.extend(lines[start_idx:i+1])
            elif start_idx == last_extracted_idx: critical_lines.extend(lines[start_idx + 1:i+1])
            else: critical_lines.append(line)
            last_extracted_idx = i
    if not critical_lines:
        fallback_lines = [line for line in lines if re.search(r'(error|failed|exception|fatal)', line, re.IGNORECASE)]
        if fallback_lines: critical_lines = fallback_lines[-10:]
        else: critical_lines = ["[未找到明确异常关键字，展示日志尾部]"] + error_log[-1000:].split('\n')
    result = '\n'.join(critical_lines)
    return result[:max_chars] if len(result) > max_chars else result

def call_llm(system_prompt, user_content, trace, span_name):
    # ... (保持不变) ...
    with Span(span_name) as span:
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}]
        response = client.chat.completions.create(model="deepseek-coder", messages=messages, temperature=0.1, max_tokens=4096)
        trace.record_tokens(response.usage.prompt_tokens, response.usage.completion_tokens)
        span.set_attribute("tokens", f"in:{response.usage.prompt_tokens}, out:{response.usage.completion_tokens}")
    trace.add_span(span)
    return response.choices[0].message.content

# ================= 🌟 MCP 异步通信安全隔离模块 =================
class MCPAsyncExecutor:
    def __init__(self, max_workers=5):
        # 专用线程池
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="MCP_Worker")
        # 线程本地存储，保证每个线程有且仅有一个常驻 Loop
        self._local = threading.local()

    def _get_loop(self):
        """获取当前线程专属的 Event Loop，如果没有则创建并常驻"""
        if not hasattr(self._local, "loop"):
            self._local.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._local.loop)
        return self._local.loop

    def execute(self, coro):
        """同步方法：将协程投递到线程池执行并等待结果"""
        def _run_in_thread():
            loop = self._get_loop()
            # 在常驻 Loop 中执行协程
            return loop.run_until_complete(coro)

        # 提交给线程池，future.result() 会阻塞当前 Celery 线程，直到执行完毕
        future = self.executor.submit(_run_in_thread)
        return future.result()
    
# 全局单例
mcp_executor = MCPAsyncExecutor(max_workers=5)

def call_mcp_sandbox(files: dict, requirements: list) -> tuple[bool, str, dict]:
    """作为 MCP Client，请求远程的 Agent-Sandbox 服务 (基于 MCP 2.x)"""
    args = {"files": files, "requirements": requirements}
    
    async def _async_call():
        # 🌟 核心修改：连接到 /mcp 端点
        async with Client("http://127.0.0.1:8000/mcp") as mcp_client:
            res = await mcp_client.call_tool("run_sandbox_test", arguments=args)
            
            if hasattr(res, 'content') and len(res.content) > 0:
                return json.loads(res.content[0].text)
            return {"success": False, "error_log": "MCP Server 返回了空内容", "updated_files": files}
                
    try:
        # 使用安全线程运行异步函数
        res_dict = mcp_executor.execute(_async_call())
        return res_dict["success"], res_dict["error_log"], res_dict["updated_files"]
    except Exception as e:
        # 网络异常兜底
        print(f"❌ [Celery] MCP 网络调用失败:\n{traceback.format_exc()}")
        return False, f"MCP Server 网络调用失败: {str(e)}", files

@app.task(bind=True, max_retries=0)
def run_agent_task(self, requirement: str):
    trace = Trace(task_id=self.request.id)
    state = AgentState(requirement)
    print(f"\n[Worker] 开始处理任务: {trace.task_id}")
    
    # Phase 1 & 2
    state.plan = call_llm(prompts.PLANNER_PROMPT, requirement, trace, "Planner")
    
    coder_out = call_llm(prompts.CODER_PROMPT, f"规划如下：\n{state.plan}", trace, "Coder_Init")
    req_match = re.search(r'---REQUIREMENTS---(.*?)---END_REQUIREMENTS---', coder_out, re.DOTALL)
    if req_match:
        state.requirements = [line.strip() for line in req_match.group(1).strip().split('\n') if line.strip()]
    state.files = parse_multi_files(coder_out)
    
    if not state.files:
        trace.print_report()
        return {"status": "FAILED", "error": "大模型未生成任何有效文件"}

    tester_out = call_llm(prompts.TESTER_PROMPT, f"主逻辑代码：\n{state.files}\n依赖库：{state.requirements}", trace, "Tester_Init")
    test_files = parse_multi_files(tester_out)
    state.files.update(test_files)

    # Phase 3: Evaluation & Fixing Loop
    max_retries = 5
    last_error_hash = None
    # 在 Phase 3 循环外面加一个计数器
    same_error_count = 0
    
    for attempt in range(1, max_retries + 1):
        print(f"\n🔄 Phase 3: 执行测试 (第 {attempt} 次)...")
        
        with Span(f"Sandbox_Eval_Try{attempt}") as s_eval:
            # 🌟 测试同步调用sanbox改为mcp方式调用
            #success, state.error_log, updated_files = run_test(state.files, state.requirements)
            success, state.error_log, updated_files = call_mcp_sandbox(state.files, state.requirements)
            state.files = updated_files
            s_eval.set_attribute("success", success)
        trace.add_span(s_eval)

        if success:
            # 🌟 新增 Phase 4：测试通过后，进入独立的 Reviewer Agent 审查
            print("✅ 测试通过！正在唤醒 Reviewer Agent 进行深度代码审查...")
            
            # 把目前的完整代码发给 Reviewer
            full_code_str = "\n\n".join([f"### FILE: {k}\n```python\n{v}\n```" for k, v in state.files.items()])
            
            reviewer_out = call_llm(
                prompts.REVIEWER_PROMPT, 
                f"原始需求：\n{requirement}\n\n当前代码：\n{full_code_str}", 
                trace, f"Reviewer_Try{attempt}"
            )
            
            if "---REVIEW_FAIL---" in reviewer_out:
                print("❌ Reviewer 发现了严重漏洞，打回重写！")
                # 提取审查意见，作为新的 Error 塞给 Fixer
                review_error = reviewer_out.split("---REVIEW_FAIL---")[1].split("---END_REVIEW_FAIL---")[0].strip()
                state.error_log = f"【代码审查未通过】\n{review_error}"
                
                # 这里不 return，继续走下面的 Fixer 流程
            else:
                print("✅ 测试通过！")
                trace.print_report()
                return {"status": "SUCCESS", "files": state.files}

        compressed_error = extract_error_trace(state.error_log)
        if "has no attribute" in compressed_error:
            missing_matches = re.findall(r'Module "([^"]+)" has no attribute "([^"]+)"', compressed_error)
            
            hint = "\n【系统排障提示】检测到属性缺失报错。请排查以下可能：\n"
            hint += "1. 拼写是否一致？\n"
            hint += "2. 是否导错了模块？该属性可能定义在其他文件中。\n"
            hint += "3. 如果确实需要新功能，请在对应的源文件中补充定义，或使用已有的最接近类名。\n"
            
            # 🌟 高级辅助：如果开启了 RepoMap，我们甚至可以找出目标文件里现存的相似类名推荐给大模型
            for mod, attr in missing_matches:
                target_file = mod.replace(".", "/") + ".py"
                if target_file in state.files:
                    try:
                        tree = ast.parse(state.files[target_file])
                        existing_classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
                        if existing_classes:
                            hint += f"4. 目标文件 {target_file} 中现存的类有：{', '.join(existing_classes)}。请确认是否拼写错误或应该复用。\n"
                    except:
                        pass
                        
            compressed_error = hint + "\n" + compressed_error
        # 🌟 新增：如果发现未定义报错，强制引导大模型去补定义
        if "Undefined name" in compressed_error or "is not defined" in compressed_error:
            compressed_error = (
                "【Infra提示】检测到未定义的函数或变量。如果这是你自己引入的辅助函数，"
                "请必须在本文件内补全 `def xxx(...):` 定义，绝对不要通过增加 import 来欺骗系统！\n" 
                + compressed_error
            )
        # 未定义报错增强
        if "NameError" in compressed_error or "Undefined name" in compressed_error or "is not defined" in compressed_error:
            # 提取出缺失的变量名
            missing_vars = re.findall(r"name '([^']+)' is not defined", compressed_error)
            if not missing_vars:
                missing_vars = re.findall(r"Undefined name `([^`]+)`", compressed_error)
                
            var_hint = ""
            for v in missing_vars:
                # 如果变量名是大写的，大概率是常量
                if v.isupper():
                    var_hint += f"  - 系统检测到你使用了未定义的常量 `{v}`。请务必在文件顶部补全其定义（例如 `{v} = 10000.0`）！\n"
                else:
                    var_hint += f"  - 系统检测到你使用了未定义的变量/函数 `{v}`。请务必在当前文件内补全定义！\n"

            compressed_error = (
                "【Infra提示】检测到未定义的函数或变量，绝对不要通过增加无关的 import 来欺骗系统！请补齐以下定义：\n"
                + var_hint + "\n" + compressed_error
            )
        print(f"\n❌ 执行失败，提取到的报错日志如下:\n{'='*30}\n{compressed_error}\n{'='*30}")
        
        # 熔断
        normalized_error = re.sub(r'\.py:\d+', '.py', compressed_error)
        current_error_hash = hashlib.md5(normalized_error.encode('utf-8')).hexdigest()
        if current_error_hash == last_error_hash:
            same_error_count += 1
            if same_error_count >= 2:
                print("🚨 连续两次报错完全一致，大模型已无计可施，强制中止以免浪费 Token！")
                trace.print_report()
                return {"status": "FAILED", "error": "连续死循环，强制熔断"}
            compressed_error = f"你上一次的修复完全无效！请彻底推翻思路。\n报错：\n{compressed_error}"
        last_error_hash = current_error_hash

        # 🌟 核心：多文件 AST 调用链提取与切片
        call_chains = extract_multi_file_call_chains(compressed_error)
        sliced_files = compress_multi_files(state.files, call_chains, compressed_error)
        
        # 计算压缩率，打印日志
        original_chars = sum(len(v) for v in state.files.values())
        sliced_chars = sum(len(v) for v in sliced_files.values())
        print(f"✂️ 多文件 AST 压缩生效: 整体代码 {original_chars} -> {sliced_chars} 字符")
        if call_chains:
            print(f"🎯 命中报错文件: {list(call_chains.keys())}")

        # 组装发给 LLM 的局部上下文
        file_tree_str = "\n".join([f"- {k}" for k in state.files.keys()])

        # =====================================================================
        # 🌟 核心升级：基于 Kahn 算法的真实 DAG 拓扑排序
        # =====================================================================
        adj_list = {f: set() for f in sliced_files.keys()}
        in_degree = {f: 0 for f in sliced_files.keys()}
        
        # 1. 构建依赖图 (被依赖方 -> 依赖方)
        for f, code in sliced_files.items():
            try:
                tree = ast.parse(code)
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        # 将 import 的模块转换为文件路径 (如 src.models -> src/models.py)
                        mod_path = node.module.replace(".", "/") + ".py"
                        if mod_path in sliced_files:
                            adj_list[mod_path].add(f)  # mod_path 被 f 依赖
                            in_degree[f] += 1          # f 的入度 +1
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            mod_path = alias.name.replace(".", "/") + ".py"
                            if mod_path in sliced_files:
                                adj_list[mod_path].add(f)
                                in_degree[f] += 1
            except SyntaxError:
                pass

        # 2. 初始化队列（入度为 0 的节点）
        queue = [f for f in sliced_files.keys() if in_degree[f] == 0]
        queue.sort() # 仅在初始时排序一次，保证起始节点顺序稳定
        sorted_files = []

        # 3. Kahn 算法遍历
        while queue:
            curr = queue.pop(0)
            sorted_files.append(curr)
            
            # 对当前节点的下游节点，收集本轮新入度为 0 的节点
            newly_added = []
            for dependent_file in adj_list[curr]:
                in_degree[dependent_file] -= 1
                if in_degree[dependent_file] == 0:
                    newly_added.append(dependent_file)
            
            # 对新加入的平级节点按字母序排列后，追加到队尾
            newly_added.sort()
            queue.extend(newly_added)

        # 4. 循环依赖兜底
        if len(sorted_files) < len(sliced_files):
            remaining = set(sliced_files.keys()) - set(sorted_files)
            sorted_files.extend(sorted(list(remaining)))
            
        print(f"📊 拓扑排序完成，修复顺序: {sorted_files}")
        # 5. 按照拓扑顺序组装 Prompt
        sliced_files_str = ""
        for k in sorted_files:
            sliced_files_str += f"### FILE: {k}\n```python\n{sliced_files[k]}\n```\n\n"

        # Fixer Coder
        print("🛠️ 唤醒 Fixer 修复主逻辑...")
        fix_code_prompt = f"报错信息：\n{compressed_error}\n\n当前项目文件树：{file_tree_str}\n\n当前需要修复的相关代码（已通过 Kahn 算法按 **底层被依赖方 -> 上层依赖方** 的真实拓扑顺序严格排序）：\n{sliced_files_str}\n【Infra 修复死命令 - 拓扑自洽】1. **自上而下修复**：请先确认最底层契约（如 contracts.py, base.py）的参数和类型是完全正确且符合需求的，然后再去修复上层的调用方。2. **一次性输出**：如果你修改了底层契约的签名，请务必一次性返回所有需要同步修改的调用方文件。3. **禁止震荡**：绝对禁止在底层和上层之间来回修改类型。一旦你在底层定死了类型，上层必须无条件服从。4. **【属性缺失特判】**：如果系统提示了 'has no attribute' 报错，并已拉取了源文件，请立即在源文件中补充定义，绝对不要通过删除导入来逃避。"
        fixed_code_out = call_llm(prompts.FIXER_CODER_PROMPT, fix_code_prompt, trace, f"Fixer_Code_Try{attempt}")
        fixed_files = parse_multi_files(fixed_code_out)
        
        # 🌟 核心防护：Coder 只能修改 src/ 目录下的文件
        if fixed_files:
            coder_patch = {k: v for k, v in fixed_files.items() if k.startswith("src/")}
            state.files = stitch_multi_files(state.files, coder_patch)

        # Fixer Tester
        print("🛠️ 唤醒 Fixer 修复测试用例...")
        fix_test_prompt = f"报错信息：\n{compressed_error}\n\n当前项目文件树：{file_tree_str}\n\n当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n【Infra 修复死命令 - 拓扑自洽】请仔细核对上述已修正的底层契约和实现，同步修改测试用例，确保测试断言和参数类型与底层实现绝对一致。返回需要修改的测试文件。"
        fixed_test_out = call_llm(prompts.FIXER_TESTER_PROMPT, fix_test_prompt, trace, f"Fixer_Test_Try{attempt}")
        fixed_test_files = parse_multi_files(fixed_test_out)
        
        # 🌟 核心防护：Tester 只能修改 tests/ 目录下的文件
        if fixed_test_files:
            tester_patch = {k: v for k, v in fixed_test_files.items() if k.startswith("tests/")}
            state.files = stitch_multi_files(state.files, tester_patch)

    print("🚨 达到最大重试次数，任务失败。")
    trace.print_report()
    return {"status": "FAILED", "error": "达到最大重试次数"}