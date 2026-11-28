# Dockerfile
FROM python:3.10-slim

# 设置工作目录
WORKDIR /workspace

# 预装测试工具（这里以 pytest 为例，真实场景还可以加 ruff, mypy 等）
RUN pip install --no-cache-dir pytest

# 创建一个供非 root 用户使用的目录，并赋予权限
RUN mkdir -p /workspace && chown -R nobody:nogroup /workspace

# 默认切换到 nobody 用户，确保安全
USER nobody
