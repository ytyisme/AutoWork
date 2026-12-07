"""校验设置和新建任务。丢掉不认识的字段，拒绝回退和强制开关。"""

from __future__ import annotations

import os
from pathlib import Path

from autowork.config import (
    REAL_PROVIDERS,
    COMPLEXITIES,
    FIXTURE_MODES,
    KINDS,
    PROVIDERS,
    PUBLIC_FIXTURE_MODES,
    clone_settings,
)
from autowork.discover import _clean_args, _clean_env
from autowork.routing import _model_ok

# adapters.OUTPUTS is the source of truth; re-export via config would cycle.
from autowork.adapters import OUTPUTS as ADAPTER_OUTPUTS


def apply_settings(current: dict, patch: dict) -> dict:
    if not isinstance(patch, dict):
        raise ValueError("设置必须是对象")
    _reject_control_keys(patch)
    merged = clone_settings()
    # 以当前值为底，再用本次请求覆盖已知字段。
    _overlay(merged, current)
    _overlay(merged, patch)
    merged["concurrency"] = _int(merged["concurrency"], 1, 4, "并发")
    merged["default_timeout_sec"] = _int(merged["default_timeout_sec"], 1, 7200, "默认超时")
    merged["max_log_bytes"] = _int(merged["max_log_bytes"], 4096, 2_000_000, "日志上限")
    merged["max_tasks"] = _int(merged["max_tasks"], 10, 2000, "历史条数")
    merged["max_events_per_task"] = _int(merged["max_events_per_task"], 20, 2000, "事件条数")
    merged["cmd_exe_fallback"] = bool(merged["cmd_exe_fallback"])
    merged["windows_hints_enabled"] = bool(merged["windows_hints_enabled"])
    if merged["child_encoding"] not in {"utf-8", "gb18030"}:
        raise ValueError("子进程编码只接受 utf-8 或 gb18030")
    weights = merged["routing_weights"]
    if not isinstance(weights, dict):
        raise ValueError("路由权重无效")
    cleaned_weights = {}
    for key in ("suitability", "complexity", "preference"):
        try:
            value = float(weights.get(key, 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("路由权重无效") from exc
        if value < 0:
            raise ValueError("路由权重不能为负")
        cleaned_weights[key] = value
    if sum(cleaned_weights.values()) <= 0:
        raise ValueError("路由权重之和必须大于 0")
    merged["routing_weights"] = cleaned_weights
    if merged.get("strategy", "economy") not in {"economy", "balanced", "collaborate"}:
        raise ValueError("策略无效")
    qa_provider = str(merged.get("qa_provider") or "")
    if qa_provider and qa_provider not in REAL_PROVIDERS:
        raise ValueError("问答 CLI 无效")
    merged["qa_provider"] = qa_provider
    providers = {}
    incoming = merged["providers"] if isinstance(merged["providers"], dict) else {}
    for name, base in clone_settings()["providers"].items():
        raw = incoming.get(name) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{name} 的设置无效")
        _reject_control_keys(raw)
        item = dict(base)
        item["executable"] = str(raw.get("executable") or "")
        item["executable_args"] = _clean_args(raw.get("executable_args") or [])
        item["wrapper"] = str(raw.get("wrapper") or "")
        item["extra_env"] = _clean_env(raw.get("extra_env") or {})
        if "output_format" in base:
            output = str(raw.get("output_format") or base["output_format"])
            if output not in ADAPTER_OUTPUTS[name]:
                raise ValueError(f"{name} 的输出格式无效")
            item["output_format"] = output
        if name == "grok":
            item["no_auto_update"] = bool(raw.get("no_auto_update", True))
            item["allow_unverified_usage_probe"] = bool(raw.get("allow_unverified_usage_probe", False))
        if name == "agy":
            item["allow_unverified_usage_probe"] = bool(raw.get("allow_unverified_usage_probe", False))
        if name == "cursor":
            item["trust_workspace"] = bool(raw.get("trust_workspace", False))
        providers[name] = item
    merged["providers"] = providers
    return merged


def clean_task(body: dict, settings: dict, data_dir: Path, *, allow_internal_modes: bool = False) -> dict:
    if not isinstance(body, dict):
        raise ValueError("任务必须是对象")
    _reject_control_keys(body)
    title = str(body.get("title") or "").strip()
    prompt = str(body.get("prompt") or "")
    if not title or len(title) > 200:
        raise ValueError("标题需要 1 到 200 个字符")
    if not prompt.strip() or len(prompt) > 100_000:
        raise ValueError("提示词不能为空，且不超过 10 万字符")
    if "\x00" in prompt or "\x00" in title:
        raise ValueError("标题或提示词含有空字节")
    kind = body.get("kind")
    complexity = body.get("complexity")
    if kind not in KINDS:
        raise ValueError("任务类型无效")
    if complexity not in COMPLEXITIES:
        raise ValueError("复杂度无效")
    provider = str(body.get("provider") or "")
    if provider and provider not in PROVIDERS:
        raise ValueError("供应商无效")
    model = str(body.get("model") or "")
    if model and not _model_ok(model):
        raise ValueError("模型名只允许字母、数字和 . _ : @ / -")
    timeout = body.get("timeout_sec")
    if timeout in (None, ""):
        timeout = settings["default_timeout_sec"]
    timeout = _int(timeout, 1, 7200, "超时")
    cwd = str(body.get("cwd") or "").strip()
    if cwd:
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise ValueError("工作目录必须是已经存在的绝对路径")
    codex_sandbox = str(body.get("codex_sandbox") or "read-only")
    if codex_sandbox not in {"read-only", "workspace-write"}:
        raise ValueError("Codex 沙箱只能是 read-only 或 workspace-write")
    agy_sandbox = bool(body.get("agy_sandbox") or False)
    claude_permission = str(body.get("claude_permission") or "plan")
    if claude_permission not in {"plan", "acceptEdits"}:
        raise ValueError("Claude 权限模式只能是 plan 或 acceptEdits")
    modes = FIXTURE_MODES if allow_internal_modes else PUBLIC_FIXTURE_MODES
    fixture_mode = str(body.get("fixture_mode") or "success")
    if fixture_mode not in modes and fixture_mode not in FIXTURE_MODES:
        raise ValueError("夹具模式无效")
    if fixture_mode not in PUBLIC_FIXTURE_MODES and not allow_internal_modes:
        raise ValueError("这个夹具模式只供内部测试")
    ready = str(body.get("fixture_ready") or "")
    release = str(body.get("fixture_release") or "")
    if (ready or release) and provider != "fixture":
        raise ValueError("只有夹具可以带就绪文件")
    for marker in (ready, release):
        if marker and not _marker_allowed(marker, data_dir):
            raise ValueError("夹具标记文件必须位于数据目录或系统临时目录")
    seconds = body.get("fixture_seconds")
    if seconds in (None, ""):
        seconds = None
    else:
        seconds = _int(seconds, 1, 120, "夹具秒数")
    return {
        "title": title,
        "prompt": prompt,
        "kind": kind,
        "complexity": complexity,
        "provider": provider,
        "model": model,
        "timeout_sec": timeout,
        "cwd": cwd,
        "codex_sandbox": codex_sandbox,
        "agy_sandbox": agy_sandbox,
        "claude_permission": claude_permission,
        "fixture_mode": fixture_mode,
        "fixture_ready": ready,
        "fixture_release": release,
        "fixture_seconds": seconds,
    }


def _marker_allowed(raw: str, data_dir: Path) -> bool:
    if not os.path.isabs(raw):
        return False
    path = Path(raw).resolve()
    roots = [Path(data_dir).resolve(), Path(os.getenv("TMPDIR") or os.getenv("TEMP") or "/tmp").resolve()]
    import tempfile

    roots.append(Path(tempfile.gettempdir()).resolve())
    return any(path == root or root in path.parents for root in roots)


def _overlay(target: dict, incoming: dict) -> None:
    if not isinstance(incoming, dict):
        return
    for key, value in incoming.items():
        if key not in target:
            continue
        if isinstance(target[key], dict) and isinstance(value, dict) and key == "providers":
            for name, item in value.items():
                if name in target[key] and isinstance(item, dict):
                    target[key][name].update(item)
        elif isinstance(target[key], dict) and isinstance(value, dict):
            target[key].update(value)
        else:
            target[key] = value


def _reject_control_keys(body: dict) -> None:
    for key in body:
        lowered = str(key).lower()
        if any(word in lowered for word in ("fallback", "force", "yolo", "danger", "bypass")):
            raise ValueError("不接受回退或绕过批准的字段。任务一旦开始，失败后不会自动重跑。")


def _int(value, low: int, high: int, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数") from exc
    if not low <= number <= high:
        raise ValueError(f"{label}必须在 {low} 到 {high} 之间")
    return number
