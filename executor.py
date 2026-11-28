# executor.py
import subprocess
import tempfile
import os
import sys

def run_test(code_str: str, test_str: str) -> tuple[bool, str]:
    """
    在一个临时目录中执行代码和测试，返回 (是否成功, 报错信息/日志)
    """
    # 创建临时目录，退出 with 块时自动删除（V1.0 简易沙箱）
    with tempfile.TemporaryDirectory() as tmpdir:
        main_file = os.path.join(tmpdir, "main.py")
        test_file = os.path.join(tmpdir, "test_main.py")
        
        # 写入文件
        with open(main_file, "w", encoding="utf-8") as f:
            f.write(code_str)
            
        with open(test_file, "w", encoding="utf-8") as f:
            # 强行注入 import，防止大模型忘记写
            f.write("from main import *\n\n" + test_str)
            
        try:
            # 使用 sys.executable -m pytest 确保使用当前环境的 pytest
            # timeout=5 强制限制执行时间为 5 秒，防止大模型写出死循环搞死宿主机
            result = subprocess.run(
                [sys.executable, "-m", "pytest", test_file, "-v"],
                capture_output=True,
                text=True,
                timeout=5,
                cwd=tmpdir
            )
            
            if result.returncode == 0:
                return True, result.stdout
            else:
                # 返回标准输出和错误输出，供大模型分析
                error_msg = f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
                return False, error_msg
                
        except subprocess.TimeoutExpired:
            return False, "执行超时：代码可能存在死循环，请检查 while/for 逻辑。"
        except Exception as e:
            return False, f"执行器发生未知异常: {str(e)}"
