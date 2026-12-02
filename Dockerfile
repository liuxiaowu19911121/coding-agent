# Dockerfile
FROM python:3.10-slim

WORKDIR /workspace

# 1. 升级 pip 到最新版，避免索引缓存问题
RUN pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple/

# 2. 安装工具时指定清华镜像源
RUN pip install --no-cache-dir pytest pytest-cov ruff mypy \
    -i https://pypi.tuna.tsinghua.edu.cn/simple/

RUN mkdir -p /workspace && chown -R nobody:nogroup /workspace

USER nobody