"""一单一种做法：问答只交结果；改代码按规划、编码、审查分给不同的 CLI。"""

from __future__ import annotations

import base64
import json
import re
import shutil
import threading
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

from autowork.config import REAL_PROVIDERS
from autowork.discover import discover_all
from autowork.intake import clean_task
from autowork.probes import remaining_percent
from autowork.routing import route
from autowork.store import Store, now

NAMES = {"agy": "Antigravity", "grok": "Grok", "cursor": "Cursor", "codex": "Codex", "claude": "Claude"}
ROLE_KIND = {
    "qa": (("answer", "回答", "问答"),),
    "video": (("video", "视频", "问答"),),
    "code": (
        ("plan", "规划", "长任务"),
        ("code", "编码", "仓库修改"),
        ("review", "审查", "审查"),
    ),
}
# 分数咬得很紧时，先把最专的角色定下来。
CLAIM_ORDER = {"review": 0, "code": 1, "plan": 2, "answer": 0}
_LOCK = threading.Lock()
_DONE = {"succeeded"}
_STOP = {"failed", "cancelled", "timed_out", "approval_required", "interrupted", "unconfirmed"}


def assignment_view(store: Store, mode: str, body: dict | None = None, owner: str = "") -> dict:
    settings = store.settings()
    body = body or {}
    provider = str(body.get("provider") or settings.get("qa_provider") or "") if mode == "qa" else str(body.get("provider") or "")
    if body.get("images") or mode == "video":
        provider = "grok"
    if body.get("session_id"):
        from autowork.sessions import get, preferred
        session = get(store, str(body["session_id"]), owner)
        if not provider:
            from autowork.adapters import default_work_dir
            source = str(body.get("source") or session["project"])
            project = source if session["project"] else str(default_work_dir(store.data_dir))
            profile = next((p for p in store.profiles() if p["provider"] == session.get("provider")), {})
            provider = preferred(store, session, settings, {"cwd": project, "model": profile.get("model", ""), "codex_sandbox": "workspace-write" if mode == "code" and session["project"] else "read-only", "agy_sandbox": False, "detail": {"claude_permission": "acceptEdits" if mode == "code" else "plan", "source": source}})
    strategy = str(body.get("strategy") or settings.get("strategy", "economy"))
    complexity = str(body.get("complexity") or "中")
    stages, idle = assign(mode, store.profiles(), discover_all(settings), provider, store.active_providers(("running", "queued")), {name: remaining_percent(store, name) for name in REAL_PROVIDERS}, strategy, complexity)
    return {"mode": mode, "strategy": strategy, "stages": stages, "idle": idle, "providers": _provider_row(stages, idle), "qa_provider": settings.get("qa_provider") or ""}


def create_job(store: Store, body: dict, owner: str = "") -> dict:
    if not isinstance(body, dict):
        raise ValueError("工单必须是对象")
    mode = body.get("mode")
    images = body.get("images") or []
    if mode not in ROLE_KIND:
        raise ValueError("请选择问答或改代码")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt or len(prompt) > 20_000:
        raise ValueError("要做的事不能为空，且不超过 2 万字")
    if "\x00" in prompt:
        raise ValueError("内容含有空字节")
    for old in _load(store):
        if old.get("owner", "") == owner and old.get("prompt") == prompt and any((store.get_task(stage.get("task_id", "")) or {}).get("status") == "unconfirmed" for stage in old.get("stages", [])):
            raise ValueError("原任务尚未确认停止，不能重复执行相同内容")
    if images and mode == "qa" and _wants_video(prompt):
        mode = "video"
    from autowork.sessions import create, get
    session_id = str(body.get("session_id") or "")
    session = get(store, session_id, owner) if session_id else None
    if session and mode == "code" and not body.get("source"):
        body = {**body, "source": session.get("resource") or session["project"]}
    names: list[str] = []
    if images or mode == "video":
        cwd, names = _store_images(store, images)
        source, source_kind = cwd, "dir"
    else:
        source, source_kind, cwd = _source(mode, str(body.get("source") or "").strip())
    settings = store.settings()
    if session and mode == "qa" and not names:
        cwd = session["project"]
        source = session.get("resource") or session["project"]
        source_kind = "dir" if cwd else ("url" if source else "")
    project = cwd if not names and source_kind == "dir" else ""
    if session is not None and project and session["project"] != str(Path(project).resolve()):
        raise ValueError("项目与会话不一致，请新建会话")
    resource = session.get("resource", session["project"]) if session and names else source if source_kind == "url" else project
    if session is not None and session.get("resource", session["project"]) != resource:
        raise ValueError("资源与会话不一致，请新建会话")
    if session is None:
        session = create(store, owner, project, _title(prompt))
        session = get(store, session["id"], owner)
        session["resource"] = resource
        from autowork.sessions import save
        save(store, session)
    assignment = assignment_view(store, mode, {**body, "session_id": session["id"]}, owner)
    stages, idle = assignment["stages"], assignment["idle"]
    job = {
        "id": str(uuid.uuid4()),
        "mode": mode,
        "title": _title(prompt),
        "prompt": prompt,
        "source": source,
        "source_kind": source_kind,
        "cwd": cwd,
        "status": "running",
        "created_at": now(),
        "stages": stages,
        "idle": idle,
        "owner": owner,
        "images": names,
        "session_id": session["id"],
        "session_generation": session["generation"],
        "strategy": assignment["strategy"],
    }
    with store.lock:
        _enqueue(store, job, 0, "")
        _save_new(store, job)
    return present(store, job)


def list_jobs(store: Store, owner: str | None = None) -> list[dict]:
    jobs = _load(store)
    if owner is not None:
        jobs = [job for job in jobs if job.get("owner") == owner]
    return [present(store, job) for job in jobs]


def continue_job(store: Store, task_id: str) -> dict | None:
    """上一步成功才开始下一步。失败、取消或超时都停住，不换一个 CLI 重跑。"""
    task = store.get_task(task_id)
    if not task:
        return None
    job_id = (task.get("detail") or {}).get("job_id")
    if not job_id:
        return None
    with store.lock, _LOCK:
        jobs = _load(store)
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None or job.get("status") in {"cancelled", "failed"}:
            return present(store, job) if job else None
        stage = next((item for item in job["stages"] if item.get("task_id") == task_id), None)
        if stage is None:
            return None
        stage["status"] = task["status"]
        stage["error"] = task.get("error") or ""
        if task["status"] in _DONE:
            nxt = next((item for item in job["stages"] if item.get("status") == "waiting"), None)
            if nxt is None:
                job["status"] = "succeeded"
            else:
                previous = _previous_text(store, job)
                _enqueue(store, job, job["stages"].index(nxt), previous)
                job["status"] = "running"
        elif task["status"] in _STOP:
            job["status"] = "cancelled" if task["status"] == "cancelled" else "failed"
            for item in job["stages"]:
                if item.get("status") == "waiting":
                    item["status"] = "skipped"
        _store(store, jobs)
        return present(store, job)


def cancel_job(store: Store, job_id: str) -> list[str]:
    with store.lock, _LOCK:
        jobs = _load(store)
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            raise ValueError("没有这张工单")
        running: list[str] = []
        for stage in job["stages"]:
            if stage.get("status") == "waiting":
                stage["status"] = "skipped"
            task_id = stage.get("task_id") or ""
            if not task_id:
                continue
            task = store.get_task(task_id)
            if task and task["status"] in {"queued", "running"}:
                running.append(task_id)
        job["status"] = "cancelled"
        _store(store, jobs)
        return running


def handoff_job(store: Store, job_id: str, owner: str, provider: str) -> dict:
    """用户明确交接尚未启动的步骤；先取消原队列记录，不复制已完成步骤。"""
    if provider not in REAL_PROVIDERS:
        raise ValueError("请先手动选择交接 AI")
    with store.lock, _LOCK:
        jobs = _load(store)
        job = next((item for item in jobs if item["id"] == job_id and item.get("owner", "") == owner), None)
        if not job or job.get("status") != "running":
            raise ValueError("没有可交接的排队工单")
        stage = next((item for item in job["stages"] if (store.get_task(item.get("task_id", "")) or {}).get("status") == "queued"), None)
        if not stage or job.get("images") or job["mode"] == "video":
            raise ValueError("仅尚未启动的文字/代码步骤可交接；运行中请先停止，图片视频仍由 Grok 处理")
        previous_id = stage["task_id"]
        if not store.cancel_if_queued(previous_id):
            raise ValueError("原步骤已经启动，请先停止后再处理")
        stage.setdefault("previous_task_ids", []).append(previous_id)
        stage.update(provider=provider, name=NAMES[provider], reason="用户明确交接；原排队步骤已取消，不会稍后重复执行。")
        _enqueue(store, job, job["stages"].index(stage), _previous_text(store, job))
        _store(store, jobs)
        return present(store, job)


def present(store: Store, job: dict) -> dict:
    view = json.loads(json.dumps(job))
    for stage in view["stages"]:
        task_id = stage.get("task_id") or ""
        if not task_id:
            continue
        task = store.get_task(task_id)
        if not task:
            continue
        stage["status"] = task["status"]
        stage["error"] = task.get("error") or ""
        if task["status"] == "queued":
            quota = remaining_percent(store, task["provider"])
            stage["wait_reason"] = "已知额度为零，等待有效额度更新；可停止或明确交接，原步骤不会自动改派。" if quota == 0 else "排队等待 CLI 或本会话前序工单；启动时读取最新会话结果。"
        stage["text"] = _stage_text(store, stage)
    _publish_videos(view.get("cwd") or "", _job_log(store, view))
    if view.get("status") == "running":
        if any(stage.get("status") in _STOP for stage in view["stages"]):
            view["status"] = "failed"
        elif view["stages"] and all(stage.get("status") in _DONE for stage in view["stages"]):
            view["status"] = "succeeded"
    current = _current(view["stages"])
    view["current_role"] = current.get("role") if current else ""
    view["current_label"] = current.get("label") if current else ""
    view["live_text"] = _stage_text(store, current) if current and current.get("task_id") else ""
    last = view["stages"][-1] if view["stages"] else None
    view["result"] = _stage_text(store, last) if view.get("status") == "succeeded" and last else ""
    view["providers"] = _provider_row(view["stages"], view.get("idle") or [])
    view["videos"] = _video_names(view.get("cwd") or "")
    if view.get("session_id"):
        from autowork.sessions import get, public
        view["session"] = public(get(store, view["session_id"], view.get("owner", "")))
    for stage in view["stages"]:
        task = store.get_task(stage.get("task_id", ""))
        if task:
            detail = task.get("detail") or {}
            stage["continuity"] = detail.get("continuity", "等待调度时确定续接")
            stage["statistics"] = {key: detail.get(key) for key in ("input_chars", "reused_chars", "usage_measured")}
    view.pop("cwd", None)
    return view


def assign(
    mode: str,
    profiles: list[dict],
    discoveries: dict[str, dict],
    qa_provider: str = "",
    busy: frozenset | set = frozenset(),
    quota: dict | None = None,
    strategy: str = "collaborate",
    complexity: str = "中",
) -> tuple[list[dict], list[dict]]:
    roles = ROLE_KIND.get(mode)
    if not roles:
        raise ValueError("请选择问答或改代码")
    if strategy not in {"economy", "balanced", "collaborate"} or complexity not in {"低", "中", "高"}:
        raise ValueError("策略或复杂度无效")
    if mode == "code" and strategy != "collaborate":
        roles = ROLE_KIND["code"][1:3] if strategy == "balanced" and complexity == "高" else ROLE_KIND["code"][1:2]
    if mode == "video":
        return _forced_video(profiles, discoveries), _idle_except("grok", profiles, discoveries)
    if qa_provider and qa_provider not in REAL_PROVIDERS:
        raise ValueError("CLI 无效")
    if mode == "qa" and qa_provider:
        if qa_provider not in REAL_PROVIDERS:
            raise ValueError("问答 CLI 无效")
        return _forced_answer(qa_provider, profiles, discoveries), _idle_except(qa_provider, profiles, discoveries)
    scored: dict[str, dict] = {}
    for provider in REAL_PROVIDERS:
        profile = next((item for item in profiles if item.get("provider") == provider and (item.get("enabled") or provider == qa_provider)), None)
        if profile is None:
            continue
        scored[provider] = profile
    if not scored:
        raise ValueError("没有可用的本地档案")
    if qa_provider and qa_provider not in scored:
        raise ValueError("指定的 CLI 缺少本地档案")
    quota = quota or {}
    usable = {name for name in scored if discoveries.get(name, {}).get("state") == "ready" and quota.get(name) != 0}
    if usable:
        allowed = usable | ({qa_provider} if qa_provider else set())
        scored = {name: profile for name, profile in scored.items() if name in allowed}
    elif len(roles) > 1:
        scored = {name: profile for name, profile in scored.items() if name == qa_provider}
    if len(scored) < len(roles):
        raise ValueError("可用的不同 CLI 不足以完成独立分工；请选择省额度策略，或明确选择需要等待的 CLI。")
    remaining = set(scored)
    pending = list(roles)
    chosen: dict[str, dict] = {}
    auto_qa = mode == "qa" and not qa_provider

    def rank(name: str, kind: str) -> tuple:
        base = (_kind_score(scored[name], kind), scored[name].get("preference", 0), name)
        known = quota.get(name)
        if strategy == "collaborate" and mode == "code":
            return (discoveries.get(name, {}).get("state") == "ready", known != 0) + base
        return (discoveries.get(name, {}).get("state") == "ready", known != 0, kind in scored[name].get("capabilities", []), -float(scored[name].get("cost", 50)), name not in busy, known if known is not None else -1) + base

    while pending:
        pick_role = None
        pick_provider = None
        pick_gap = -float("inf")
        pick_score = -1
        for role, _label, kind in pending:
            candidates = remaining - {qa_provider} if role != "code" and mode == "code" and qa_provider in remaining and any(item[0] == "code" for item in pending) else remaining
            ordered = sorted(candidates or remaining, key=lambda name: rank(name, kind), reverse=True)
            best = ordered[0]
            if qa_provider and role == "code" and qa_provider in remaining:
                best = qa_provider
            best_score = _kind_score(scored[best], kind)
            second = _kind_score(scored[ordered[1]], kind) if len(ordered) > 1 else 0
            gap = best_score - second
            better = gap > pick_gap or (gap == pick_gap and (pick_role is None or CLAIM_ORDER[role] < CLAIM_ORDER[pick_role]))
            if better:
                pick_role = role
                pick_provider = best
                pick_gap = gap
                pick_score = best_score
        remaining.remove(pick_provider)
        chosen[pick_role] = {"provider": pick_provider, "score": pick_score}
        pending = [item for item in pending if item[0] != pick_role]
    stages = []
    for role, label, kind in roles:
        provider = chosen[role]["provider"]
        discovery = discoveries.get(provider) or {}
        ready = discovery.get("state") == "ready"
        reason = f"{label}交给 {NAMES.get(provider, provider)}，本地档案里「{kind}」是 {chosen[role]['score']} 分。"
        if qa_provider:
            reason += "优先明确选择或有效原会话；忙时排队。"
        elif strategy != "collaborate":
            reason += "按可用性、额度和低成本档案选择。"
        if auto_qa:
            if provider in busy:
                reason += "这个 CLI 正忙，排队等它空闲。"
            elif quota.get(provider) is not None:
                reason += f"空闲，剩余额度 {quota[provider]:.0f}%。"
            else:
                reason += "空闲，额度未知，不推算可用额度。"
        stages.append(
            {
                "role": role,
                "label": label,
                "kind": kind,
                "provider": provider,
                "name": NAMES.get(provider, provider),
                "score": chosen[role]["score"],
                "ready": ready,
                "task_id": "",
                "status": "waiting",
                "error": "" if ready else "本机还没找到这个 CLI，开始后这一步会失败，不会改派给别人。",
                "reason": reason,
            }
        )
    idle = [
        {
            "provider": provider,
            "name": NAMES.get(provider, provider),
            "role": "idle",
            "label": "待命",
            "status": "idle",
            "reason": "这次没有分到步骤。",
        }
        for provider in REAL_PROVIDERS
        if provider in remaining or provider not in scored and provider not in {stage["provider"] for stage in stages}
    ]
    # 没启用的也列出来，四个 CLI 始终看得见。
    seen = {stage["provider"] for stage in stages} | {item["provider"] for item in idle}
    for provider in REAL_PROVIDERS:
        if provider in seen:
            continue
        idle.append(
            {
                "provider": provider,
                "name": NAMES.get(provider, provider),
                "role": "idle",
                "label": "未启用",
                "status": "idle",
                "reason": "档案里没有启用。",
            }
        )
    return stages, idle


def _forced_video(profiles: list[dict], discoveries: dict[str, dict]) -> list[dict]:
    stage = _forced_answer("grok", profiles, discoveries)[0]
    stage["role"] = "video"
    stage["label"] = "视频"
    stage["reason"] = "生成视频使用 Grok。"
    return [stage]


def _forced_answer(provider: str, profiles: list[dict], discoveries: dict[str, dict]) -> list[dict]:
    profile = next((item for item in profiles if item.get("provider") == provider), None)
    discovery = discoveries.get(provider) or {}
    ready = discovery.get("state") == "ready"
    return [
        {
            "role": "answer",
            "label": "回答",
            "kind": "问答",
            "provider": provider,
            "name": NAMES.get(provider, provider),
            "score": _kind_score(profile or {}, "问答"),
            "ready": ready,
            "task_id": "",
            "status": "waiting",
            "error": "" if ready else "本机还没找到这个 CLI，开始后这一步会失败，不会改派给别人。",
            "reason": f"管理端指定问答使用 {NAMES.get(provider, provider)}。",
        }
    ]


def _idle_except(chosen: str, profiles: list[dict], discoveries: dict[str, dict]) -> list[dict]:
    idle = []
    enabled = {item.get("provider") for item in profiles if item.get("enabled")}
    for provider in REAL_PROVIDERS:
        if provider == chosen:
            continue
        idle.append(
            {
                "provider": provider,
                "name": NAMES.get(provider, provider),
                "role": "idle",
                "label": "待命" if provider in enabled else "未启用",
                "status": "idle",
                "reason": "问答已由管理端指定。",
            }
        )
    return idle


def _provider_row(stages: list[dict], idle: list[dict]) -> list[dict]:
    by_provider = {}
    for stage in stages:
        by_provider[stage["provider"]] = {
            "provider": stage["provider"],
            "name": stage.get("name") or NAMES.get(stage["provider"], stage["provider"]),
            "label": stage["label"],
            "role": stage["role"],
            "status": stage.get("status") or "waiting",
        }
    for item in idle:
        by_provider.setdefault(
            item["provider"],
            {
                "provider": item["provider"],
                "name": item.get("name") or NAMES.get(item["provider"], item["provider"]),
                "label": item.get("label") or "待命",
                "role": "idle",
                "status": "idle",
            },
        )
    return [by_provider[name] for name in REAL_PROVIDERS if name in by_provider]


def _kind_score(profile: dict, kind: str) -> int:
    raw = profile.get("suitability") or {}
    try:
        return int(raw.get(kind, 0))
    except (TypeError, ValueError):
        return 0


def _source(mode: str, source: str) -> tuple[str, str, str]:
    if mode == "qa":
        return "", "", ""
    if not source or len(source) > 500:
        raise ValueError("改代码需要源码目录，或 http(s) 地址")
    if "\x00" in source or any(ch in source for ch in "\r\n"):
        raise ValueError("源码位置无效")
    parts = urlsplit(source)
    if parts.scheme in {"http", "https"} and parts.netloc:
        return source, "url", ""
    path = Path(source)
    if path.is_absolute() and path.is_dir():
        return str(path), "dir", str(path)
    raise ValueError("源码位置要是已经存在的目录，或 http(s) 地址")


def media_file(store: Store, owner: str, job_id: str, name: str) -> Path:
    if not re.fullmatch(r"[\w.-]{1,80}", name) or name.startswith("."):
        raise ValueError("文件名无效")
    job = next((item for item in _load(store) if item["id"] == job_id and item.get("owner") == owner), None)
    if job is None:
        raise ValueError("没有这张工单")
    folder = Path(job.get("cwd") or "")
    path = (folder / name).resolve()
    if not folder.is_dir() or folder.resolve() not in path.parents or not path.is_file():
        raise ValueError("没有这个文件")
    if path.suffix.lower() not in {".mp4", ".webm", ".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        raise ValueError("不能查看这个文件")
    return path


def _store_images(store: Store, images: list) -> tuple[str, list[str]]:
    if not isinstance(images, list) or not images:
        raise ValueError("请至少添加一张图片")
    if len(images) > 8:
        raise ValueError("一次最多 8 张图片")
    folder = store.data_dir / "uploads" / str(uuid.uuid4())
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for index, item in enumerate(images, start=1):
        if not isinstance(item, dict):
            raise ValueError("图片格式无效")
        raw = _decode_image(str(item.get("data") or ""))
        suffix = _image_suffix(raw)
        name = f"{index}{suffix}"
        (folder / name).write_bytes(raw)
        names.append(name)
    return str(folder), names


def _decode_image(data: str) -> bytes:
    if data.startswith("data:"):
        data = data.split(",", 1)[-1]
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("图片内容无效") from exc
    if not raw or len(raw) > 4_000_000:
        raise ValueError("单张图片不能超过 4MB")
    return raw


def _image_suffix(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return ".gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("只接受 jpg、png、webp 或 gif")


_SHOT = re.compile(r"^\d+$")


def _video_names(folder: str) -> list[str]:
    """只把最后成片发给用户，不发 1.mp4、2.mp4 这种中间镜头。"""
    path = Path(folder) if folder else None
    if path is None or not path.is_dir():
        return []
    files = [item for item in path.iterdir() if item.is_file() and item.suffix.lower() in {".mp4", ".webm"} and item.stat().st_size >= 1000]
    named = [item for item in files if not _SHOT.fullmatch(item.stem)]
    pool = named or files
    if not pool:
        return []
    chosen = max(pool, key=lambda item: (item.stat().st_mtime, item.stat().st_size))
    _faststart(chosen)
    return [chosen.name]


def _top_boxes(data: bytes) -> list[tuple[bytes, int, int]]:
    boxes = []
    index = 0
    while index + 8 <= len(data):
        size = int.from_bytes(data[index : index + 4], "big")
        header = 8
        if size == 1 and index + 16 <= len(data):
            size = int.from_bytes(data[index + 8 : index + 16], "big")
            header = 16
        elif size == 0:
            size = len(data) - index
        if size < header or index + size > len(data):
            break
        boxes.append((data[index + 4 : index + 8], index, size))
        index += size
    return boxes


def _shift_chunk_offsets(moov: bytearray, delta: int) -> None:
    def walk(start: int, end: int) -> None:
        index = start
        while index + 8 <= end:
            size = int.from_bytes(moov[index : index + 4], "big")
            kind = bytes(moov[index + 4 : index + 8])
            header = 8
            if size == 1 and index + 16 <= end:
                size = int.from_bytes(moov[index + 8 : index + 16], "big")
                header = 16
            if size < header or index + size > end:
                return
            if kind in {b"moov", b"trak", b"mdia", b"minf", b"stbl"}:
                walk(index + header, index + size)
            elif kind in {b"stco", b"co64"}:
                width = 8 if kind == b"co64" else 4
                count = int.from_bytes(moov[index + header + 4 : index + header + 8], "big")
                cursor = index + header + 8
                for _ in range(count):
                    value = int.from_bytes(moov[cursor : cursor + width], "big") + delta
                    moov[cursor : cursor + width] = value.to_bytes(width, "big")
                    cursor += width
            index += size

    walk(0, len(moov))


def _faststart(path: Path) -> None:
    """把 moov 挪到 mdat 前面，手机不用下完整文件就能出画面。"""
    try:
        data = path.read_bytes()
    except OSError:
        return
    boxes = _top_boxes(data)
    moov = next((item for item in boxes if item[0] == b"moov"), None)
    mdat = next((item for item in boxes if item[0] == b"mdat"), None)
    if moov is None or mdat is None or moov[1] < mdat[1]:
        return
    moved = bytearray(data[moov[1] : moov[1] + moov[2]])
    _shift_chunk_offsets(moved, len(moved))
    parts: list[bytes] = []
    for kind, start, size in boxes:
        if kind == b"moov":
            continue
        if kind == b"mdat":
            parts.append(bytes(moved))
        parts.append(data[start : start + size])
    target = path.with_suffix(path.suffix + ".fast")
    target.write_bytes(b"".join(parts))
    target.replace(path)


def _job_log(store: Store, job: dict) -> str:
    chunks = []
    for stage in job.get("stages") or []:
        task_id = stage.get("task_id") or ""
        if task_id:
            chunks.append(_read_log(store, task_id))
    return "\n".join(chunks)


def _publish_videos(folder: str, log: str) -> None:
    """把已经生成的视频复制到工单目录，聊天记录才能发给用户。"""
    dest = Path(folder) if folder else None
    if dest is None or not dest.is_dir():
        return
    sources: list[Path] = []
    shots: list[Path] = []
    for match in re.findall(r"[A-Za-z]:\\(?:[^\"'\r\n<>|]+)\\[^\"'\r\n<>|]+\.(?:mp4|webm)", log, flags=re.IGNORECASE):
        sources.append(Path(match))
    session_root = Path.home() / ".grok" / "sessions" / quote(str(dest), safe="")
    if session_root.is_dir():
        shots = [item for item in session_root.glob("*/videos/*.mp4") if item.is_file() and not _SHOT.fullmatch(item.stem)]
        if not shots:
            numbered = [item for item in session_root.glob("*/videos/*.mp4") if item.is_file() and _SHOT.fullmatch(item.stem)]
            if numbered:
                shots = [max(numbered, key=lambda item: int(item.stem))]
        sources.extend(shots)
    existing = {item.name for item in dest.iterdir() if item.is_file()}
    if any(not _SHOT.fullmatch(Path(name).stem) and Path(name).suffix.lower() == ".mp4" for name in existing):
        return
    for src in sources:
        if not src.is_file() or src.stat().st_size < 1000 or src.parent == dest:
            continue
        if _SHOT.fullmatch(src.stem) and src not in shots:
            continue
        target = dest / ("video.mp4" if _SHOT.fullmatch(src.stem) else src.name)
        if target.name in existing:
            continue
        shutil.copyfile(src, target)
        existing.add(target.name)


def _wants_video(prompt: str) -> bool:
    """只有明确要生成视频时才做视频。分析、看图、提问都保持问答。"""
    text = re.sub(r"\s+", "", prompt)
    text = re.sub(r"(不要|别|不需要|无需|不用).{0,4}(生成|制作|做成|做).{0,8}(视频|动画)", "", text)
    return bool(re.search(r"(生成|制作|做成|变成|转成|做个|做一个|出个|拍个).*(视频|动画)|图生视频", text))


_CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _video_duration(prompt: str) -> int:
    """从描述里读时长，工具只接受 1–15 秒；没写就用 6。"""
    text = re.sub(r"\s+", "", prompt)
    match = re.search(r"(\d{1,2})\s*秒", text)
    if match:
        return max(1, min(15, int(match.group(1))))
    match = re.search(r"([一二两三四五六七八九十零〇]{1,3})\s*秒", text)
    if match:
        raw = match.group(1)
        if raw == "十":
            value = 10
        elif raw.startswith("十"):
            value = 10 + _CN_NUM.get(raw[1], 0)
        elif raw.endswith("十") and len(raw) == 2:
            value = _CN_NUM.get(raw[0], 0) * 10
        elif "十" in raw:
            left, _, right = raw.partition("十")
            value = _CN_NUM.get(left, 1) * 10 + _CN_NUM.get(right, 0)
        else:
            value = _CN_NUM.get(raw, 6)
        return max(1, min(15, value))
    return 6


def _title(prompt: str) -> str:
    line = prompt.splitlines()[0].strip()
    return line[:40] or "未命名"


def _enqueue(store: Store, job: dict, index: int, previous: str) -> None:
    stage = job["stages"][index]
    if job.get("session_id"):
        from autowork.sessions import get
        get(store, job["session_id"], job.get("owner", ""))
        # 原生续接/最新会话摘要已经管理前序结果，不再重复粘贴阶段日志。
        previous = ""
    prompt = _prompt(job, stage, previous)
    cwd = job.get("cwd") or ""
    sandbox = "workspace-write" if stage["role"] == "code" and job.get("source_kind") == "dir" else "read-only"
    claude_permission = "acceptEdits" if stage["role"] == "code" else "plan"
    spec = clean_task(
        {
            "title": f"{job['title']} · {stage['label']}",
            "prompt": prompt,
            "kind": stage["kind"],
            "complexity": "中",
            "provider": stage["provider"],
            "timeout_sec": store.settings()["default_timeout_sec"],
            "cwd": cwd,
            "codex_sandbox": sandbox,
            "claude_permission": claude_permission,
        },
        store.settings(),
        store.data_dir,
    )
    decision = route(spec, store.profiles(), store.settings(), discover_all(store.settings()))
    task = store.insert_task(
        {
            **spec,
            "provider": decision["provider"],
            "model": decision["model"],
            "profile_id": decision["profile_id"],
            "mock": False,
            "fixture_mode": None,
            "detail": {
                "job_id": job["id"],
                "user_goal": job["prompt"],
                "queue_order": job.get("queue_order", 0),
                "stage_index": index,
                "source": job.get("source", ""),
                "handoff_chars": len(previous),
                "prompt_without_handoff": _prompt(job, stage, ""),
                "session_id": job.get("session_id", ""),
                "session_owner": job.get("owner", ""),
                "session_generation": job.get("session_generation", 0),
                "role": stage["role"],
                "routing": decision,
                "warnings": decision.get("warnings") or [],
                "claude_permission": claude_permission,
                "grok_verbatim": False,
                "grok_video": stage["role"] == "video",
                "grok_images": bool(job.get("images")) and stage["role"] != "video",
            },
        }
    )
    stage["task_id"] = task["id"]
    stage["status"] = "queued"
    if not job.get("queue_order"):
        job["queue_order"] = task["seq"]
        detail = dict(task["detail"], queue_order=task["seq"])
        store.update_detail(task["id"], detail)


def _prompt(job: dict, stage: dict, previous: str) -> str:
    ask = job["prompt"]
    if job["mode"] == "video":
        names = "、".join(job.get("images") or [])
        seconds = _video_duration(ask)
        return (
            "只调用一次 reference_to_video，成功后立刻结束。"
            "不要再调用，不要复制、重命名或读取视频。工具会自己保存文件。\n"
            f"描述：{ask}\n"
            f"图片：{names}。第一张作为 first_frame，其余作为 images。"
            f"aspect_ratio 用 9:16，duration 必须用 {seconds}，不要改成别的秒数。"
        )
    if job["mode"] == "qa" and job.get("images"):
        names = "、".join(job["images"])
        return (
            "请看当前目录里的图片，用简体中文直接回答。"
            "不要生成视频，不要调用 reference_to_video。\n"
            f"图片：{names}\n\n"
            f"问题：\n{ask}"
        )
    if job["mode"] == "qa":
        return f"请用简体中文直接回答客户。不要写工具调用过程。\n\n客户的问题：\n{ask}"
    where = job["source"] or "未提供"
    if stage["role"] == "plan":
        return (
            f"你只负责规划，不要改文件。\n仓库：{where}\n\n客户要求：\n{ask}\n\n"
            "请写出要改哪些地方、每一步做什么、有什么风险。"
        )
    if stage["role"] == "code":
        return (
            f"请完成本轮代码任务。\n仓库：{where}\n\n客户要求：\n{ask}\n\n前序结果：\n{previous or '如有前序结果，以注入的会话摘要为准。'}\n\n"
            "请复用现有实现直接修改，完成必要自查与定向验证，报告结果。不要调用其他模型或代理。"
        )
    return (
        f"你只负责审查，不要再改文件。\n仓库：{where}\n\n客户要求：\n{ask}\n\n前面的结果：\n{previous or '以注入的会话摘要和当前代码为准。'}\n\n"
        "请给客户一个结论：通过，或者不通过。不通过就列出必须改的问题。"
    )


def _previous_text(store: Store, job: dict) -> str:
    chunks = []
    for stage in job["stages"]:
        if stage.get("status") != "succeeded":
            continue
        text = _stage_text(store, stage)
        if text:
            chunks.append(f"{stage['label']}：\n{text}")
    from autowork.memory import clean
    return clean("\n\n".join(chunks), 1000)


def _stage_text(store: Store, stage: dict | None) -> str:
    if not stage or not stage.get("task_id"):
        return ""
    return customer_text(_read_log(store, stage["task_id"]))


def _read_log(store: Store, task_id: str) -> str:
    path = store.log_path(task_id)
    if not path.exists():
        return ""
    data = path.read_bytes()
    if len(data) > 400_000:
        data = data[:120_000] + b"\n" + data[-120_000:]
    return data.decode("utf-8", errors="replace")


def customer_text(log: str) -> str:
    """优先用最终答复。没有最终答复时，再把流式碎片按顺序拼上。"""
    finals: list[str] = []
    deltas: list[str] = []
    plain: list[str] = []
    for raw in log.splitlines():
        line = re.sub(r"^〔.〕", "", raw).strip()
        if not line or _blob(line):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            if not line.startswith("{") and not line.startswith("["):
                plain.append(line)
            continue
        if not isinstance(obj, dict):
            continue
        final = _final_answer(obj)
        if final:
            finals.append(final)
            continue
        piece = _stream_piece(obj)
        if piece:
            deltas.append(piece)
    if finals:
        text = finals[-1]
    elif deltas:
        text = "".join(deltas)
    else:
        text = "\n".join(plain)
    text = text.strip()
    if len(text) > 8000:
        text = text[-8000:]
    return text


def _final_answer(obj: dict) -> str:
    result = obj.get("result")
    if isinstance(result, str) and result.strip():
        return result.strip()
    if isinstance(result, dict):
        for key in ("response", "text", "output"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    message = obj.get("message")
    if isinstance(message, dict) and obj.get("type") in {"result", "assistant"}:
        text = _content_text(message.get("content"))
        if text and obj.get("type") == "result":
            return text
    return ""


def _blob(line: str) -> bool:
    if len(line) > 4000:
        return True
    compact = re.sub(r"\s+", "", line)
    return len(compact) > 180 and re.fullmatch(r"[A-Za-z0-9+/=]+", compact) is not None


def _stream_piece(obj: dict) -> str:
    if obj.get("type") == "text" and isinstance(obj.get("data"), str):
        return "" if _blob(obj["data"]) else obj["data"]
    step = obj.get("step_update")
    if isinstance(step, dict):
        delta = step.get("text_delta")
        if isinstance(delta, str):
            return delta
    for key in ("text_delta", "delta"):
        value = obj.get(key)
        if isinstance(value, str):
            return value
    message = obj.get("message")
    if isinstance(message, dict):
        return _content_text(message.get("content"))
    return ""


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _current(stages: list[dict]) -> dict | None:
    for stage in stages:
        if stage.get("status") in {"running", "queued"}:
            return stage
    for stage in reversed(stages):
        if stage.get("task_id"):
            return stage
    return stages[0] if stages else None


def _load(store: Store) -> list[dict]:
    raw = store.get_kv("jobs")
    if not raw:
        return []
    data = json.loads(raw)
    return data if isinstance(data, list) else []


def _store(store: Store, jobs: list[dict]) -> None:
    store.set_kv("jobs", json.dumps(jobs[:40], ensure_ascii=False))


def _save_new(store: Store, job: dict) -> None:
    with store.lock, _LOCK:
        jobs = _load(store)
        jobs.insert(0, job)
        _store(store, jobs)
