# agent.py
import os
import re
import sys
import hashlib
import uuid
from openai import OpenAI
from dotenv import load_dotenv

import prompts
from executor import run_test
from tracer import Trace, Span

load_dotenv()
client = OpenAI(
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com/v1"
)

# --- 全局状态对象 ---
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
    
    for i, line in enumerate(lines):
        if (line.strip().startswith("E ") or 
            "Traceback (most recent call last)" in line or 
            re.search(r'(Error|Exception|Failed):', line)):
            start_idx = max(0, i - 2)
            if start_idx > last_extracted_idx:
                critical_lines.extend(lines[start_idx:i+1])
            elif start_idx == last_extracted_idx:
                critical_lines.extend(lines[start_idx + 1:i+1])
            else:
                critical_lines.append(line)
            last_extracted_idx = i

    if not critical_lines:
        critical_lines = lines[-15:]
    result = '\n'.join(critical_lines)
    if len(result) > max_chars:
        result = result[:max_chars] + f"\n... [日志过长截断] ..."
    return result

def call_llm(system_prompt, user_content, trace, span_name):
    """封装 LLM 调用与 Trace 记录"""
    with Span(span_name) as span:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]
        response = client.chat.completions.create(
            model="deepseek-coder",
            messages=messages,
            temperature=0.1,
            max_tokens=4096
        )
        usage = response.usage
        trace.record_tokens(usage.prompt_tokens, usage.completion_tokens)
        span.set_attribute("tokens", f"in:{usage.prompt_tokens}, out:{usage.completion_tokens}")
    trace.add_span(span)
    return response.choices[0].message.content

def multi_agent_orchestrator(requirement: str):
    trace = Trace(task_id=str(uuid.uuid4())[:8])
    state = AgentState(requirement)
    print(f"\n🎯 任务需求: {requirement}\n")

    # Phase 1: Planning
    print("🧠 Phase 1: Planner 正在拆解需求...")
    state.plan = call_llm(prompts.PLANNER_PROMPT, requirement, trace, "Planner")
    print("\n💻 生成规划 [plan]:\n" + "="*40)
    print(state.plan)
    print("="*40)
    
    # Phase 2: Coding & Testing
    print("💻 Phase 2: Coder 和 Tester 正在并行(串行模拟)工作...")
    coder_out = call_llm(prompts.CODER_PROMPT, f"规划如下：\n{state.plan}", trace, "Coder_Init")
    state.code = re.search(r'---CODE---(.*?)---END_CODE---', coder_out, re.DOTALL).group(1).strip()
    print("\n💻 生成主代码 [code]:\n" + "="*40)
    print(state.code)
    print("="*40)
    
    tester_out = call_llm(prompts.TESTER_PROMPT, f"规划如下：\n{state.plan}\n主逻辑代码：\n{state.code}", trace, "Tester_Init")
    state.test_code = re.search(r'---TEST_CODE---(.*?)---END_TEST_CODE---', tester_out, re.DOTALL).group(1).strip()
    print("\n💻 生成测试代码 [test code]:\n" + "="*40)
    print(state.test_code)
    print("="*40)
    
    # 默认无额外依赖，可让 Tester 分析出依赖或写死
    state.requirements = [] 

    # Phase 3: Evaluation & Fixing Loop
    max_retries = 3
    last_error_hash = None
    
    for attempt in range(1, max_retries + 1):
        print(f"\n⚙️ Phase 3: 执行测试 (第 {attempt} 次)...")
        with Span(f"Sandbox_Eval_Try{attempt}") as s_eval:
            success, state.error_log = run_test(state.code, state.test_code, state.requirements)
            s_eval.set_attribute("success", success)
        trace.add_span(s_eval)

        if success:
            print("✅ 多 Agent 协作任务完成！")
            trace.print_report()
            return state.code, state.test_code

        print("❌ 测试失败，进入 Fixer 环节...")
        compressed_error = extract_error_trace(state.error_log)
        print(compressed_error)
        
        # 熔断防呆
        normalized_error = re.sub(r'\.py:\d+', '.py', compressed_error)
        current_error_hash = hashlib.md5(normalized_error.encode('utf-8')).hexdigest()
        if current_error_hash == last_error_hash:
            print("🚨 警告：当前报错与上一次完全一致，强制注入惩罚指令。")
            compressed_error = f"你上一次的修复完全无效！请彻底推翻你之前的思路，仔细检查。\n报错：\n{compressed_error}"
        last_error_hash = current_error_hash

        # Fixer: 修复主逻辑 (带上上次的代码)
        print("🛠️ 唤醒 Fixer 修复主逻辑...")
        fix_code_prompt = f"报错信息：\n{compressed_error}\n\n你上一次生成的主逻辑代码是：\n{state.code}\n请修复并返回。"
        fixed_code_out = call_llm(prompts.FIXER_CODER_PROMPT, fix_code_prompt, trace, f"Fixer_Code_Try{attempt}")
        state.code = re.search(r'---CODE---(.*?)---END_CODE---', fixed_code_out, re.DOTALL).group(1).strip()
        print("\n💻 Fixer 生成主代码 [code]:\n" + "="*40)
        print(state.code)
        print("="*40)

        # Fixer: 修复测试 (带上上次的测试)
        print("🛠️ 唤醒 Fixer 修复测试用例...")
        fix_test_prompt = f"报错信息：\n{compressed_error}\n\n你上一次生成的测试用例是：\n{state.test_code}\n请仔细检查是不是测试数据断言写错了，修复并返回。"
        fixed_test_out = call_llm(prompts.FIXER_TESTER_PROMPT, fix_test_prompt, trace, f"Fixer_Test_Try{attempt}")
        state.test_code = re.search(r'---TEST_CODE---(.*?)---END_TEST_CODE---', fixed_test_out, re.DOTALL).group(1).strip()
        print("\n💻 Fixer 生成测试代码 [test code]:\n" + "="*40)
        print(state.test_code)
        print("="*40)

    print("🚨 达到最大重试次数，任务失败。")
    trace.print_report()
    return None, None

if __name__ == "__main__":
    print("=========================================")
    print("🤖 欢迎使用 V3.0 Multi-Agent 终端")
    print("=========================================")
    print("请输入你的后端代码需求（输入完毕后，直接按两次回车执行）：\n")
    
    lines = []
    while True:
        try:
            line = input()
            if line == "" and len(lines) > 0:
                break
            lines.append(line)
        except EOFError:
            break
            
    requirement = "\n".join(lines).strip()
    if not requirement:
        print("❌ 需求不能为空，程序退出。")
        sys.exit(1)
        
    multi_agent_orchestrator(requirement)