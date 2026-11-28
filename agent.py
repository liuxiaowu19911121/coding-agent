# agent.py
import os
import json
import re
import sys
from openai import OpenAI
from dotenv import load_dotenv

from prompts import SYSTEM_PROMPT, get_fix_prompt
from executor import run_test

# 加载环境变量
load_dotenv()

# 初始化客户端 (使用 DeepSeek)
client = OpenAI(
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com/v1"
)

def extract_json(text: str) -> dict:
    """从大模型的输出中提取 JSON。"""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r'```(?:json)?(.*?)```', text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1).strip())
            except json.JSONDecodeError:
                pass
        raise ValueError("无法从模型输出中解析出合法的 JSON")

def coding_agent(user_requirement: str, max_retries: int = 3):
    print(f"\n🎯 任务需求: {user_requirement}\n")
    
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_requirement}
    ]
    
    for attempt in range(1, max_retries + 1):
        print(f"--- 🔄 尝试第 {attempt} 次生成 ---")
        
        try:
            # 1. 请求大模型
            response = client.chat.completions.create(
                model="deepseek-coder",
                messages=messages,
                temperature=0.1,
                response_format={"type": "json_object"}
            )
            
            raw_content = response.choices[0].message.content
            messages.append({"role": "assistant", "content": raw_content})
            
            # 2. 解析代码
            parsed_data = extract_json(raw_content)
            code = parsed_data.get("code", "")
            test_code = parsed_data.get("test_code", "")
            requirements = parsed_data.get("requirements", []) # 🌟 新增解析依赖
            
            print("\n📦 所需依赖:", requirements)
            # ... 打印 code 和 test_code ...
            print("\n💻 生成主逻辑代码 [code]:\n" + "="*40)
            print(code)
            print("="*40)

            print("\n🧪 生成单元测试代码 [test_code]:\n" + "-"*40)
            print(test_code)
            print("-"*40)

            # 3. 执行测试 (传入 requirements)
            print("\n⚙️ 正在沙箱中执行 pytest 测试...")
            success, log = run_test(code, test_code, requirements) # 🌟 传入依赖
            
            if success:
                print("✅ 测试通过！Agent 任务完成。\n")
                return code, test_code
            else:
                print("❌ 执行失败，捕获到以下报错：")
                print(log[:800] + "\n...(日志截断)" if len(log) > 800 else log)
                
                # 4. 将报错塞回上下文，准备自愈
                fix_prompt = get_fix_prompt(log)
                messages.append({"role": "user", "content": fix_prompt})
                
        except Exception as e:
            print(f"⚠️ API 请求或解析发生异常: {e}")
            messages.append({"role": "user", "content": f"系统发生异常：{str(e)}。请重新输出正确的 JSON。"})
            
    print(f"\n🚨 达到最大重试次数 ({max_retries})，Agent 任务失败。\n")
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
