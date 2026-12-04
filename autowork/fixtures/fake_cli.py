#!/usr/bin/env python3
"""AutoWork 夹具。

只打印、睡眠或派生同样无害的睡眠进程。不执行提示词，不访问网络，
也不读取任何凭据。界面上必须把它标成夹具。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


BANNER = "【夹具】不是账户数据，也没有调用真实 CLI"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--prompt", default="")
    parser.add_argument("--ready", default="")
    parser.add_argument("--release", default="")
    parser.add_argument("--seconds", type=float, default=30)
    args = parser.parse_args(argv)
    print(BANNER, flush=True)
    mode = args.mode
    if mode == "success":
        print("ok", flush=True)
        return 0
    if mode == "fail":
        sys.stderr.write("fixture forced failure\n")
        return 3
    if mode == "stream":
        for index in range(4):
            print(json.dumps({"type": "text", "data": f"流式中文 {index}"}, ensure_ascii=False), flush=True)
            time.sleep(0.02)
        print(json.dumps({"type": "result", "status": "SUCCESS", "response": "夹具完成"}, ensure_ascii=False), flush=True)
        return 0
    if mode == "unicode":
        print("CWD=" + os.getcwd(), flush=True)
        print("PROMPT=" + args.prompt, flush=True)
        print("ARGV=" + json.dumps(sys.argv, ensure_ascii=False), flush=True)
        print("咖啡 café 🧪", flush=True)
        return 0
    if mode == "approval":
        sys.stderr.write("approval required: tool wants to run a command\n")
        return 2
    if mode == "auth":
        sys.stderr.write("Error: authentication required. Run the CLI to log in.\n")
        return 1
    if mode == "sleep":
        time.sleep(args.seconds)
        return 0
    if mode == "hold":
        return _hold(args.ready, args.release, args.seconds)
    if mode == "grandchild":
        return _grandchild(args.ready, args.seconds)
    if mode == "child":
        return _child(args.ready, args.seconds)
    sys.stderr.write("unknown fixture mode\n")
    return 2


def _hold(ready: str, release: str, seconds: float) -> int:
    if ready:
        Path(ready).write_text(str(os.getpid()), encoding="utf-8")
    deadline = time.time() + seconds
    while time.time() < deadline:
        if release and Path(release).exists():
            return 0
        time.sleep(0.05)
    return 0


def _grandchild(ready: str, seconds: float) -> int:
    marker = ready + ".child"
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--mode", "child", "--ready", marker, "--seconds", str(seconds)],
        shell=False,
    )
    deadline = time.time() + 5
    while time.time() < deadline and not Path(marker).exists():
        time.sleep(0.02)
    nested = Path(marker).read_text(encoding="utf-8") if Path(marker).exists() else ""
    if ready:
        Path(ready).write_text(f"{os.getpid()}\n{nested}", encoding="utf-8")
    try:
        child.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        child.kill()
    return 0


def _child(ready: str, seconds: float) -> int:
    grand = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--mode", "sleep", "--seconds", str(seconds)],
        shell=False,
    )
    if ready:
        Path(ready).write_text(f"{os.getpid()}\n{grand.pid}\n", encoding="utf-8")
    time.sleep(seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
