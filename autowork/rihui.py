"""日汇智能体的登录。用户写在配置文件里，不进数据库。"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

from autowork.jobs import create_job, list_jobs
from autowork.store import Store

_NAME = re.compile(r"^[\w\u4e00-\u9fff]{1,32}$")
SESSION_TTL = 30 * 24 * 60 * 60
_LOCK = threading.Lock()
_SESSIONS: dict[str, dict] = {}
_CACHE_PATH: Path | None = None


def users_file(store: Store | None = None) -> Path:
    override = os.environ.get("RIHUI_USERS", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "config" / "rihui.users.json"


def sessions_file(store: Store | None = None) -> Path:
    return users_file(store).with_name("rihui.sessions.json")


def session_cookie(token: str, *, clear: bool = False) -> str:
    if clear:
        return "rihui_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
    return f"rihui_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL}"


def set_account(store: Store, username: str, password: str, name: str = "") -> dict:
    """写入配置文件。已有同名用户则更新密码，不碰数据库。"""
    username = _username(username)
    password = _password(password)
    path = users_file(store)
    with _LOCK:
        _ensure(sessions_file(store))
        data = _read(path)
        users = data["users"]
        found = next((item for item in users if item.get("username") == username), None)
        password_changed = found is not None and str(found.get("password") or "") != password
        record = {"username": username, "name": (name or username)[:32], "password": password}
        if found is None:
            users.append(record)
        else:
            found.update(record)
        _write(path, data)
        if password_changed:
            stale = [key for key, item in _SESSIONS.items() if item.get("username") == username]
            for key in stale:
                _SESSIONS.pop(key, None)
            _save_sessions(sessions_file(store))
    return {"username": username, "name": record["name"]}


def list_accounts(store: Store) -> list[dict]:
    data = _read(users_file(store))
    return [{"username": item.get("username") or "", "name": item.get("name") or item.get("username") or ""} for item in data["users"]]


def login(store: Store, username: str, password: str) -> str | None:
    user = _match(users_file(store), username, password)
    if user is None:
        return None
    token = secrets.token_urlsafe(32)
    path = sessions_file(store)
    with _LOCK:
        _ensure(path)
        _drop_expired()
        _SESSIONS[token] = {
            "username": user["username"],
            "name": user.get("name") or user["username"],
            "exp": int(time.time()) + SESSION_TTL,
        }
        _save_sessions(path)
    return token


def session_user(store: Store, token: str) -> dict:
    if not token:
        return {}
    path = sessions_file(store)
    with _LOCK:
        _ensure(path)
        item = _SESSIONS.get(token) or {}
        if int(item.get("exp") or 0) <= int(time.time()):
            if token in _SESSIONS:
                _SESSIONS.pop(token, None)
                _save_sessions(path)
            return {}
        return {"username": item.get("username") or "", "name": item.get("name") or ""}


def logout(store: Store, token: str) -> None:
    path = sessions_file(store)
    with _LOCK:
        _ensure(path)
        if token in _SESSIONS:
            _SESSIONS.pop(token, None)
            _save_sessions(path)


def ask(store: Store, username: str, prompt: str, images: list | None = None, session_id: str = "", provider: str = "") -> dict:
    if not username:
        raise PermissionError("请先登录")
    body = {"mode": "qa", "prompt": prompt, "images": images or [], "session_id": session_id, "provider": provider}
    return create_job(store, body, owner=username)


def thread(store: Store, username: str) -> list[dict]:
    if not username:
        raise PermissionError("请先登录")
    return list(reversed(list_jobs(store, owner=username)))


def _match(path: Path, username: str, password: str) -> dict | None:
    username = str(username or "")
    password = str(password or "")
    for item in _read(path)["users"]:
        if item.get("username") != username:
            continue
        saved = str(item.get("password") or "")
        if len(saved) != len(password):
            return None
        if not secrets.compare_digest(saved, password):
            return None
        return item
    return None


def _read(path: Path) -> dict:
    if not path.is_file():
        return {"users": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"用户配置文件无法读取：{path.name}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        raise ValueError("用户配置文件格式应为 {\"users\": [...] }")
    users = []
    for item in data["users"]:
        if not isinstance(item, dict):
            continue
        users.append(
            {
                "username": str(item.get("username") or ""),
                "name": str(item.get("name") or item.get("username") or ""),
                "password": str(item.get("password") or ""),
            }
        )
    return {"users": users}


def _ensure(path: Path) -> None:
    global _CACHE_PATH
    if _CACHE_PATH == path:
        return
    _SESSIONS.clear()
    _CACHE_PATH = path
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(sessions, list):
        return
    now = int(time.time())
    for item in sessions:
        if not isinstance(item, dict):
            continue
        token = str(item.get("token") or "")
        exp = int(item.get("exp") or 0)
        if not token or exp <= now:
            continue
        _SESSIONS[token] = {
            "username": str(item.get("username") or ""),
            "name": str(item.get("name") or item.get("username") or ""),
            "exp": exp,
        }


def _drop_expired() -> None:
    now = int(time.time())
    stale = [key for key, item in _SESSIONS.items() if int(item.get("exp") or 0) <= now]
    for key in stale:
        _SESSIONS.pop(key, None)


def _save_sessions(path: Path) -> None:
    sessions = [
        {"token": token, "username": item.get("username") or "", "name": item.get("name") or "", "exp": int(item.get("exp") or 0)}
        for token, item in _SESSIONS.items()
    ]
    _write(path, {"sessions": sessions})


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    payload = {"sessions": data["sessions"]} if "sessions" in data else {"users": data.get("users") or []}
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _username(value: str) -> str:
    name = str(value or "").strip()
    if not _NAME.fullmatch(name):
        raise ValueError("登录名用 1 到 32 位字母、数字或中文")
    return name


def _password(value: str) -> str:
    password = str(value or "")
    if len(password) < 6 or len(password) > 64 or any(ch in password for ch in "\r\n\x00"):
        raise ValueError("密码需要 6 到 64 位，且不能换行")
    return password
