# benchmark.py
import json
import time
from celery import group
from tasks import run_agent_task
from celery.exceptions import TimeoutError

def run_benchmark():
    with open("tasks.json", "r", encoding="utf-8") as f:
        tasks = json.load(f)
        
    print(f"🚀 开始执行基准测试，共 {len(tasks)} 个任务...")
    
    job = group(run_agent_task.s(t["req"]) for t in tasks)
    result = job.apply_async()
    
    # 🌟 1. 实时进度轮询（防止干等）
    print("⏳ 正在等待所有任务执行完毕...")
    start_time = time.time()
    
    # 给一个超长的总超时时间（比如 30 分钟）
    overall_timeout = 1800 
    
    while not result.ready():
        if time.time() - start_time > overall_timeout:
            print("⚠️ 等待超时，强制退出...")
            break
            
        # 获取当前已完成的子任务数
        completed = result.completed_count()
        print(f"   -> 进度: {completed}/{len(tasks)} 已完成...")
        time.sleep(10)  # 每 10 秒刷新一次

    print("\n🏁 任务执行阶段结束，开始收集结果...")
    
    success_count = 0
    failed_count = 0
    
    print("\n" + "="*40)
    print("📊 基准测试结果汇总")
    print("="*40)
    
    # 🌟 2. 逐个获取结果，用 try-except 保护，避免单个任务崩溃导致整体断裂
    for idx, task_res in enumerate(result.results):
        task_id = tasks[idx]["id"]
        try:
            res = task_res.get(timeout=5)
            status = res.get("status")
            if status == "SUCCESS":
                success_count += 1
                print(f"✅ [{task_id}] 成功")
            else:
                failed_count += 1
                print(f"❌ [{task_id}] 业务失败: {res.get('error')}")
        except Exception as e:
            failed_count += 1
            print(f"💥 [{task_id}] 发生严重异常 (Worker 崩溃/超时): {str(e)}")
            
    print("-" * 40)
    total = len(tasks)
    print(f"成功率: {success_count}/{total} ({(success_count/total)*100:.1f}%)")
    print(f"失败/异常: {failed_count}/{total}")

if __name__ == "__main__":
    run_benchmark()