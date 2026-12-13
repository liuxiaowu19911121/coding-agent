# agent.py
import sys
import time
import redis
import json
from tasks import run_agent_task

# 连接与 Worker 相同的 Redis（用于读取 Checkpoint 进度）
redis_client = redis.Redis(host='localhost', port=6379, db=1, decode_responses=True)

if __name__ == "__main__":
    print("=========================================")
    print("🤖 欢迎使用 V4.0 Agent 终端")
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
        
    print("\n📤 正在将任务推送到 Redis 队列...")
    task = run_agent_task.delay(requirement)
    print(f"✅ 任务已提交！任务 ID: {task.id}")
    print("⏳ 等待 Worker 处理中（实时查询状态）...\n")
    
    last_phase = ""
    # 轮询查询结果
    while not task.ready():
        task_status = task.status
        
        # 🌟 核心升级：实时读取 Redis 里的 Agent 快照
        cached_state = redis_client.get(f"agent_state:{task.id}")
        agent_phase = "等待分配 Worker..."
        attempt_info = ""
        
        if cached_state:
            state_data = json.loads(cached_state)
            agent_phase = state_data.get("phase", "未知")
            attempt = state_data.get("attempt", 1)
            if agent_phase == "FIXING":
                attempt_info = f" (第 {attempt} 次修复)"
            elif agent_phase == "EVALUATING":
                attempt_info = f" (第 {attempt} 次测试)"
            elif agent_phase == "REVIEWING":
                attempt_info = " (代码审查中)"
        
        # 打印进度（只在状态变化时打印，避免刷屏）
        current_display = f"Celery: {task_status} | 🧠 内部阶段: {agent_phase}{attempt_info}"
        if current_display != last_phase:
            print(f"[{time.strftime('%H:%M:%S')}] {current_display}")
            last_phase = current_display
            
        time.sleep(2)
        
    try:
        result = task.get()
        print(f"\n🏁 任务执行完毕！")
        print(f"最终结果状态: {result.get('status')}")
        
        if result.get('status') == "SUCCESS":
            print("\n✅ 成功生成代码！\n")
            files = result.get('files', {})
            if files:
                for filepath, content in files.items():
                    print(f"📄 文件: {filepath}")
                    print("=" * 40)
                    print(content)
                    print("=" * 40)
            else:
                print("⚠️ 任务成功，但未返回任何文件内容。")
        else:
            print(f"❌ 失败原因: {result.get('error')}")
                
    except Exception as e:
        print(f"\n❌ Worker 执行发生异常: {e}")