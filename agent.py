# agent.py
import sys
import time
from tasks import run_agent_task # 引入 Celery 任务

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
        
    print("\n📤 正在将任务推送到 Redis 队列...")
    # 核心改造：异步调用 delay()，立刻返回一个 AsyncResult
    task = run_agent_task.delay(requirement)
    print(f"✅ 任务已提交！任务 ID: {task.id}")
    print("⏳ 等待 Worker 处理中（实时查询状态）...")
    
    # 轮询查询结果（大厂中通常用 Webhook 回调或 WebSocket 推送）
    while not task.ready():
        time.sleep(2)
        print(f"task id: {task.id}, ⏱️ 任务状态: {task.status} ...")
        
    try:
        result = task.get()
        print(f"\n🏁 任务执行完毕！")
        print(f"最终结果状态: {result.get('status')}")
        
        if result.get('status') == "SUCCESS":
            print("\n✅ 成功生成代码！\n")
            
            # 🌟 核心修复：支持打印多文件
            files = result.get('files', {})
            if files:
                for filepath, content in files.items():
                    print(f"📄 文件: {filepath}")
                    print("=" * 40)
                    print(content)
                    print("=" * 40)
            else:
                print("⚠️ 任务成功，但未返回任何文件内容。")
                
    except Exception as e:
        print(f"\n❌ Worker 执行发生异常: {e}")