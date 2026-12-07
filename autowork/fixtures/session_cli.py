"""会话集成夹具。仅记录 argv 并输出结构化事件，不执行提示词或访问网络。"""
from __future__ import annotations
import json
import sys
import time
import uuid
from pathlib import Path


def main():
    args = sys.argv[1:]
    provider = args[args.index("--provider") + 1]
    resume = ""
    if "--resume" in args:
        resume = args[args.index("--resume") + 1]
    elif "--conversation" in args:
        resume = args[args.index("--conversation") + 1]
    elif "resume" in args:
        # codex 的固定参数后才是原生 ID。
        index = args.index("--")
        resume = args[index - 1]
    prompt = args[args.index("--") + 1] if "--" in args else args[args.index("-p") + 1]
    with Path("session-calls.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"provider": provider, "resume": resume, "prompt": prompt}) + "\n")
    native = resume or str(uuid.uuid4())
    if provider == "codex":
        event = {"type": "thread.started", "thread_id": native}
    elif provider in {"claude", "cursor"}:
        event = {"type": "system", "subtype": "init", "session_id": native}
    elif provider == "agy":
        event = {"event": "init", "conversation_id": native}
    else:
        event = {"type": "init", "session_id": native}
    print(json.dumps(event), flush=True)
    if "[hold]" in prompt:
        while not Path("session-release").exists():
            time.sleep(.02)
    if "[fail]" in prompt:
        print("fixture forced failure", file=sys.stderr, flush=True)
        return 3
    print(json.dumps({"type": "result", "result": "夹具确认完成：" + prompt[-160:], "usage": {"input_tokens": 25, "output_tokens": 8, "cached_input_tokens": 4 if resume else 0}}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
