"""SQLite 历史。只保存 AutoWork 自己创建的任务。"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from autowork.config import clone_profiles, clone_settings


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class StoreClosed(RuntimeError):
    """数据库已经关闭。调用方不能再把它当成一次查询失败。"""


class _GuardedConnection:
    def __init__(self, conn: sqlite3.Connection, store: "Store"):
        self._conn = conn
        self._store = store

    def _check(self) -> None:
        if self._store._closed:
            raise StoreClosed("数据库已关闭")

    def execute(self, *args, **kwargs):
        self._check()
        return self._conn.execute(*args, **kwargs)

    def executescript(self, script: str):
        self._check()
        return self._conn.executescript(script)

    def commit(self) -> None:
        self._check()
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir = self.data_dir / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._closed = False
        raw = sqlite3.connect(self.data_dir / "autowork.db", check_same_thread=False)
        raw.row_factory = sqlite3.Row
        self.conn = _GuardedConnection(raw, self)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init()

    def _init(self) -> None:
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    complexity TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    profile_id TEXT,
                    status TEXT NOT NULL,
                    mock INTEGER NOT NULL DEFAULT 0,
                    timeout_sec INTEGER NOT NULL,
                    cwd TEXT,
                    codex_sandbox TEXT,
                    agy_sandbox INTEGER NOT NULL DEFAULT 0,
                    fixture_mode TEXT,
                    fixture_ready TEXT,
                    fixture_release TEXT,
                    fixture_seconds INTEGER,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    exit_code INTEGER,
                    pid INTEGER,
                    approval_signal INTEGER NOT NULL DEFAULT 0,
                    auth_signal INTEGER NOT NULL DEFAULT 0,
                    output_chars INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    owner TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    stream TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            if self.get_kv("settings") is None:
                self.set_kv("settings", json.dumps(clone_settings(), ensure_ascii=False))
            if self.get_kv("profiles") is None:
                self.set_kv("profiles", json.dumps(clone_profiles(), ensure_ascii=False))
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            if self._closed:
                return
            self._closed = True
            self.conn.close()

    def settings(self) -> dict:
        data = json.loads(self.get_kv("settings"))
        data.setdefault("qa_provider", "")
        data.setdefault("strategy", "economy")
        providers = data.get("providers")
        if isinstance(providers, dict):
            for name, item in clone_settings()["providers"].items():
                providers.setdefault(name, copy.deepcopy(item))
        return data

    def save_settings(self, settings: dict) -> None:
        self.set_kv("settings", json.dumps(settings, ensure_ascii=False))

    def profiles(self) -> list[dict]:
        items = json.loads(self.get_kv("profiles"))
        if not isinstance(items, list):
            items = []
        have = {item.get("provider") for item in items if isinstance(item, dict)}
        extra = [profile for profile in clone_profiles() if profile["provider"] not in have]
        if extra:
            items.extend(extra)
            self.save_profiles(items)
        return items

    def save_profiles(self, profiles: list[dict]) -> None:
        self.set_kv("profiles", json.dumps(profiles, ensure_ascii=False))

    def get_kv(self, key: str) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return None if row is None else row["value"]

    def set_kv(self, key: str, value: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self.conn.commit()

    def insert_task(self, fields: dict) -> dict:
        task_id = fields.get("id") or str(uuid.uuid4())
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO tasks (
                    id, title, prompt, kind, complexity, provider, model, profile_id,
                    status, mock, timeout_sec, cwd, codex_sandbox, agy_sandbox,
                    fixture_mode, fixture_ready, fixture_release, fixture_seconds,
                    created_at, approval_signal, auth_signal, output_chars, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?)
                """,
                (
                    task_id,
                    fields["title"],
                    fields["prompt"],
                    fields["kind"],
                    fields["complexity"],
                    fields["provider"],
                    fields.get("model") or "",
                    fields.get("profile_id") or "",
                    1 if fields.get("mock") else 0,
                    int(fields["timeout_sec"]),
                    fields.get("cwd") or "",
                    fields.get("codex_sandbox") or "",
                    1 if fields.get("agy_sandbox") else 0,
                    fields.get("fixture_mode"),
                    fields.get("fixture_ready"),
                    fields.get("fixture_release"),
                    fields.get("fixture_seconds"),
                    now(),
                    json.dumps(fields.get("detail") or {}, ensure_ascii=False),
                ),
            )
            self.conn.commit()
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict | None:
        with self.lock:
            row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return None if row is None else self._task(row)

    def list_tasks(self, limit: int = 100) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM tasks ORDER BY seq DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._task(row) for row in rows]

    def count_status(self, status: str) -> int:
        with self.lock:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM tasks WHERE status=?", (status,)).fetchone()
            return int(row["n"])

    def active_providers(self, statuses: tuple[str, ...] = ("running",)) -> set[str]:
        marks = ",".join("?" for _ in statuses)
        with self.lock:
            rows = self.conn.execute(
                f"SELECT DISTINCT provider FROM tasks WHERE status IN ({marks})",
                statuses,
            ).fetchall()
            return {row["provider"] for row in rows}

    def take_next_queued(self, owner: str, blocked: frozenset | set = frozenset()) -> dict | None:
        """按排队顺序取一条任务。同一个 CLI 已有任务在跑、或正在探测额度时跳过它，等它空闲再轮到。"""
        with self.lock:
            busy = self.active_providers(("running",)) | set(blocked)
            rows = self.conn.execute(
                "SELECT seq, id, provider, detail_json FROM tasks WHERE status='queued' ORDER BY seq ASC"
            ).fetchall()
            held = set()
            for active in self.conn.execute("SELECT detail_json FROM tasks WHERE status IN ('running','unconfirmed')").fetchall():
                detail = json.loads(active["detail_json"])
                if detail.get("session_id"):
                    held.add(detail["session_id"])
            rows = sorted(rows, key=lambda row: (json.loads(row["detail_json"]).get("queue_order") or row["seq"], row["seq"]))
            for row in rows:
                identity = json.loads(row["detail_json"]).get("session_id")
                if identity and identity in held:
                    continue
                if identity:
                    held.add(identity)
                if row["provider"] in busy:
                    continue
                cur = self.conn.execute(
                    "UPDATE tasks SET status='running', started_at=?, owner=? WHERE id=? AND status='queued'",
                    (now(), owner, row["id"]),
                )
                self.conn.commit()
                if cur.rowcount == 1:
                    return self.get_task(row["id"])
            return None

    def mark_started_process(self, task_id: str, pid: int, detail: dict) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE tasks SET pid=?, detail_json=? WHERE id=? AND status='running'",
                (pid, json.dumps(detail, ensure_ascii=False), task_id),
            )
            self.conn.commit()

    def update_detail(self, task_id: str, detail: dict) -> None:
        with self.lock:
            self.conn.execute("UPDATE tasks SET detail_json=? WHERE id=? AND status IN ('queued','running')", (json.dumps(detail, ensure_ascii=False), task_id))
            self.conn.commit()

    def set_signal(self, task_id: str, *, approval: bool = False, auth: bool = False) -> None:
        with self.lock:
            if approval:
                self.conn.execute(
                    "UPDATE tasks SET approval_signal=1 WHERE id=?",
                    (task_id,),
                )
            if auth:
                self.conn.execute(
                    "UPDATE tasks SET auth_signal=1 WHERE id=?",
                    (task_id,),
                )
            self.conn.commit()

    def cancel_if_queued(self, task_id: str) -> bool:
        with self.lock:
            cur = self.conn.execute(
                """
                UPDATE tasks
                   SET status='cancelled', finished_at=?, error=?
                 WHERE id=? AND status='queued'
                """,
                (now(), "在开始前取消。没有启动进程。", task_id),
            )
            self.conn.commit()
            return cur.rowcount == 1

    def finish(
        self,
        task_id: str,
        status: str,
        *,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> bool:
        with self.lock:
            cur = self.conn.execute(
                """
                UPDATE tasks
                   SET status=?, finished_at=?, exit_code=?, error=?
                 WHERE id=? AND status='running'
                """,
                (status, now(), exit_code, error, task_id),
            )
            self.conn.commit()
            return cur.rowcount == 1

    def reconcile_unconfirmed(
        self,
        task_id: str,
        status: str,
        *,
        error: str | None = None,
        exit_code: int | None = None,
    ) -> bool:
        """只把当时还活着、后来快照已经空了的未确认改成已取消或已超时。"""
        if status not in {"cancelled", "timed_out"}:
            raise ValueError("只能改成已取消或已超时")
        with self.lock:
            if exit_code is None:
                cur = self.conn.execute(
                    """
                    UPDATE tasks
                       SET status=?, error=?
                     WHERE id=? AND status='unconfirmed'
                    """,
                    (status, error, task_id),
                )
            else:
                cur = self.conn.execute(
                    """
                    UPDATE tasks
                       SET status=?, error=?, exit_code=?
                     WHERE id=? AND status='unconfirmed'
                    """,
                    (status, error, exit_code, task_id),
                )
            self.conn.commit()
            return cur.rowcount == 1

    def recover_running(self) -> int:
        """重启后不接管任何进程。运行中的记录改成已中断。"""
        with self.lock:
            interrupted = self.conn.execute("SELECT id FROM tasks WHERE status='running'").fetchall()
            cur = self.conn.execute(
                """
                UPDATE tasks
                   SET status='interrupted',
                       finished_at=?,
                       error=?
                 WHERE status='running'
                """,
                (
                    now(),
                    "监督进程已重启。这条记录曾由 AutoWork 启动，但重启后没有接管进程，也没有把它重新执行。",
                ),
            )
            self.conn.commit()
            from autowork.sessions import complete
            for row in interrupted:
                complete(self, self.get_task(row["id"]), "")
            return cur.rowcount

    def append_log(self, task_id: str, text: str, max_bytes: int) -> bool:
        path = self.log_path(task_id)
        data = text.encode("utf-8", errors="replace")
        with self.lock:
            size = path.stat().st_size if path.exists() else 0
            if size >= max_bytes:
                return False
            if size + len(data) > max_bytes:
                marker = "\n〔日志已达到上限，后续输出不再保存〕\n".encode("utf-8")
                room = max_bytes - size
                if room <= len(marker):
                    data = marker[:room]
                else:
                    data = data[: room - len(marker)] + marker
            with path.open("ab") as handle:
                handle.write(data)
            self.conn.execute(
                "UPDATE tasks SET output_chars = output_chars + ? WHERE id=?",
                (len(data.decode("utf-8", errors="replace")), task_id),
            )
            self.conn.commit()
            return True

    def read_log(self, task_id: str, offset: int) -> dict:
        path = self.log_path(task_id)
        if not path.exists():
            return {"offset": 0, "text": "", "size": 0}
        size = path.stat().st_size
        offset = max(0, min(int(offset), size))
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(65536)
        return {
            "offset": offset + len(data),
            "text": data.decode("utf-8", errors="replace"),
            "size": size,
        }

    def add_event(self, task_id: str, stream: str, kind: str, summary: str, payload: dict, limit: int) -> None:
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO events (task_id, ts, stream, kind, summary, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, now(), stream, kind, summary, json.dumps(payload, ensure_ascii=False)),
            )
            self.conn.execute(
                """
                DELETE FROM events
                 WHERE task_id=?
                   AND id NOT IN (
                       SELECT id FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?
                   )
                """,
                (task_id, task_id, int(limit)),
            )
            self.conn.commit()

    def list_events(self, task_id: str, after: int = 0) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE task_id=? AND id>? ORDER BY id ASC",
                (task_id, int(after)),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "ts": row["ts"],
                    "stream": row["stream"],
                    "kind": row["kind"],
                    "summary": row["summary"],
                    "payload": json.loads(row["payload"]),
                }
                for row in rows
            ]

    def prune(self, max_tasks: int) -> int:
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT id FROM tasks
                 WHERE status NOT IN ('queued', 'running')
                 ORDER BY seq DESC
                """
            ).fetchall()
            extra = rows[max(0, int(max_tasks)) :]
            for row in extra:
                self.conn.execute("DELETE FROM events WHERE task_id=?", (row["id"],))
                self.conn.execute("DELETE FROM tasks WHERE id=?", (row["id"],))
                path = self.log_path(row["id"])
                if path.exists():
                    path.unlink()
            self.conn.commit()
            return len(extra)

    def local_estimate(self, provider: str | None = None) -> dict:
        with self.lock:
            if provider:
                row = self.conn.execute(
                    """
                    SELECT COUNT(*) AS n, COALESCE(SUM(output_chars), 0) AS chars
                      FROM tasks
                     WHERE provider=? AND pid IS NOT NULL
                    """,
                    (provider,),
                ).fetchone()
            else:
                row = self.conn.execute(
                    """
                    SELECT COUNT(*) AS n, COALESCE(SUM(output_chars), 0) AS chars
                      FROM tasks
                     WHERE pid IS NOT NULL AND mock=0
                    """
                ).fetchone()
        chars = int(row["chars"] or 0)
        with self.lock:
            rows = self.conn.execute("SELECT provider,detail_json FROM tasks WHERE pid IS NOT NULL AND mock=0").fetchall()
            details = [json.loads(item["detail_json"]) for item in rows if not provider or item["provider"] == provider]
        return {
            "label": "本地会话估计",
            "source": "AutoWork 自己记录的任务次数和已保存输出字符",
            "note": "不是账户配额，不和其他供应商合并，也不能当成计费数字。",
            "task_count": int(row["n"] or 0),
            "output_chars": chars,
            "input_chars": sum(item.get("input_chars", 0) for item in details),
            "resume_count": sum(bool(item.get("resumed")) for item in details),
            "reused_chars": sum(item.get("reused_chars", 0) for item in details),
            "measured_usage": [item["usage_measured"] for item in details if item.get("usage_measured") is not None],
            "measured_note": "仅供应商结构化结果实际报告值；未报告的用量未知。复用字符仅表示原生续接时已有摘要大小，不能当作缓存 token。",
            "rough_tokens": chars // 4,
            "rough_tokens_note": "按已保存字符数除以 4 粗算，只给本地对照。",
        }

    def log_path(self, task_id: str) -> Path:
        safe = "".join(ch for ch in task_id if ch.isalnum() or ch in "-")
        return self.log_dir / f"{safe}.log"

    def _task(self, row: sqlite3.Row) -> dict:
        detail = json.loads(row["detail_json"] or "{}")
        return {
            "id": row["id"],
            "seq": row["seq"],
            "title": row["title"],
            "prompt": row["prompt"],
            "kind": row["kind"],
            "complexity": row["complexity"],
            "provider": row["provider"],
            "model": row["model"],
            "profile_id": row["profile_id"],
            "status": row["status"],
            "mock": bool(row["mock"]),
            "timeout_sec": row["timeout_sec"],
            "cwd": row["cwd"],
            "codex_sandbox": row["codex_sandbox"],
            "agy_sandbox": bool(row["agy_sandbox"]),
            "fixture_mode": row["fixture_mode"],
            "fixture_ready": row["fixture_ready"],
            "fixture_release": row["fixture_release"],
            "fixture_seconds": row["fixture_seconds"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "exit_code": row["exit_code"],
            "pid": row["pid"],
            "approval_signal": bool(row["approval_signal"]),
            "auth_signal": bool(row["auth_signal"]),
            "output_chars": row["output_chars"],
            "error": row["error"],
            "owner": row["owner"],
            "detail": detail,
        }
