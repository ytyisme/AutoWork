"""启动本机调度台，或做一次不触网、不调用真实 CLI 的自检。"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

from autowork.config import DEFAULT_PORT
from autowork.security import loopback_host
from autowork.server import build_server, shutdown_server
from autowork.store import Store
from autowork.supervisor import Supervisor


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoWork 本机 CLI 调度台")
    parser.add_argument("--host", default=os.environ.get("AUTOWORK_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AUTOWORK_PORT", DEFAULT_PORT)))
    parser.add_argument("--data-dir", default=os.environ.get("AUTOWORK_HOME", ""))
    parser.add_argument("--self-check", action="store_true", help="只用夹具跑一条成功任务")
    args = parser.parse_args(argv)
    try:
        loopback_host(args.host)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.self_check:
        return self_check()
    data_dir = Path(args.data_dir) if args.data_dir else Path.home() / ".autowork"
    httpd, store, supervisor, token = build_server(data_dir, args.port, args.host)
    port = httpd.bind_port
    print(f"AutoWork 监听 {httpd.bind_host}:{port}", flush=True)
    print("管理页只在本机打开。它带有会话令牌，不要转发：", flush=True)
    print(f"http://127.0.0.1:{port}/?token={token}", flush=True)
    if httpd.bind_host == "0.0.0.0":
        for ip in _lan_ipv4():
            print(f"手机打开 http://{ip}:{port}/agent", flush=True)
    if supervisor.recovered:
        print(f"有 {supervisor.recovered} 条上次未结束的任务已标为已中断，没有接管它们的进程。", flush=True)
    server_thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.2), name="autowork-http", daemon=True)
    server_thread.start()
    try:
        while server_thread.is_alive():
            server_thread.join(timeout=0.2)
    except KeyboardInterrupt:
        print("\n正在停止 AutoWork 自己启动的进程。")
    finally:
        shutdown_server(httpd, supervisor, store, server_thread)
    return 0


def _lan_ipv4() -> list[str]:
    found: list[str] = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        infos = []
    for info in infos:
        ip = info[4][0]
        if ip not in found and _phone_ipv4(ip):
            found.append(ip)
    if found:
        return found
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            ip = probe.getsockname()[0]
        finally:
            probe.close()
        if _phone_ipv4(ip):
            found.append(ip)
    except OSError:
        pass
    return found


def _phone_ipv4(ip: str) -> bool:
    parts = ip.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return False
    a, b, c, d = (int(part) for part in parts)
    if not all(0 <= part <= 255 for part in (a, b, c, d)):
        return False
    if a == 127 or (a == 169 and b == 254):
        return False
    if a == 198 and b in {18, 19}:
        return False
    return True


def self_check() -> int:
    with tempfile.TemporaryDirectory(prefix="autowork-self-") as tmp:
        store = Store(Path(tmp))
        supervisor = Supervisor(store)
        supervisor.start()
        from autowork.server import _decide, _materialize
        from autowork.intake import clean_task

        spec = clean_task(
            {
                "title": "自检",
                "prompt": "夹具成功",
                "kind": "问答",
                "complexity": "低",
                "provider": "fixture",
                "fixture_mode": "success",
                "timeout_sec": 15,
            },
            store.settings(),
            store.data_dir,
        )
        task = store.insert_task(_materialize(spec, _decide(store, spec)))
        supervisor.wake()
        deadline = time.time() + 15
        current = task
        while time.time() < deadline:
            current = store.get_task(task["id"])
            if current and current["status"] not in {"queued", "running"}:
                break
            time.sleep(0.05)
        supervisor.stop()
        store.close()
        if not current or current["status"] != "succeeded" or not current["mock"]:
            print("自检失败", file=sys.stderr)
            return 1
    print(f"自检通过。平台 {sys.platform}。这次只运行了夹具，没有调用真实 CLI。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
