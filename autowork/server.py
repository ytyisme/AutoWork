"""本机界面。可绑定 127.0.0.1 或 0.0.0.0，没有通配 CORS。"""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from autowork import __version__
from autowork.adapters import default_work_dir
from autowork.discover import discover_all
from autowork.intake import apply_settings, clean_task
from autowork.probes import ProbeBusy, quota_view, run_probe, run_safe_samples, tool_status
from autowork.routing import route, validate_profiles
from autowork.security import cookie_value, host_allowed, loopback_host, origin_allowed, same
from autowork.store import Store, StoreClosed
from autowork.supervisor import Supervisor

WEB_ROOT = Path(__file__).resolve().parent.parent / "web"
LOCKED = """<!DOCTYPE html>
<html lang="zh-CN">
<meta charset="utf-8">
<title>AutoWork</title>
<body>
<p>AutoWork 只在这台电脑的回环地址上提供页面。</p>
<p>请使用启动时打印的完整链接打开。不要把那个链接发给别人。</p>
</body>
</html>
""".encode("utf-8")


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, server_address, request_handler_class):
        super().__init__(server_address, request_handler_class)
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        self._handlers_idle = threading.Event()
        self._handlers_idle.set()
        self.stopping = threading.Event()
        self.safe_samples = run_safe_samples

    def process_request_thread(self, request, client_address) -> None:
        with self._inflight_lock:
            self._inflight += 1
            self._handlers_idle.clear()
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._inflight_lock:
                self._inflight -= 1
                if self._inflight <= 0:
                    self._inflight = 0
                    self._handlers_idle.set()

    def wait_for_handlers(self, timeout: float) -> bool:
        return self._handlers_idle.wait(timeout)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "AutoWork"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:
        text = fmt % args
        text = re.sub(r"token=[^&\s]+", "token=[已隐藏]", text)
        host = self.headers.get("Host", "")
        sys.stderr.write("[AutoWork] %s host=%s\n" % (text, host))

    def do_GET(self) -> None:
        self._handle(False)

    def do_PUT(self) -> None:
        self._handle(True)

    def do_POST(self) -> None:
        self._handle(True)

    def do_OPTIONS(self) -> None:
        if not self._host_ok():
            return
        self._send(403, {"error": "不提供跨域访问"})

    def _handle(self, mutating: bool) -> None:
        try:
            if not self._host_ok():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path != parsed.path or ".." in path or not path.startswith("/"):
                self._reject(400, {"error": "路径无效"})
                return
            if not mutating and path == "/" and "token" in parse_qs(parsed.query):
                self._bootstrap(parse_qs(parsed.query).get("token", [""])[0])
                return
            if path in {"/agent", "/agent.js", "/agent.css", "/agent-bg.png"} or path.startswith("/api/agent"):
                if mutating and not origin_allowed(self.headers.get("Origin"), self.headers.get("Referer"), self.server.bind_port):
                    self._reject(403, {"error": "Origin 不被接受"})
                    return
                self._dispatch_agent(path, mutating)
                return
            if mutating:
                if not origin_allowed(self.headers.get("Origin"), self.headers.get("Referer"), self.server.bind_port):
                    self._reject(403, {"error": "Origin 不被接受"})
                    return
                if not self._api_token_ok():
                    self._reject(403, {"error": "会话无效"})
                    return
                self._dispatch_write(path)
                return
            if path.startswith("/api/"):
                if not self._api_token_ok():
                    self._send(403, {"error": "会话无效"})
                    return
                self._dispatch_read(path, parsed.query)
                return
            if not self._cookie_ok():
                self._send(401, body=LOCKED, content_type="text/html; charset=utf-8")
                return
            self._static(path)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError):
            return
        except StoreClosed:
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) in {10053, 10054}:
                return
            raise
        except Exception as exc:
            try:
                self._send(500, {"error": f"内部错误：{exc}"})
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError, OSError):
                return

    def _dispatch_read(self, path: str, query: str) -> None:
        store: Store = self.server.store
        if path == "/api/sessions":
            from autowork.sessions import list_sessions
            self._send(200, {"sessions": list_sessions(store, "")})
            return
        if path == "/api/memory":
            from autowork.memory import view
            self._send(200, {"memories": view(store, parse_qs(query).get("owner", [""])[0])})
            return
        if path == "/api/overview":
            self._send(200, overview_payload(self.server))
            return
        if path == "/api/tools":
            settings = store.settings()
            self._send(200, {"providers": [tool_status(name, settings, store) for name in ("agy", "grok", "cursor", "codex", "claude", "fixture")]})
            return
        if path == "/api/profiles":
            self._send(200, {"profiles": store.profiles(), "note": "这些分数是本地偏好，不是实时模型榜。"})
            return
        if path == "/api/settings":
            self._send(200, {"settings": store.settings()})
            return
        if path == "/api/rihui/users":
            from autowork.rihui import list_accounts, users_file

            self._send(200, {"users": list_accounts(store), "file": str(users_file(store))})
            return
        if path == "/api/tasks":
            self._send(200, {"tasks": store.list_tasks(200)})
            return
        if path == "/api/jobs":
            from autowork.jobs import list_jobs

            self._send(200, {"jobs": list_jobs(store)})
            return
        if path == "/api/assignment":
            from autowork.jobs import assignment_view

            mode = parse_qs(query).get("mode", ["qa"])[0]
            try:
                self._send(200, assignment_view(store, mode, {key: values[0] for key, values in parse_qs(query).items()}))
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
            return
        task_match = re.fullmatch(r"/api/tasks/([0-9a-fA-F-]{36})(?:/(log|events))?", path)
        if not task_match:
            self._send(404, {"error": "没有这个接口"})
            return
        task_id, leaf = task_match.group(1), task_match.group(2)
        if leaf == "log":
            offset = int(parse_qs(query).get("offset", ["0"])[0] or 0)
            self._send(200, store.read_log(task_id, offset))
            return
        if leaf == "events":
            after = int(parse_qs(query).get("after", ["0"])[0] or 0)
            self._send(200, {"events": store.list_events(task_id, after)})
            return
        task = store.get_task(task_id)
        if not task:
            self._send(404, {"error": "没有这条任务"})
            return
        self._send(200, {"task": task})

    def _dispatch_write(self, path: str) -> None:
        body = self._read_json()
        if body is None:
            return
        store: Store = self.server.store
        try:
            if path == "/api/sessions":
                from autowork.sessions import create
                self._send(201, {"session": create(store, "", str(body.get("project") or ""), str(body.get("title") or "新会话"))})
                return
            if path == "/api/sessions/clear":
                from autowork.sessions import clear
                self._send(200, {"session": clear(store, str(body.get("session_id") or ""), "")})
                return
            if path == "/api/memory":
                from autowork.memory import edit
                self._send(200, {"text": edit(store, str(body.get("owner") or ""), str(body.get("scope") or ""), str(body.get("identity") or ""), str(body.get("text") or ""))})
                return
            if path == "/api/local":
                from autowork.local import execute
                self._send(200, execute(str(body.get("operation") or ""), str(body.get("project") or "")))
                return
            if path == "/api/assignment":
                from autowork.jobs import assignment_view
                self._send(200, assignment_view(store, str(body.get("mode") or "qa"), body))
                return
            if path == "/api/tasks/preview":
                spec = clean_task(body, store.settings(), store.data_dir)
                self._send(200, {"routing": _decide(store, spec)})
                return
            if path == "/api/jobs":
                from autowork.jobs import create_job

                job = create_job(store, body)
                self.server.supervisor.wake()
                self._send(201, {"job": job})
                return
            if path == "/api/jobs/handoff":
                from autowork.jobs import handoff_job
                job = handoff_job(store, str(body.get("job_id") or ""), "", str(body.get("provider") or ""))
                self.server.supervisor.wake()
                self._send(200, {"job": job})
                return
            if path == "/api/tasks":
                spec = clean_task(body, store.settings(), store.data_dir)
                decision = _decide(store, spec)
                task = store.insert_task(_materialize(spec, decision))
                self.server.supervisor.wake()
                self._send(201, {"task": task})
                return
            if path == "/api/probe/safe":
                sampler = getattr(self.server, "safe_samples", run_safe_samples)
                self._send(200, sampler(store.settings(), store, stop=self.server.stopping))
                return
            if path == "/api/probe":
                result = run_probe(
                    str(body.get("provider") or ""),
                    str(body.get("kind") or ""),
                    store.settings(),
                    store,
                    confirm_unverified=bool(body.get("confirm_unverified")),
                )
                self._send(200, {"probe": result})
                return
            if path == "/api/profiles":
                profiles = validate_profiles(body.get("profiles"))
                store.save_profiles(profiles)
                self._send(200, {"profiles": profiles})
                return
            if path == "/api/profiles/reset":
                from autowork.config import clone_profiles

                profiles = clone_profiles()
                store.save_profiles(profiles)
                self._send(200, {"profiles": profiles})
                return
            if path == "/api/settings":
                settings = apply_settings(store.settings(), body.get("settings") or {})
                store.save_settings(settings)
                self._send(200, {"settings": settings})
                return
            if path == "/api/rihui/users":
                from autowork.rihui import set_account

                saved = set_account(
                    store,
                    str(body.get("username") or ""),
                    str(body.get("password") or ""),
                    str(body.get("name") or ""),
                )
                self._send(200, {"user": saved, "file": "config/rihui.users.json"})
                return
            job_id = _job_id(path, "/cancel")
            if job_id:
                from autowork.jobs import cancel_job, list_jobs

                running = cancel_job(store, job_id)
                for task_id in running:
                    self.server.supervisor.cancel(task_id)
                job = next((item for item in list_jobs(store) if item["id"] == job_id), None)
                self._send(200, {"job": job})
                return
            task_id = _task_id(path, "/cancel")
            if task_id:
                ok = self.server.supervisor.cancel(task_id)
                task = store.get_task(task_id)
                if not task:
                    self._send(404, {"error": "没有这条任务"})
                    return
                self._send(200, {"ok": ok, "task": task})
                return
            task_id = _task_id(path, "/requeue")
            if task_id:
                self._send(201, {"task": _requeue(store, self.server.supervisor, task_id)})
                return
        except ProbeBusy as exc:
            self._send(409, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
            return
        self._send(404, {"error": "没有这个接口"})

    def _dispatch_agent(self, path: str, mutating: bool) -> None:
        from autowork.jobs import media_file
        from autowork.rihui import ask, login, logout, session_cookie, session_user, thread
        from autowork.security import cookie_value

        if path in {"/agent", "/agent.js", "/agent.css", "/agent-bg.png"}:
            self._static(path)
            return
        store: Store = self.server.store
        token = cookie_value(self.headers.get("Cookie", ""), "rihui_session")
        try:
            if path == "/api/agent/login" and mutating:
                body = self._read_json()
                if body is None:
                    return
                issued = login(store, str(body.get("username") or ""), str(body.get("password") or ""))
                if not issued:
                    self._send(401, {"error": "登录名或密码不正确"})
                    return
                user = session_user(store, issued)
                self._send(200, {"user": user}, extra=[("Set-Cookie", session_cookie(issued))])
                return
            if path == "/api/agent/logout" and mutating:
                logout(store, token)
                self._send(200, {"ok": True}, extra=[("Set-Cookie", session_cookie("", clear=True))])
                return
            user = session_user(store, token)
            if not user.get("username"):
                self._send(401, {"error": "请先登录"})
                return
            if path == "/api/agent/session" and not mutating:
                self._send(200, {"user": user})
                return
            if path == "/api/agent/sessions":
                from autowork.sessions import create, list_sessions
                if mutating:
                    body = self._read_json()
                    if body is not None:
                        self._send(201, {"session": create(store, user["username"], "", str(body.get("title") or "新会话"))})
                else:
                    self._send(200, {"sessions": list_sessions(store, user["username"])})
                return
            if path == "/api/agent/sessions/clear" and mutating:
                from autowork.sessions import clear
                body = self._read_json()
                if body is not None:
                    self._send(200, {"session": clear(store, str(body.get("session_id") or ""), user["username"])})
                return
            if path == "/api/agent/thread" and not mutating:
                self._send(200, {"jobs": thread(store, user["username"]), "user": user})
                return
            if path == "/api/agent/media" and not mutating:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                path_file = media_file(store, user["username"], query.get("job", [""])[0], query.get("name", [""])[0])
                kind = "video/mp4" if path_file.suffix.lower() == ".mp4" else "video/webm" if path_file.suffix.lower() == ".webm" else "image/jpeg" if path_file.suffix.lower() in {".jpg", ".jpeg"} else f"image/{path_file.suffix.lower().lstrip('.')}"
                self._send_file(path_file, kind)
                return
            if path == "/api/agent/ask" and mutating:
                body = self._read_json(12_000_000)
                if body is None:
                    return
                images = body.get("images") or []
                if images and not isinstance(images, list):
                    raise ValueError("图片格式无效")
                job = ask(store, user["username"], str(body.get("prompt") or ""), images, str(body.get("session_id") or ""), str(body.get("provider") or ""))
                self.server.supervisor.wake()
                self._send(201, {"job": job})
                return
            if path in {"/api/agent/cancel", "/api/agent/handoff"} and mutating:
                from autowork.jobs import cancel_job, handoff_job, list_jobs
                body = self._read_json()
                if body is None:
                    return
                job_id = str(body.get("job_id") or "")
                if not any(item["id"] == job_id for item in list_jobs(store, user["username"])):
                    raise ValueError("没有这张工单，或无权访问")
                if path.endswith("handoff"):
                    job = handoff_job(store, job_id, user["username"], str(body.get("provider") or ""))
                    self.server.supervisor.wake()
                    self._send(200, {"job": job})
                else:
                    for task_id in cancel_job(store, job_id):
                        self.server.supervisor.cancel(task_id)
                    self._send(200, {"ok": True})
                return
        except PermissionError as exc:
            self._send(401, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
            return
        self._send(404, {"error": "没有这个接口"})

    def _static(self, path: str) -> None:
        name = "agent.html" if path == "/agent" else ("index.html" if path == "/" else path.lstrip("/"))
        if name not in {"index.html", "app.css", "app.js", "agent.html", "agent.css", "agent.js", "agent-bg.png"}:
            self._send(404, {"error": "没有这个文件"})
            return
        file_path = WEB_ROOT / name
        if not file_path.is_file():
            self._send(500, {"error": "界面文件缺失"})
            return
        data = file_path.read_bytes()
        if name == "index.html":
            data = data.replace(b"__AUTOWORK_TOKEN__", self.server.token.encode("ascii"))
            content_type = "text/html; charset=utf-8"
        elif name.endswith(".html"):
            content_type = "text/html; charset=utf-8"
        elif name.endswith(".css"):
            content_type = "text/css; charset=utf-8"
        elif name.endswith(".png"):
            content_type = "image/png"
        else:
            content_type = "text/javascript; charset=utf-8"
        self._send(200, body=data, content_type=content_type)

    def _bootstrap(self, supplied: str) -> None:
        if not same(supplied, self.server.token):
            self._send(401, body=LOCKED, content_type="text/html; charset=utf-8")
            return
        cookie = f"autowork_session={self.server.token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200"
        self._send(303, body=b"", content_type="text/plain; charset=utf-8", extra=[("Location", "/"), ("Set-Cookie", cookie)])

    def _host_ok(self) -> bool:
        if host_allowed(self.headers.get("Host"), self.server.bind_port):
            return True
        self._reject(421, {"error": "Host 不被接受"})
        return False

    def _cookie_ok(self) -> bool:
        return same(cookie_value(self.headers.get("Cookie", ""), "autowork_session"), self.server.token)

    def _api_token_ok(self) -> bool:
        return self._cookie_ok() and same(self.headers.get("X-AutoWork-Token", ""), self.server.token)

    def _reject(self, code: int, payload: dict) -> None:
        """先读掉正文再拒绝。判断结果不变。

        Windows 在还有未读 POST 正文时关闭连接，客户端会得到 WinError 10053，
        而不是这条 403 或 421。这里不放宽 Origin、Host 或会话检查。
        """
        self._discard_unread_body()
        self._send(code, payload)

    def _discard_unread_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            return
        if length <= 0:
            return
        remaining = min(length, 1_000_000)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _read_json(self, limit: int = 1_000_000) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400, {"error": "Content-Length 无效"})
            return None
        if length < 0 or length > limit:
            self._send(413, {"error": "请求体过大"})
            return None
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._send(415, {"error": "需要 application/json"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send(400, {"error": "JSON 无效"})
            return None
        if not isinstance(body, dict):
            self._send(400, {"error": "JSON 必须是对象"})
            return None
        return body

    def _send(self, code: int, payload: dict | None = None, *, body: bytes | None = None, content_type: str = "application/json; charset=utf-8", extra: list | None = None) -> None:
        if body is None:
            body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; media-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for key, value in extra or []:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        """按字节范围发送视频，手机浏览器才能拖动和播放。"""
        self.protocol_version = "HTTP/1.1"
        size = path.stat().st_size
        start, end = 0, max(size - 1, 0)
        status = 200
        range_header = self.headers.get("Range") or ""
        if range_header.startswith("bytes=") and size:
            piece = range_header[6:].split(",", 1)[0].strip()
            left, _, right = piece.partition("-")
            try:
                if left == "" and right:
                    start = max(size - int(right), 0)
                elif left:
                    start = int(left)
                    end = int(right) if right else size - 1
            except ValueError:
                start, end = 0, size - 1
            end = min(end, size - 1)
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1 if size else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(remaining, 65536))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


def overview_payload(server: AppServer) -> dict:
    store: Store = server.store
    settings = store.settings()
    statuses = ("queued", "running", "succeeded", "failed", "cancelled", "timed_out", "approval_required", "interrupted", "unconfirmed")
    from autowork.probes import remaining_percent
    busy = store.active_providers(("running",))
    return {
        "version": __version__,
        "platform": sys.platform,
        "python": platform.python_version(),
        "bind": f"{getattr(server, 'bind_host', '127.0.0.1')}:{server.bind_port}",
        "honesty": "这里的运行平台只说明当前进程。Linux 上的测试不能写成 Windows 或 macOS 已通过。",
        "concurrency": settings["concurrency"],
        "counts": {status: store.count_status(status) for status in statuses},
        "recent": store.list_tasks(8),
        "quotas": [{**quota_view(name, store), "remaining_percent": remaining_percent(store, name), "busy": name in busy} for name in ("agy", "grok", "cursor", "codex", "claude")],
        "local_estimate": store.local_estimate(),
        "fallback": "任务开始之后如果失败、超时或遇到限额，就停在当前状态，不会自动换一个 CLI 重跑。",
        "recovered": server.supervisor.recovered,
        "tracking": "只记录本数据目录里由 AutoWork 创建的任务。重启不会接管孤儿进程。",
    }


def _decide(store: Store, spec: dict) -> dict:
    settings = store.settings()
    return route(spec, store.profiles(), settings, discover_all(settings))


def _materialize(spec: dict, decision: dict) -> dict:
    provider = decision["provider"]
    return {
        **spec,
        "provider": provider,
        "model": decision["model"],
        "profile_id": decision["profile_id"],
        "mock": provider == "fixture",
        "fixture_mode": spec["fixture_mode"] if provider == "fixture" else None,
        "detail": {
            "routing": decision,
            "warnings": decision.get("warnings") or [],
            "claude_permission": spec.get("claude_permission") or "plan",
        },
    }


def _requeue(store: Store, supervisor: Supervisor, task_id: str) -> dict:
    previous = store.get_task(task_id)
    if not previous:
        raise ValueError("没有这条任务")
    if previous["status"] in {"queued", "running"}:
        raise ValueError("进行中的任务不能新建副本")
    if previous["status"] == "unconfirmed":
        raise ValueError("还没有确认进程树已退出，不能按原内容新建副本")
    spec = clean_task(
        {
            "title": previous["title"],
            "prompt": previous["prompt"],
            "kind": previous["kind"],
            "complexity": previous["complexity"],
            "provider": previous["provider"],
            "model": previous["model"],
            "timeout_sec": previous["timeout_sec"],
            "cwd": previous["cwd"],
            "codex_sandbox": previous["codex_sandbox"] or "read-only",
            "agy_sandbox": previous["agy_sandbox"],
            "fixture_mode": previous["fixture_mode"] or "success",
        },
        store.settings(),
        store.data_dir,
        allow_internal_modes=True,
    )
    decision = _decide(store, spec)
    decision["reasons"] = [
        "由用户从已结束的任务明确新建。原任务保持原状态，这不是失败后的自动回退。",
        *decision["reasons"],
    ]
    task = store.insert_task(_materialize(spec, decision))
    supervisor.wake()
    return task


def _task_id(path: str, suffix: str) -> str | None:
    match = re.fullmatch(rf"/api/tasks/([0-9a-fA-F-]{{36}}){suffix}", path)
    return match.group(1) if match else None


def _job_id(path: str, suffix: str) -> str | None:
    match = re.fullmatch(rf"/api/jobs/([0-9a-fA-F-]{{36}}){suffix}", path)
    return match.group(1) if match else None


def shutdown_server(httpd: AppServer, supervisor: Supervisor, store: Store, thread: threading.Thread | None = None) -> None:
    """先停止接受连接并通知正在跑的探测，等它们离开数据库，再关闭 SQLite。"""
    httpd.stopping.set()
    httpd.shutdown()
    httpd.wait_for_handlers(4)
    supervisor.stop()
    httpd.server_close()
    store.close()
    if thread is not None:
        thread.join(timeout=3)


def build_server(
    data_dir: Path,
    port: int,
    host: str = "127.0.0.1",
    *,
    safe_samples=None,
) -> tuple[AppServer, Store, Supervisor, str]:
    host = loopback_host(host)
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir)
    default_work_dir(data_dir)
    supervisor = Supervisor(store)
    supervisor.start()
    token = secrets.token_urlsafe(32)
    token_path = data_dir / "session.token"
    token_path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    httpd = AppServer((host, port), Handler)
    httpd.store = store
    httpd.supervisor = supervisor
    httpd.token = token
    if safe_samples is not None:
        httpd.safe_samples = safe_samples
    httpd.bind_port = httpd.server_address[1]
    bound_host = httpd.server_address[0]
    if bound_host not in {"127.0.0.1", "0.0.0.0"}:
        httpd.server_close()
        raise RuntimeError(f"监听地址异常：{bound_host}")
    httpd.bind_host = bound_host
    return httpd, store, supervisor, token
