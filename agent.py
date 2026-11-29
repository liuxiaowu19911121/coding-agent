# agent.py
import os
import re
import sys
import hashlib
import uuid
from tracer import Trace, Span
from openai import OpenAI
from dotenv import load_dotenv

from prompts import SYSTEM_PROMPT, get_fix_prompt
from executor import run_test

load_dotenv()
client = OpenAI(
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com/v1"
)

def parse_llm_output(text: str) -> dict:
    """
    🌟 架构升级：使用正则分割自定义标签，彻底解决 JSON 转义崩溃问题。
    """
    result = {
        "requirements": [],
        "code": "",
        "test_code": ""
    }
    
    # 1. 提取 Requirements
    req_match = re.search(r'---REQUIREMENTS---(.*?)---CODE---', text, re.DOTALL)
    if req_match:
        req_str = req_match.group(1).strip()
        if req_str:
            # 按行切分，过滤空行和可能的 Markdown 标记
            result["requirements"] = [line.strip() for line in req_str.split('\n') if line.strip() and not line.startswith('```')]
            
    # 2. 提取 Code
    code_match = re.search(r'---CODE---(.*?)---TEST_CODE---', text, re.DOTALL)
    if code_match:
        code_content = code_match.group(1).strip()
        # 清理可能存在的 Markdown 代码块标记
        code_content = re.sub(r'^```(?:python)?\n', '', code_content)
        code_content = re.sub(r'\n```$', '', code_content)
        result["code"] = code_content.strip()
        
    # 3. 提取 Test Code
    test_match = re.search(r'---TEST_CODE---(.*)', text, re.DOTALL)
    if test_match:
        test_content = test_match.group(1).strip()
        test_content = re.sub(r'^```(?:python)?\n', '', test_content)
        test_content = re.sub(r'\n```$', '', test_content)
        result["test_code"] = test_content.strip()
        
    if not result["code"] or not result["test_code"]:
        raise ValueError(f"大模型输出格式不完整，缺少 Code 或 Test_Code。原文前200字：{text[:200]}")
        
    return result

def extract_error_trace(error_log: str, max_chars: int = 3000) -> str:
    """
    🌟 工业级日志过滤：精准提取核心报错，并进行上下文压缩。
    """
    if not error_log:
        return "未知错误：执行无输出。"
        
    lines = error_log.split('\n')
    critical_lines = []
    
    # 记录是否刚刚提取过一行，用来做简单的去重和上下文抓取
    last_extracted_idx = -1 
    
    for i, line in enumerate(lines):
        # 规则 1：pytest 专属报错行（通常以 "E " 开头，或者包含 AssertionError 等）
        # 规则 2：标准的 Python 异常堆栈
        # 规则 3：捕捉执行失败的关键字
        if (line.strip().startswith("E ") or 
            "Traceback (most recent call last)" in line or 
            re.search(r'(Error|Exception|Failed):', line)):
            
            # 抓取报错行的前 2 行作为上下文（通常是大模型写的具体代码）
            start_idx = max(0, i - 2)
            
            if start_idx > last_extracted_idx:
                critical_lines.extend(lines[start_idx:i+1])
            elif start_idx == last_extracted_idx:
                # 避免重复提取 start_idx 所在行
                critical_lines.extend(lines[start_idx + 1:i+1])
            else:
                critical_lines.append(line)
            last_extracted_idx = i  # 统一在最后更新状态，极其正确！

    # 如果啥也没匹配到（比如容器 OOM 直接被杀，没有报错文本），降级为截取最后 15 行
    if not critical_lines:
        critical_lines = lines[-15:]
        
    result = '\n'.join(critical_lines)
    
    # 最终防线：如果提取出来的文本还是太长（比如报错死循环刷屏），按字符数硬截断
    if len(result) > max_chars:
        result = result[:max_chars] + f"\n... [日志过长，已截断至 {max_chars} 字符] ..."
        
    return result

def coding_agent(user_requirement: str, max_retries: int = 4):
    trace = Trace(task_id=str(uuid.uuid4())[:8])
    print(f"\n🎯 任务需求: {user_requirement}\n")
    
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_requirement}
    ]
    
    last_error_hash = None # 🌟 引入报错指纹记录，防死循环
    
    for attempt in range(1, max_retries + 1):
        print(f"--- 🔄 尝试第 {attempt} 次生成 ---")

        # 🌟 记录 LLM 耗时
        llm_span = Span(f"LLM_Generation_Try{attempt}")
        
        try:
            with llm_span:
                response = client.chat.completions.create(
                    model="deepseek-coder",
                    messages=messages,
                    temperature=0.1,
                    max_tokens=4096 # 🌟 防止长代码被截断
                )

            # 🌟 记录 Token 消耗
            usage = response.usage
            trace.record_tokens(usage.prompt_tokens, usage.completion_tokens)
            llm_span.set_attribute("tokens", f"in:{usage.prompt_tokens}, out:{usage.completion_tokens}")
            trace.add_span(llm_span)
            
            raw_content = response.choices[0].message.content
            
            try:
                # 🌟 调用新的正则解析器
                parsed_data = parse_llm_output(raw_content)
                code = parsed_data["code"]
                test_code = parsed_data["test_code"]
                requirements = parsed_data["requirements"]
            except Exception as parse_err:
                # 格式解析失败的专属容错
                print(f"⚠️ 解析失败: {parse_err}")
                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_requirement},
                    {"role": "assistant", "content": raw_content},
                    {"role": "user", "content": "你上一次的输出格式严重错误！请严格使用 ---REQUIREMENTS---, ---CODE---, ---TEST_CODE--- 标签包裹你的输出，不要有任何多余的废话！"}
                ]
                continue # 直接进入下一轮重试
            
            print("\n💻 生成主逻辑代码 [code]:\n" + "="*40)
            print(code)
            print("="*40)
            
            print("\n⚙️ 正在沙箱中执行 pytest 测试...")
            # 🌟 记录沙箱执行耗时
            sandbox_span = Span(f"Sandbox_Execution_Try{attempt}")
            with sandbox_span:
                success, log = run_test(code, test_code, requirements)
            
            sandbox_span.set_attribute("success", success)
            trace.add_span(sandbox_span)
            
            if success:
                print("✅ 测试通过！Agent 任务完成。\n")
                trace.print_report()  # 🌟 打印最终报告
                return code, test_code
            else:
                print("❌ 执行失败，捕获到以下报错：")
                compressed_error = extract_error_trace(log)
                print(compressed_error + "\n")
                
                # 🌟 架构级清洗：去除报错文本中的行号（如 .py:5:），防止因为空行变动导致指纹失效
                # 例如把 test_main.py:5 替换成 test_main.py
                normalized_error = re.sub(r'\.py:\d+', '.py', compressed_error)
                
                # 使用清洗后的文本计算哈希
                current_error_hash = hashlib.md5(normalized_error.encode('utf-8')).hexdigest()
                
                if current_error_hash == last_error_hash:
                    print("🚨 警告：当前报错与上一次完全一致，模型陷入死循环！强制注入惩罚指令。")
                    fix_prompt = f"你上一次的修复完全没有生效，报错和上次一模一样！请彻底推翻你之前的思路，仔细检查主逻辑和测试数据的匹配度。\n报错：\n{compressed_error}"
                else:
                    fix_prompt = get_fix_prompt(compressed_error)
                
                last_error_hash = current_error_hash
                
                # 滑动窗口压缩上下文
                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_requirement},
                    {"role": "assistant", "content": raw_content},
                    {"role": "user", "content": fix_prompt}
                ]
                
        except Exception as e:
            print(f"⚠️ API 请求发生严重异常: {e}")
            if attempt == max_retries:
                trace.print_report()
                return None, None
            
    print(f"\n🚨 达到最大重试次数 ({max_retries})，Agent 任务失败。\n")
    trace.print_report()
    return None, None

if __name__ == "__main__":
    print("=========================================")
    print("🤖 欢迎使用 V1.0 Coding Agent 终端")
    print("=========================================")
    
    print("请输入你的后端代码需求。")
    print("💡 提示：可以输入多行，输入完毕后，【直接按两次回车】(产生一个空行) 即可开始执行。\n")
    
    lines = []
    while True:
        try:
            line = input()
            # 如果用户直接按了回车（输入为空），且之前已经输入过内容，则结束输入
            if line == "" and len(lines) > 0:
                break
            lines.append(line)
        except EOFError:
            # 兼容部分终端的 EOF
            break
            
    requirement = "\n".join(lines).strip()
    
    if not requirement:
        print("❌ 需求不能为空，程序退出。")
        sys.exit(1)
        
    # 运行 Agent
    coding_agent(requirement)