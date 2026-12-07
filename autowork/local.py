"""管理端显式本地操作。固定 argv，不接受 Shell、任意命令或 AI 分派。"""
from __future__ import annotations
import subprocess
import sys
from pathlib import Path
from autowork.events import redact


def execute(operation: str, project: str) -> dict:
    path = Path(project)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("请选择已存在的项目绝对目录")
    path = path.resolve()
    if operation == "git-status":
        argv = ["git", "status", "--short"]
    elif operation == "files":
        argv = ["git", "ls-files"]
    elif operation == "tests" and path == Path(__file__).resolve().parent.parent:
        argv = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]
    else:
        raise ValueError("操作未列入白名单；测试仅支持当前 AutoWork 项目的既有 unittest 入口")
    try:
        result = subprocess.run(argv, cwd=path, capture_output=True, timeout=180, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise ValueError("本地操作超时，请检查本机进程；没有自动重跑") from exc
    return {"operation": operation, "argv": argv, "exit_code": result.returncode, "output": redact(result.stdout + result.stderr, 12000), "ai_calls": 0}
