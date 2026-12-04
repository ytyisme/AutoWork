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


def assignment_view(store: Store, mode: str) -> dict:
    settings = store.settings()
    stages, idle = assign(mode, store.profiles(), discover_all(settings), settings.get("qa_provider") or "")
    return {"mode": mode, "stages": stages, "idle": idle, "providers": _provider_row(stages, idle), "qa_provider": settings.get("qa_provider") or ""}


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
    if images and mode == "qa" and _wants_video(prompt):
        mode = "video"
    names: list[str] = []
    if images or mode == "video":
        cwd, names = _store_images(store, images)
        source, source_kind = cwd, "dir"
    else:
        source, source_kind, cwd = _source(mode, str(body.get("source") or "").strip())
    settings = store.settings()
    qa_provider = "grok" if mode == "qa" and names else (settings.get("qa_provider") or "")
    stages, idle = assign(mode, store.profiles(), discover_all(settings), qa_provider)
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
    }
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
    with _LOCK:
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
    with _LOCK:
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
    view.pop("cwd", None)
    return view


def assign(mode: str, profiles: list[dict], discoveries: dict[str, dict], qa_provider: str = "") -> tuple[list[dict], list[dict]]:
    roles = ROLE_KIND.get(mode)
    if not roles:
        raise ValueError("请选择问答或改代码")
    if mode == "video":
        return _forced_video(profiles, discoveries), _idle_except("grok", profiles, discoveries)
    if mode == "qa" and qa_provider:
        if qa_provider not in REAL_PROVIDERS:
            raise ValueError("问答 CLI 无效")
        return _forced_answer(qa_provider, profiles, discoveries), _idle_except(qa_provider, profiles, discoveries)
    scored: dict[str, dict] = {}
    for provider in REAL_PROVIDERS:
        profile = next((item for item in profiles if item.get("provider") == provider and item.get("enabled")), None)
        if profile is None:
            continue
        scored[provider] = profile
    if len(scored) < len(roles):
        raise ValueError("启用的 CLI 不够分配这些步骤")
    remaining = set(scored)
    pending = list(roles)
    chosen: dict[str, dict] = {}
    while pending:
        pick_role = None
        pick_provider = None
        pick_gap = -1
        pick_score = -1
        for role, _label, kind in pending:
            ordered = sorted(remaining, key=lambda name: (_kind_score(scored[name], kind), scored[name].get("preference", 0), name), reverse=True)
            best = ordered[0]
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
                "reason": f"{label}交给 {NAMES.get(provider, provider)}，本地档案里「{kind}」是 {chosen[role]['score']} 分。",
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


def _title(prompt: str) -> str:
    line = prompt.splitlines()[0].strip()
    return line[:40] or "未命名"


def _enqueue(store: Store, job: dict, index: int, previous: str) -> None:
    stage = job["stages"][index]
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


def _prompt(job: dict, stage: dict, previous: str) -> str:
    ask = job["prompt"]
    if job["mode"] == "video":
        names = "、".join(job.get("images") or [])
        return (
            "只调用一次 reference_to_video，成功后立刻结束。"
            "不要再调用，不要复制、重命名或读取视频。工具会自己保存文件。\n"
            f"描述：{ask}\n"
            f"图片：{names}。第一张作为 first_frame，其余作为 images。"
            "aspect_ratio 用 9:16，duration 用 6。"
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
            f"你只负责按计划改代码。\n仓库：{where}\n\n客户要求：\n{ask}\n\n规划：\n{previous or '（没有规划文字）'}\n\n"
            "请直接改这个仓库。"
        )
    return (
        f"你只负责审查，不要再改文件。\n仓库：{where}\n\n客户要求：\n{ask}\n\n前面的结果：\n{previous or '（没有前序文字）'}\n\n"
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
    return "\n\n".join(chunks)[-8000:]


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
    with _LOCK:
        jobs = _load(store)
        jobs.insert(0, job)
        _store(store, jobs)
