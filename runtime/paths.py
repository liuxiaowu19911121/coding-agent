# runtime/path.py
import os

HOST_WORKSPACES_ROOT = os.path.expanduser("~/.coding_agent_cache/workspaces")

TRACES_DIR = os.path.join(os.path.expanduser("~/.coding_agent_cache"), "traces")
os.makedirs(TRACES_DIR, exist_ok=True)