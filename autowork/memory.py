"""有界、去敏的本地记忆；不调用模型，不读取项目文件或完整历史。"""
from __future__ import annotations

import re
from autowork.events import redact

LIMITS = {"user": 300, "project": 1000, "session": 1500, "task": 1000}


def clean(text: str, limit: int) -> str:
    return redact(str(text or ""), limit)[:limit]


def _schema(store):
    store.conn.execute("CREATE TABLE IF NOT EXISTS memories (owner TEXT, scope TEXT, identity TEXT, text TEXT NOT NULL, PRIMARY KEY(owner,scope,identity))")


def read(store, owner: str, scope: str, identity: str = "") -> str:
    if scope not in LIMITS:
        raise ValueError("记忆范围无效")
    with store.lock:
        _schema(store)
        row = store.conn.execute("SELECT text FROM memories WHERE owner=? AND scope=? AND identity=?", (owner, scope, identity)).fetchone()
        return row["text"] if row else ""


def write(store, owner: str, scope: str, identity: str, text: str) -> str:
    if scope not in LIMITS:
        raise ValueError("记忆范围无效")
    text = clean(text, LIMITS[scope])
    with store.lock:
        _schema(store)
        store.conn.execute("INSERT INTO memories VALUES(?,?,?,?) ON CONFLICT(owner,scope,identity) DO UPDATE SET text=excluded.text", (owner, scope, identity, text))
        store.conn.commit()
    return text


def view(store, owner: str) -> list[dict]:
    with store.lock:
        _schema(store)
        return [dict(row) for row in store.conn.execute("SELECT scope,identity,text FROM memories WHERE owner=? ORDER BY scope,identity", (owner,)).fetchall()]


def edit(store, owner: str, scope: str, identity: str, text: str) -> str:
    """明确编辑后使受影响的原生上下文失效，旧任务不能恢复已删除内容。"""
    from autowork import sessions
    with store.lock:
        if scope == "session":
            sessions.get(store, identity, owner)
        result = write(store, owner, scope, identity, text)
        for row in sessions.list_sessions(store, owner):
            item = sessions.get(store, row["id"], owner)
            if scope == "user" or scope == "session" and row["id"] == identity or scope == "project" and row["project"] == identity or scope == "task" and identity in item.get("task_ids", []):
                if scope == "session":
                    item.update(task_ids=[], manual_memory=result)
                elif scope == "task":
                    summaries = [read(store, owner, "task", task_id) for task_id in item.get("task_ids", [])]
                    write(store, owner, "session", item["id"], (item.get("manual_memory", "") + "\n" + "\n".join(summaries))[-1500:])
                item["failure"] = ""
                item.update(bindings={}, generation=item["generation"] + 1, continuity="记忆已编辑，下次摘要交接")
                sessions.save(store, item)
        return result


def context(store, session: dict, task: str = "", limit: int = 3000) -> str:
    parts = []
    for scope, identity in (("session", session["id"]), ("task", task), ("project", session["project"]), ("user", "")):
        if not identity and scope != "user":
            continue
        text = read(store, session["owner"], scope, identity)
        if text:
            parts.append(f"{scope}记忆：{text}")
    if session.get("failure"):
        parts.insert(0, "上次错误（未重跑）：" + clean(session["failure"], 1000))
    return clean("\n".join(parts), limit)


def record(store, session: dict, task: dict, result: str):
    """只保存已经确认成功的摘要；项目文档仍是业务权威。"""
    goal = clean((task.get("detail") or {}).get("user_goal") or task["title"], 300)
    evidence = "\n".join(line for line in result.splitlines() if re.search(r"(?i)测试|验证|失败|test|passed|failed|[\w/\\-]+\.(?:py|js|ts|java|md|json|css|html)\b", line))
    summary = clean(f"目标：{goal}\n进展：{clean(result, 450)}\n文件与验证：{clean(evidence, 200)}", 1000)
    write(store, session["owner"], "task", task["id"], summary)
    session["task_ids"] = (session.get("task_ids", []) + [task["id"]])[-5:]
    summaries = [read(store, session["owner"], "task", task_id) for task_id in session["task_ids"]]
    write(store, session["owner"], "session", session["id"], (session.get("manual_memory", "") + "\n" + "\n".join(summaries))[-1500:])
