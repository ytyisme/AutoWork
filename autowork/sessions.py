"""两端唯一的会话、原生绑定与生命周期管理入口。"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from autowork import memory
from autowork.store import now


def _schema(store):
    store.conn.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, owner TEXT NOT NULL, data TEXT NOT NULL)")


def create(store, owner: str, project: str = "", title: str = "新会话") -> dict:
    if project:
        path = Path(project)
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("项目必须是已存在的绝对目录")
        project = str(path.resolve())
    item = {"id": str(uuid.uuid4()), "owner": owner, "project": project, "title": str(title)[:80], "created_at": now(), "revision": 0, "generation": 0, "bindings": {}, "provider": "", "continuity": "新会话"}
    save(store, item)
    return public(item)


def save(store, item):
    with store.lock:
        _schema(store)
        store.conn.execute("INSERT INTO conversations VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data", (item["id"], item["owner"], json.dumps(item, ensure_ascii=False)))
        store.conn.commit()


def get(store, identity: str, owner: str) -> dict:
    with store.lock:
        _schema(store)
        row = store.conn.execute("SELECT data FROM conversations WHERE id=? AND owner=?", (identity, owner)).fetchone()
        if not row:
            raise ValueError("没有这个会话，或无权访问")
        return json.loads(row["data"])


def public(item):
    return {key: value for key, value in item.items() if key != "bindings"}


def list_sessions(store, owner: str) -> list[dict]:
    with store.lock:
        _schema(store)
        return [public(json.loads(row["data"])) for row in store.conn.execute("SELECT data FROM conversations WHERE owner=? ORDER BY rowid DESC", (owner,)).fetchall()]


def clear(store, identity: str, owner: str):
    with store.lock:
        item = get(store, identity, owner)
        for task_id in item.get("task_ids", []):
            memory.write(store, owner, "task", task_id, "")
        item.update(bindings={}, revision=0, generation=item["generation"] + 1, continuity="记忆已清除", provider="", failure="")
        item.update(task_ids=[], manual_memory="")
        save(store, item)
        memory.write(store, owner, "session", identity, "")
        # 已排队任务的旧摘要、原生绑定和迟到结果都不能把记忆恢复。
        return public(item)


def permission(task: dict) -> str:
    return json.dumps([task.get("codex_sandbox"), bool(task.get("agy_sandbox")), (task.get("detail") or {}).get("claude_permission", "plan")])


def binding_key(task: dict, settings: dict) -> str:
    config = settings["providers"].get(task["provider"], {})
    detail = task.get("detail") or {}
    encoded = json.dumps([task["provider"], task.get("model", ""), config, permission(task), task.get("cwd", ""), detail.get("source", "")], sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


def preferred(store, item: dict, settings: dict, task: dict | None = None) -> str:
    provider = item.get("provider", "")
    if task:
        task = {**task, "provider": provider}
        bound = item["bindings"].get(binding_key(task, settings), {})
        return provider if bound.get("valid") and bound.get("turns", 0) < 20 else ""
    for bound in item["bindings"].values():
        if bound.get("provider") == provider and bound.get("valid") and bound.get("config") == hashlib.sha256(json.dumps(settings["providers"].get(provider, {}), sort_keys=True).encode()).hexdigest():
            return provider
    return ""


def prepare(store, task: dict, settings: dict) -> dict:
    detail = task.get("detail") or {}
    identity = detail.get("session_id")
    if not identity:
        return task
    with store.lock:
        item = get(store, identity, detail.get("session_owner", ""))
        task = dict(task)
        task["detail"] = dict(detail)
        key = binding_key(task, settings)
        binding = item["bindings"].get(key, {})
        allowed = detail.get("session_generation") == item["generation"]
        if not allowed:
            task["prompt"] = detail.get("prompt_without_handoff") or task["prompt"]
        resume = binding.get("native_id") if allowed and binding.get("valid") and binding.get("turns", 0) < 20 else ""
        summary = memory.context(store, item, limit=max(0, 3000 - int(detail.get("handoff_chars", 0)))) if allowed else ""
        continuity = "原生续接" if resume else ("摘要交接" if summary else "新会话")
        if resume and binding.get("revision", 0) != item["revision"]:
            continuity = "原生续接并补充中间摘要"
        task["resume_id"] = resume
        if summary and (not resume or binding.get("revision", 0) != item["revision"]):
            task["prompt"] = "以下是有界本地摘要，以项目主文档和当前要求为准：\n" + summary + "\n\n" + task["prompt"]
        task["detail"].update(continuity=continuity, binding_key=key, resumed=bool(resume), session_generation=item["generation"], session_accept_result=allowed, input_chars=len(task["prompt"]), reused_chars=len(summary) if resume else 0, usage_measured=None)
        item.update(provider=task["provider"], continuity=continuity)
        save(store, item)
        return task


def native_id(provider: str, line: str) -> str:
    """只接受 stdout 的明确初始化事件；不能从文本、历史或最近会话猜 ID。"""
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return ""
    if not isinstance(obj, dict):
        return ""
    kind = obj.get("type") or obj.get("event")
    value = ""
    if provider == "codex" and kind == "thread.started":
        value = obj.get("thread_id")
    elif provider in {"claude", "cursor"} and kind == "system" and obj.get("subtype") == "init":
        value = obj.get("session_id")
    elif provider == "agy" and kind == "init":
        value = obj.get("conversation_id")
    elif provider == "grok" and kind in {"init", "session.started"}:
        value = obj.get("session_id")
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,159}", value) else ""


def complete(store, task: dict, result: str, native: str = ""):
    detail = task.get("detail") or {}
    if not detail.get("session_id"):
        return
    with store.lock:
        item = get(store, detail["session_id"], detail.get("session_owner", ""))
        if detail.get("session_generation") != item["generation"] or not detail.get("session_accept_result", True):
            return
        key = detail.get("binding_key", "")
        if task["status"] != "succeeded":
            if key in item["bindings"]:
                item["bindings"][key]["valid"] = False
            item["continuity"] = "失败已停止；下次明确发送时摘要交接"
            if task["status"] in {"failed", "timed_out", "approval_required"}:
                item["failure"] = memory.clean(task.get("error", ""), 1000)
            save(store, item)
            return
        item["revision"] += 1
        item["failure"] = ""
        if native and key:
            old = item["bindings"].get(key, {})
            item["bindings"][key] = {"provider": task["provider"], "native_id": native, "valid": True, "revision": item["revision"], "turns": old.get("turns", 0) + 1 if detail.get("resumed") else 1, "config": hashlib.sha256(json.dumps(store.settings()["providers"].get(task["provider"], {}), sort_keys=True).encode()).hexdigest()}
        elif key in item["bindings"]:
            item["bindings"][key]["valid"] = False
        memory.record(store, item, task, result)
        save(store, item)
