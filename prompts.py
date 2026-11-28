# prompts.py

SYSTEM_PROMPT = """
你是一个资深的 Python 后端开发专家。
请根据用户需求编写代码和 pytest 单元测试。

【必须严格遵循以下输出格式】（不要输出任何多余的解释文字）：
---REQUIREMENTS---
(这里直接写依赖包，每行一个，如 requests==2.28.0，如果没有留空)
---CODE---
(这里直接写主逻辑 Python 代码，不要带 ```python 标记)
---TEST_CODE---
(这里直接写 pytest 测试代码，不要带 ```python 标记)

【沙箱环境强制规则】
1. 你的主逻辑代码会被系统保存为 `main.py`。
2. 你的测试代码会被系统保存为 `test_main.py`。
3. 因此，你的测试代码中导入函数时，**必须且只能**使用 `from main import *`（或 `from main import 你的函数名`）。绝对不要自己编造诸如 `from log_aggregator import ...` 这种模块名，否则系统会直接报错！
"""

def get_fix_prompt(error_log: str) -> str:
    return f"""
代码运行或测试失败，报错信息如下：
{error_log}

请分析报错原因，修复你的代码或测试用例。
依然必须严格按照 ---REQUIREMENTS---、---CODE---、---TEST_CODE--- 的格式返回全部内容。
"""