# tasks.py
import os
import re
import hashlib
from celery import Celery
from openai import OpenAI
from dotenv import load_dotenv

import asyncio
import json
import redis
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
app.conf.update(worker_concurrency=2,
                worker_prefetch_multiplier=1,
                task_acks_late=True,              # 🌟 任务执行完才发 ack
                worker_reject_on_worker_lost=True # 🌟 Worker 异常退出时，任务重回队列
)
app.conf.broker_transport_options = {
    'visibility_timeout': 120,  # 2分钟失联判定
    'on_message_resume': True,  # 开启自动续期（Celery 5.x+）
}
client = OpenAI(api_key=os.getenv("DEEPSEEK_API_KEY"), base_url="https://api.deepseek.com/v1")

class AgentState:
    def __init__(self, requirement: str):
        self.requirement = requirement
        self.plan = ""
        self.files = {}
        self.requirements = []
        self.phase = "PLANNING"
        self.attempt = 1
        self.max_attempts = 5
        self.error_log = ""
        self.last_error_hash = None
        self.same_error_count = 0
        self.is_success = False

    def to_dict(self):
        """序列化为字典，以便存入 Redis"""
        return {
            "requirement": self.requirement,
            "plan": self.plan,
            "files": self.files,
            "requirements": self.requirements,
            "phase": self.phase,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "error_log": self.error_log,
            "last_error_hash": self.last_error_hash,
            "same_error_count": self.same_error_count,
            "is_success": self.is_success
        }

    @classmethod
    def from_dict(cls, data: dict):
        """从 Redis 的字典反序列化为实例"""
        state = cls(data["requirement"])
        state.plan = data.get("plan", "")
        state.files = data.get("files", {})
        state.requirements = data.get("requirements", [])
        state.phase = data.get("phase", "PLANNING")
        state.attempt = data.get("attempt", 1)
        state.max_attempts = data.get("max_attempts", 5)
        state.error_log = data.get("error_log", "")
        state.last_error_hash = data.get("last_error_hash")
        state.same_error_count = data.get("same_error_count", 0)
        state.is_success = data.get("is_success", False)
        return state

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
            end_idx = min(len(lines), i + 2) # i+2 意味着切片会包含到 i+1

            # 统一计算起始点，处理重叠
            actual_start = max(start_idx, last_extracted_idx + 1)

            # 直接切片，包含到了 i+1 行（即下一行）
            if actual_start < end_idx:
                critical_lines.extend(lines[actual_start:end_idx])
                last_extracted_idx = end_idx - 1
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

# tasks.py

def handle_planning(state: AgentState, trace: Trace):
    """处理规划、初始编码和测试代码生成"""
    print("\n🧠 [Phase 1 & 2] Planning & Coding...")
    state.plan = call_llm(prompts.PLANNER_PROMPT, state.requirement, trace, "Planner")
    
    coder_out = call_llm(prompts.CODER_PROMPT, f"规划如下：\n{state.plan}", trace, "Coder_Init")
    req_match = re.search(r'---REQUIREMENTS---(.*?)---END_REQUIREMENTS---', coder_out, re.DOTALL)
    if req_match:
        state.requirements = [line.strip() for line in req_match.group(1).strip().split('\n') if line.strip()]
    state.files = parse_multi_files(coder_out)
    
    if not state.files:
        print("⚠️ 大模型未生成任何有效文件，直接失败。")
        state.phase = "FAILED"
        return

    tester_out = call_llm(prompts.TESTER_PROMPT, f"主逻辑代码：\n{state.files}\n依赖库：{state.requirements}", trace, "Tester_Init")
    test_files = parse_multi_files(tester_out)
    state.files.update(test_files)
    
    # 流转到测试验证阶段
    state.phase = "EVALUATING"


def handle_evaluating(state: AgentState, trace: Trace):
    """执行沙箱测试，并处理失败时的错误提取与熔断"""
    print(f"\n🔄 [Phase 3] 执行沙箱测试 (第 {state.attempt} 次)...")
    
    with Span(f"Sandbox_Eval_Try{state.attempt}") as s_eval:
        success, state.error_log, updated_files = call_mcp_sandbox(state.files, state.requirements)
        state.files = updated_files
        s_eval.set_attribute("success", success)
    trace.add_span(s_eval)

    if success:
        # 测试通过，流转到 Review 阶段
        state.phase = "REVIEWING"
    else:
        # 测试失败，提取报错并做熔断判断
        compressed_error = extract_error_trace(state.error_log)
        state.error_log = compressed_error
        
        normalized_error = re.sub(r'\.py:\d+', '.py', compressed_error)
        current_error_hash = hashlib.md5(normalized_error.encode('utf-8')).hexdigest()
        
        if current_error_hash == state.last_error_hash:
            state.same_error_count += 1
            if state.same_error_count >= 2:
                print("🚨 连续两次报错完全一致，大模型已无计可施，强制中止以免浪费 Token！")
                state.phase = "FAILED"
                return
            state.error_log = f"你上一次的修复完全无效！请彻底推翻思路。\n报错：\n{compressed_error}"
        else:
            state.same_error_count = 0
            
        state.last_error_hash = current_error_hash
        # 流转到修复阶段
        state.phase = "FIXING"


def handle_reviewing(state: AgentState, trace: Trace):
    """代码审查员介入，决定是通过还是打回"""
    print("✅ 测试通过！正在唤醒 Reviewer Agent 进行深度代码审查...")
    
    full_code_str = "\n\n".join([f"### FILE: {k}\n```python\n{v}\n```" for k, v in state.files.items()])
    
    reviewer_out = call_llm(
        prompts.REVIEWER_PROMPT, 
        f"原始需求：\n{state.requirement}\n\n当前代码：\n{full_code_str}", 
        trace, f"Reviewer_Try{state.attempt}"
    )
    
    if "---REVIEW_FAIL---" in reviewer_out:
        print("❌ Reviewer 发现了严重漏洞，打回重写！")
        review_error = reviewer_out.split("---REVIEW_FAIL---")[1].split("---END_REVIEW_FAIL---")[0].strip()
        state.error_log = f"【代码审查未通过】\n{review_error}"
        # 流转到修复阶段
        state.phase = "FIXING"
    else:
        print("🎉 Reviewer 审查通过！代码达到生产级标准。")
        state.is_success = True
        state.phase = "SUCCESS"


def handle_fixing(state: AgentState, trace: Trace):
    """组装上下文、Kahn 拓扑排序、调用 Fixer 修复"""
    print("🛠️ 正在准备修复上下文...")
    
    # 1. 增强报错提示
    compressed_error = state.error_log
    if "has no attribute" in compressed_error:
        missing_matches = re.findall(r'Module "([^"]+)" has no attribute "([^"]+)"', compressed_error)
        hint = "\n【系统排障提示】检测到属性缺失报错。请排查以下可能：\n"
        hint += "1. 拼写是否一致？\n2. 是否导错了模块？该属性可能定义在其他文件中。\n3. 如果确实需要新功能，请在对应的源文件中补充定义，或使用已有的最接近类名。\n"
        for mod, attr in missing_matches:
            target_file = mod.replace(".", "/") + ".py"
            if target_file in state.files:
                try:
                    tree = ast.parse(state.files[target_file])
                    existing_classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
                    if existing_classes:
                        hint += f"4. 目标文件 {target_file} 中现存的类有：{', '.join(existing_classes)}。请确认是否拼写错误或应该复用。\n"
                except: pass
        compressed_error = hint + "\n" + compressed_error
        
    # 未定义报错增强
    if "Undefined name" in compressed_error or "is not defined" in compressed_error or "NameError" in compressed_error:
        missing_vars = re.findall(r"name '([^']+)' is not defined", compressed_error)
        if not missing_vars:
            missing_vars = re.findall(r"Undefined name `([^`]+)`", compressed_error)
            
        var_hint = ""
        for v in missing_vars:
            # 🌟 强制识别缺失的类
            if v[0].isupper() or v.startswith("_"):
                var_hint += (
                    f"  - 【严重警告 - 缺失类定义】系统检测到你使用了未定义的类/类型 `{v}`。\n"
                    f"    **必须立即在当前修复的文件底部（或顶部）写出这个类的完整定义！**\n"
                    f"    例如：\n"
                    f"    class {v}:\n"
                    f"        def __init__(self, *args, **kwargs):\n"
                    f"            pass\n"
                    f"        def parse(self, line: str) -> dict:\n"
                    f"            # 补充你的逻辑\n"
                    f"            pass\n"
                    f"    绝对禁止只写 `import {v}`，因为它是你自己发明的适配器，别的文件根本没有！\n\n"
                )
            # ...
    # 在 handle_fixing 中，准备发给 Fixer 的 compressed_error
    if "contracts.py" in compressed_error:
        compressed_error = (
            "🚨🚨🚨【严重警告】当前报错涉及 `src/contracts.py`。\n"
            "契约文件是绝对不可变的！哪怕契约有争议，也必须修改上游业务代码去适配它。\n"
            "如果你返回了 `src/contracts.py`，系统将直接丢弃你的修改！请立刻修改调用方！\n\n"
        ) + compressed_error
    if "[literal-required]" in compressed_error or "TypedDict key must be a string literal" in compressed_error:
        compressed_error = (
            "【Infra修复模板 - TypedDict动态索引】\n"
            "由于 Mypy 禁止动态 Key 使用 TypedDict，请**严格按以下代码模式重写你的函数**：\n"
            "```python\n"
            "from typing import cast\n"
            "\n"
            "def your_function(...) -> AggregatedLogs:\n"
            "    # Step 1: 用普通 dict 做中间变量\n"
            "    result_dict: dict[str, dict[str, int]] = {}\n"
            "    for line in logs:\n"
            "        module, level = parse(line)\n"
            "        result_dict.setdefault(module, {})\n"
            "        result_dict[module][level] = result_dict[module].get(level, 0) + 1\n"
            "    # Step 2: 在 return 时 cast 回契约类型\n"
            "    return cast(AggregatedLogs, result_dict)\n"
            "```\n"
            "**核心要求**：所有对结果字典的赋值操作，都必须在 `result_dict` 上完成，绝对禁止直接对 `AggregatedLogs` 类型的变量做动态 Key 赋值！\n\n"
        ) + compressed_error
        
    print(f"\n❌ 提取到的报错日志如下:\n{'='*30}\n{compressed_error}\n{'='*30}")

    # 2. AST 切片
    call_chains = extract_multi_file_call_chains(compressed_error)
    sliced_files = compress_multi_files(state.files, call_chains, compressed_error)
    
    original_chars = sum(len(v) for v in state.files.values())
    sliced_chars = sum(len(v) for v in sliced_files.values())
    print(f"✂️ 多文件 AST 压缩生效: 整体代码 {original_chars} -> {sliced_chars} 字符")
    if call_chains:
        print(f"🎯 命中报错文件: {list(call_chains.keys())}")

    file_tree_str = "\n".join([f"- {k}" for k in state.files.keys()])

    # 3. Kahn 算法拓扑排序
    adj_list = {f: set() for f in sliced_files.keys()}
    in_degree = {f: 0 for f in sliced_files.keys()}
    
    for f, code in sliced_files.items():
        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    mod_path = node.module.replace(".", "/") + ".py"
                    if mod_path in sliced_files:
                        adj_list[mod_path].add(f)
                        in_degree[f] += 1
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        mod_path = alias.name.replace(".", "/") + ".py"
                        if mod_path in sliced_files:
                            adj_list[mod_path].add(f)
                            in_degree[f] += 1
        except SyntaxError:
            pass

    queue = [f for f in sliced_files.keys() if in_degree[f] == 0]
    queue.sort()
    sorted_files = []

    while queue:
        curr = queue.pop(0)
        sorted_files.append(curr)
        newly_added = []
        for dependent_file in adj_list[curr]:
            in_degree[dependent_file] -= 1
            if in_degree[dependent_file] == 0:
                newly_added.append(dependent_file)
        newly_added.sort()
        queue.extend(newly_added)

    if len(sorted_files) < len(sliced_files):
        remaining = set(sliced_files.keys()) - set(sorted_files)
        sorted_files.extend(sorted(list(remaining)))
        
    print(f"📊 拓扑排序完成，修复顺序: {sorted_files}")
    
    sliced_files_str = ""
    for k in sorted_files:
        sliced_files_str += f"### FILE: {k}\n```python\n{sliced_files[k]}\n```\n\n"

    # 4. 唤醒 Fixer Coder 修复主逻辑
    print("🛠️ 唤醒 Fixer 修复主逻辑...")
    fix_code_prompt = f"报错信息：\n{compressed_error}\n\n当前项目文件树：{file_tree_str}\n\n当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n【Infra 修复死命令 - 拓扑自洽】1. **自上而下修复**。2. **一次性输出所有需要同步修改的调用方文件**。3. **禁止震荡**。4. **【属性缺失特判】**：遇到 'has no attribute' 且已提供源文件时，立即补充定义，不准逃避。"
    fixed_code_out = call_llm(prompts.FIXER_CODER_PROMPT, fix_code_prompt, trace, f"Fixer_Code_Try{state.attempt}")
    fixed_files = parse_multi_files(fixed_code_out)
    
    if fixed_files:
        # 1. 判断是否是"契约自身的错误"（允许修改 contracts.py）
        contract_self_errors = ["empty-body", "Missing return statement", "syntax", "unused-ignore", "annotation-unchecked"]
        # 2. 判断是否是"契约被违反的错误"（禁止修改 contracts.py）
        contract_violation_errors = ["incompatible type", "has no attribute", "argument", "no overloads"]
        
        is_contract_self_error = any(e in compressed_error for e in contract_self_errors)
        is_contract_violation = any(e in compressed_error for e in contract_violation_errors)
        
        # 只有 "错误在 contracts.py 里" AND "是契约自身错误" AND "不是契约被违反" 时，才允许修改
        allow_modify_contracts = (
            re.search(r'contracts\.py:\d+: error:', compressed_error) is not None 
            and is_contract_self_error 
            and not is_contract_violation
        )
        
        coder_patch = {}
        for k, v in fixed_files.items():
            if k.startswith("src/"):
                if "contracts.py" in k:
                    # 🌟 内容比对：如果返回的内容和原内容一样，说明是"原样返回"，直接跳过，不报错
                    if state.files.get(k, "").strip() == v.strip():
                        continue
                    # 内容真的改了，才判断是否允许放行
                    if not allow_modify_contracts:
                        print(f"🚫 拦截违规操作：大模型试图修改契约文件 {k}，已被 Infra 层强制丢弃！")
                        continue
                coder_patch[k] = v
        state.files = stitch_multi_files(state.files, coder_patch)

    # 5. 唤醒 Fixer Tester 修复测试
    print("🛠️ 唤醒 Fixer 修复测试用例...")
    fix_test_prompt = f"报错信息：\n{compressed_error}\n\n当前项目文件树：{file_tree_str}\n\n当前需要修复的相关代码（已按拓扑顺序严格排序）：\n{sliced_files_str}\n【Infra 修复死命令 - 拓扑自洽】请仔细核对上述已修正的底层契约和实现，同步修改测试用例。"
    fixed_test_out = call_llm(prompts.FIXER_TESTER_PROMPT, fix_test_prompt, trace, f"Fixer_Test_Try{state.attempt}")
    fixed_test_files = parse_multi_files(fixed_test_out)
    
    if fixed_test_files:
        tester_patch = {k: v for k, v in fixed_test_files.items() if k.startswith("tests/")}
        state.files = stitch_multi_files(state.files, tester_patch)

    # 6. 更新重试次数并决定下一步去向
    state.attempt += 1
    if state.attempt > state.max_attempts:
        print("🚨 达到最大重试次数，任务失败。")
        state.phase = "FAILED"
    else:
        state.phase = "EVALUATING"

redis_client = redis.Redis(host='localhost', port=6379, db=1, decode_responses=True)

@app.task(bind=True, max_retries=3)
def run_agent_task(self, requirement: str):
    trace = Trace(task_id=self.request.id)
    task_id = self.request.id
    
    # 🌟 核心：尝试从 Redis 恢复断点
    redis_key = f"agent_state:{task_id}"
    cached_state = redis_client.get(redis_key)
    
    if cached_state:
        print(f"\n♻️ [Worker] 发现历史断点记录，正在恢复任务状态...")
        state = AgentState.from_dict(json.loads(cached_state))
        # 如果恢复的 phase 是 SUCCESS/FAILED，说明之前已经跑完了，直接返回
        if state.phase in ["SUCCESS", "FAILED"]:
            return {"status": state.phase, "files": state.files}
    else:
        print(f"\n[Worker] 开始处理任务: {task_id}")
        state = AgentState(requirement)

    # 🌟 状态机驱动主循环
    while state.phase not in ["SUCCESS", "FAILED"]:
        # 每次进入新状态前，先将当前状态落盘
        redis_client.set(redis_key, json.dumps(state.to_dict(), ensure_ascii=False))

        if state.phase == "PLANNING":
            handle_planning(state, trace)
        elif state.phase == "EVALUATING":
            handle_evaluating(state, trace)
        elif state.phase == "REVIEWING":
            handle_reviewing(state, trace)
        elif state.phase == "FIXING":
            handle_fixing(state, trace)
        else:
            print(f"⚠️ 未知状态: {state.phase}")
            state.phase = "FAILED"

    # 🌟 任务结束，清理 Redis 缓存（如果是成功的话）
    if state.phase == "SUCCESS":
        redis_client.delete(redis_key)
        trace.print_report()
        return {"status": "SUCCESS", "files": state.files}
    else:
        # 失败的话，可以选择保留或删除。这里建议保留，方便人工排查
        trace.print_report()
        return {"status": "FAILED", "error": f"在状态 {state.phase} 时任务失败或熔断"}