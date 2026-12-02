# tasks.py
import os
import re
import hashlib
from celery import Celery
from openai import OpenAI
from dotenv import load_dotenv

import prompts
from executor import run_test
from tracer import Trace, Span
from ast_compressor import extract_call_chain_lines, compress_code_with_ast, stitch_code_with_ast

load_dotenv()

app = Celery('agent_tasks', broker='redis://localhost:6379/0', backend='redis://localhost:6379/0')
app.conf.update(worker_concurrency=2, worker_prefetch_multiplier=1)

client = OpenAI(api_key=os.getenv("DEEPSEEK_API_KEY"), base_url="https://api.deepseek.com/v1")

class AgentState:
    def __init__(self, requirement):
        self.requirement = requirement
        self.plan = ""
        self.code = ""
        self.test_code = ""
        self.error_log = ""
        self.requirements = []

def extract_error_trace(error_log: str, max_chars: int = 3000) -> str:
    if not error_log:
        return "未知错误：执行无输出。"
    
    lines = error_log.split('\n')
    critical_lines = []
    last_extracted_idx = -1 
    
    # 第一优先级：精准匹配 pytest 标准报错 (包含行号)
    for i, line in enumerate(lines):
        if (line.strip().startswith("E ") or 
            "Traceback (most recent call last)" in line or 
            re.search(r'(Error|Exception|Failed):', line) or
            re.search(r'\.py:\d+', line) or
            # 🌟 新增：匹配 Ruff 的 F841, E501 等规则代码
            re.search(r'^[a-zA-Z]\d{3}', line.strip()) or 
            # 🌟 新增：匹配 Mypy 的小写 error:（忽略大小写）
            re.search(r'error:', line, re.IGNORECASE)):
            
            start_idx = max(0, i - 2) # 抓取前两行作为上下文
            if start_idx > last_extracted_idx:
                critical_lines.extend(lines[start_idx:i+1])
            elif start_idx == last_extracted_idx:
                critical_lines.extend(lines[start_idx + 1:i+1])
            else:
                critical_lines.append(line)
            last_extracted_idx = i

    # 第二优先级（兜底）：如果第一优先级啥都没抓到
    if not critical_lines:
        fallback_lines = []
        for i, line in enumerate(lines):
            if re.search(r'(error|failed|exception|fatal)', line, re.IGNORECASE):
                fallback_lines.append(line)
                
        if fallback_lines:
            critical_lines = fallback_lines[-10:]
        else:
            # 第三优先级（最终底线）：连关键字都没有
            tail_chars = error_log[-1000:]
            critical_lines = ["[未找到明确异常关键字，展示日志尾部]"] + tail_chars.split('\n')

    result = '\n'.join(critical_lines)
    
    if len(result) > max_chars:
        result = f"...[前方日志省略]...\n" + result[-max_chars:]
        
    return result

def call_llm(system_prompt, user_content, trace, span_name):
    with Span(span_name) as span:
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}]
        response = client.chat.completions.create(
            model="deepseek-coder", 
            messages=messages, 
            temperature=0.1, 
            max_tokens=4096
        )
        trace.record_tokens(response.usage.prompt_tokens, response.usage.completion_tokens)
        span.set_attribute("tokens", f"in:{response.usage.prompt_tokens}, out:{response.usage.completion_tokens}")
    trace.add_span(span)
    return response.choices[0].message.content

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
    code_match = re.search(r'---CODE---(.*?)---END_CODE---', coder_out, re.DOTALL)
    state.code = code_match.group(1).strip() if code_match else coder_out
    
    tester_out = call_llm(prompts.TESTER_PROMPT, f"主逻辑代码：\n{state.code}\n依赖库：{state.requirements}", trace, "Tester_Init")
    test_match = re.search(r'---TEST_CODE---(.*?)---END_TEST_CODE---', tester_out, re.DOTALL)
    state.test_code = test_match.group(1).strip() if test_match else tester_out

    # Phase 3: 执行与修复循环
    max_retries = 3
    last_error_hash = None
    
    for attempt in range(1, max_retries + 1):
        print(f"\n🔄 Phase 3: 执行测试 (第 {attempt} 次)...")
        
        with Span(f"Sandbox_Eval_Try{attempt}") as s_eval:
            # 🌟 接收 4 个返回值
            success, state.error_log, updated_code, updated_test_code = run_test(
                state.code, state.test_code, state.requirements
            )
            # 🌟 同步回内存状态
            state.code = updated_code
            state.test_code = updated_test_code
            
            s_eval.set_attribute("success", success)
        trace.add_span(s_eval)

        if success:
            print("✅ 测试通过！")
            trace.print_report()
            return {"status": "SUCCESS", "code": state.code, "test_code": state.test_code}

        # 🌟 打印真实的报错信息，方便排障
        compressed_error = extract_error_trace(state.error_log)
        print(f"\n❌ 执行失败，提取到的报错日志如下:\n{'='*30}\n{compressed_error}\n{'='*30}")
        
        # 熔断去重
        normalized_error = re.sub(r'\.py:\d+', '.py', compressed_error)
        current_error_hash = hashlib.md5(normalized_error.encode('utf-8')).hexdigest()
        if current_error_hash == last_error_hash:
            print("🚨 警告：当前报错与上一次完全一致，强制注入惩罚指令。")
            compressed_error = f"你上一次的修复完全无效！请彻底推翻思路。\n报错：\n{compressed_error}"
        last_error_hash = current_error_hash

        # 🌟 核心：AST 提取调用链并切片
        error_lines = extract_call_chain_lines(compressed_error)

        # 🌟 如果报错是静态检查失败，强制禁用 AST 压缩，全量给大模型看
        if "静态检查失败" in compressed_error or "Ruff" in compressed_error or "Mypy" in compressed_error:
            print("⚠️ 检测到静态检查错误，为保证全局修复，禁用 AST 切片。")
            coder_code_for_fix = state.code
            tester_code_for_fix = state.test_code
        else:
            coder_code_for_fix = compress_code_with_ast(state.code, error_lines)
            tester_code_for_fix = compress_code_with_ast(state.test_code, error_lines)
        
        print(f"✂️ AST 压缩生效: 主代码 {len(state.code)} -> {len(coder_code_for_fix)} 字符 | 测试代码 {len(state.test_code)} -> {len(tester_code_for_fix)} 字符")

        # Fixer Coder
        print("🛠️ 唤醒 Fixer 修复主逻辑...")
        fix_code_prompt = f"报错信息：\n{compressed_error}\n\n相关的逻辑代码：\n{coder_code_for_fix}\n请修复并返回。"
        fixed_code_out = call_llm(prompts.FIXER_CODER_PROMPT, fix_code_prompt, trace, f"Fixer_Code_Try{attempt}")
        code_match = re.search(r'---CODE---(.*?)---END_CODE---', fixed_code_out, re.DOTALL)
        if code_match:
            # 缝合代码
            state.code = stitch_code_with_ast(state.code, code_match.group(1).strip())

        # Fixer Tester
        print("🛠️ 唤醒 Fixer 修复测试用例...")
        fix_test_prompt = f"报错信息：\n{compressed_error}\n\n相关的测试代码：\n{tester_code_for_fix}\n请修复并返回。"
        fixed_test_out = call_llm(prompts.FIXER_TESTER_PROMPT, fix_test_prompt, trace, f"Fixer_Test_Try{attempt}")
        test_match = re.search(r'---TEST_CODE---(.*?)---END_TEST_CODE---', fixed_test_out, re.DOTALL)
        if test_match:
            # 缝合测试代码
            state.test_code = stitch_code_with_ast(state.test_code, test_match.group(1).strip())

    print("🚨 达到最大重试次数，任务失败。")
    trace.print_report()
    return {"status": "FAILED", "error": "达到最大重试次数"}