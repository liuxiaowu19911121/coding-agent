# tracer.py
import time
import json
from datetime import datetime

class Span:
    def __init__(self, name):
        self.name = name
        self.start_time = None
        self.end_time = None
        self.duration_ms = 0
        self.attributes = {}
        self.children = []

    def __enter__(self):
        self.start_time = time.time()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.end_time = time.time()
        self.duration_ms = int((self.end_time - self.start_time) * 1000)

    def set_attribute(self, key, value):
        self.attributes[key] = value

class Trace:
    def __init__(self, task_id):
        self.task_id = task_id
        self.start_time = time.time()
        self.spans = []
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0

    def add_span(self, span):
        self.spans.append(span)

    def record_tokens(self, prompt_tokens, completion_tokens):
        self.total_prompt_tokens += prompt_tokens
        self.total_completion_tokens += completion_tokens

    def print_report(self):
        """打印一份漂亮的最终执行报告"""
        total_duration = int((time.time() - self.start_time) * 1000)
        
        print("\n" + "="*20 + " 📊 Agent 任务执行报告 " + "="*20)
        print(f"🆔 任务 ID: {self.task_id}")
        print(f"⏱️ 总耗时: {total_duration} ms")
        
        # 统计 API 成本 (这里假设 DeepSeek 的价格，具体按实际算)
        print(f"🪙 Token 消耗: 输入 {self.total_prompt_tokens} / 输出 {self.total_completion_tokens}")
        print(f"💰 预估成本: ${(self.total_prompt_tokens * 0.0014 + self.total_completion_tokens * 0.0028) / 1000:.6f}")
        
        print("-" * 60)
        print("🔍 各阶段耗时明细 (Span):")
        for span in self.spans:
            print(f"  ├─ {span.name.ljust(20)} : {str(span.duration_ms).rjust(5)} ms | {json.dumps(span.attributes, ensure_ascii=False)}")
        print("="*64 + "\n")