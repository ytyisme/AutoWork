"""版本、登录和配额探测。

登录探测只调用文档里的只读状态命令。配额没有稳定来源时保持未知，
不编造剩余额度和重置时间。可能计费的命令必须手动确认后才运行。
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone

from autowork.adapters import command_argv
from autowork.config import REAL_PROVIDERS, SHARED_QUOTA, STALE_AFTER_SEC
from autowork.discover import discover
from autowork.events import redact
from autowork.process import child_env, kill_tree, spawn
from autowork.safety import assert_no_bypass

_LOCK = threading.Lock()
# 定期探测每 30 分钟一次，额度数字最多信 60 分钟。
USAGE_MAX_AGE_SEC = 60 * 60

SOURCES = {
    "agy_version": "可执行文件 --version。不发送提示词。",
    "grok_version": "官方子命令 grok version。不发送提示词。",
    "cursor_version": "文档中的 --version。不发送提示词。",
    "codex_version": "可执行文件 --version。不发送提示词。",
    "claude_version": "本机 claude.exe --version。不发送提示词。",
    "cursor_auth": "https://cursor.com/docs/cli/reference/authentication 与 parameters：agent status --format json。只读。",
    "codex_auth": "https://learn.chatgpt.com/docs/developer-commands ：codex login status。只读，退出码 0 表示已有登录。",
    "claude_auth": "本机 claude auth status。只读，不发起登录。",
    "agy_auth": "本次核对的 Headless 文档没有单独的非交互登录状态命令。不发送提示词去试探。",
    "grok_auth": "本次核对的 CLI Reference 没有只读 whoami。grok login 会开始登录，因此不运行。",
    "agy_usage": "https://antigravity.google/docs/cli/headless 说明 /usage 由 CLI 自己回答，并建议单独执行 agy -p /usage。该页没有把 JSON 配额结构写成稳定、保证不计费的接口。",
    "grok_usage": "本机 Grok 1.0.100 usage --help 已确认 usage --json 参数；实际读取需要 CLI 后台服务。默认不增加自动探测，不为探测启动后台服务；无有效采样时额度未知。",
    "cursor_usage": "公开文档有交互式 /usage，没有稳定的非交互账户配额接口。",
    "codex_usage": "交互式 /usage 不是独立稳定命令。不使用实验性 app-server，也不读取 cookies。",
    "claude_usage": "没有把交互式用量命令当成稳定的非交互配额接口。不发送提示词。",
}


class ProbeBusy(RuntimeError):
    pass


def quota_view(provider: str, store) -> dict:
    """账户配额和本地估计分开。没有采样就不填数字。"""
    local = store.local_estimate(provider if provider != "fixture" else "fixture")
    if provider == "fixture":
        return {
            "provider": provider,
            "account": {
                "state": "not_applicable",
                "summary": "夹具没有账户，也没有配额。",
                "source": "本地夹具",
                "sampled_at": None,
                "stale": None,
                "mock": True,
            },
            "local_estimate": local,
        }
    saved = _load(store, provider, "usage")
    if provider in {"cursor", "codex", "claude"}:
        account = {
            "state": "unknown",
            "summary": "没有已确认的稳定非交互账户配额接口，所以这里保持未知。",
            "source": SOURCES[f"{provider}_usage"],
            "sampled_at": None,
            "stale": None,
            "mock": False,
        }
        return {"provider": provider, "account": account, "local_estimate": local}
    if not saved:
        return {
            "provider": provider,
            "account": {
                "state": "needs_validation",
                "summary": "有一个未完全文档化的命令可以手动探测。默认不运行，也不显示剩余额度。",
                "source": SOURCES[f"{provider}_usage"],
                "sampled_at": None,
                "stale": None,
                "mock": False,
            },
            "local_estimate": local,
        }
    account = dict(saved)
    account["stale"] = _is_stale(saved.get("sampled_at"))
    account["mock"] = False
    return {"provider": provider, "account": account, "local_estimate": local}


def tool_status(provider: str, settings: dict, store) -> dict:
    found = discover(provider, settings)
    safe = dict(found)
    safe["env"] = _redact_env(found.get("env") or {})
    safe["version"] = _load(store, provider, "version")
    safe["auth"] = _load(store, provider, "auth")
    safe["quota"] = quota_view(provider, store)
    return safe


def run_safe_samples(settings: dict, store, stop: threading.Event | None = None) -> dict:
    """采样版本和受支持的登录状态。不跑配额命令，也不发送提示词。

    stop 置位后不再启动下一条命令。已经启动的那条会在轮询里结束。
    """
    samples = []
    for provider in REAL_PROVIDERS:
        for kind in ("version", "auth"):
            if stop is not None and stop.is_set():
                return {
                    "samples": samples,
                    "usage": "未运行配额命令，也没有发送提示词。服务正在关闭，剩余采样没有启动。",
                }
            samples.append(run_probe(provider, kind, settings, store, stop=stop))
    return {
        "samples": samples,
        "usage": "未运行配额命令，也没有发送提示词。账户配额仍保持未知或需验证。",
    }


def run_probe(
    provider: str,
    kind: str,
    settings: dict,
    store,
    *,
    confirm_unverified: bool = False,
    stop: threading.Event | None = None,
) -> dict:
    if provider not in {*REAL_PROVIDERS, "fixture"}:
        raise ValueError("供应商无效")
    if kind not in {"version", "auth", "usage"}:
        raise ValueError("探测类型无效")
    if stop is not None and stop.is_set():
        return _static(provider, kind, "unknown", "服务正在关闭", "没有运行命令。")
    if not _LOCK.acquire(blocking=False):
        raise ProbeBusy("已有探测在进行")
    try:
        if stop is not None and stop.is_set():
            return _static(provider, kind, "unknown", "服务正在关闭", "没有运行命令。")
        result = _run(provider, kind, settings, confirm_unverified, stop)
        store.set_kv(_key(provider, kind), json.dumps(result, ensure_ascii=False))
        return result
    finally:
        _LOCK.release()


def _run(provider: str, kind: str, settings: dict, confirm_unverified: bool, stop: threading.Event | None = None) -> dict:
    if provider == "fixture":
        return {
            "provider": provider,
            "kind": kind,
            "state": "not_applicable",
            "mock": True,
            "summary": "夹具没有版本、登录或账户配额。这个结果不是供应商数据。",
            "source": "本地夹具",
            "sampled_at": _now(),
            "stale_after_sec": STALE_AFTER_SEC,
        }
    if kind == "auth" and provider in {"agy", "grok"}:
        return _static(provider, kind, "unknown", SOURCES[f"{provider}_auth"], "没有运行命令。登录状态保持未知。")
    if kind == "usage" and provider in {"cursor", "codex", "claude"}:
        return _static(provider, kind, "unknown", SOURCES[f"{provider}_usage"], "没有运行命令。账户配额保持未知。")
    if kind == "usage" and provider in {"agy", "grok"}:
        allowed = bool(settings["providers"][provider].get("allow_unverified_usage_probe"))
        if not allowed or not confirm_unverified:
            raise ValueError("这个配额命令尚未被官方文档完全确认。请先在设置里允许，并在本次请求中再次确认。默认不会运行。")
    found = discover(provider, settings)
    if found["state"] != "ready" or not found["exists"]:
        return _static(provider, kind, "missing", "本机路径探测", "没有可执行文件，所以没有运行命令。")
    args = _args(provider, kind)
    argv = command_argv(found, args)
    assert_no_bypass(argv, "__autowork_probe_has_no_prompt__")
    timeout = 20 if kind == "usage" else 10
    return _capture(provider, kind, argv, found.get("env") or {}, timeout, stop)


def _args(provider: str, kind: str) -> list[str]:
    if kind == "version":
        if provider == "grok":
            return ["version"]
        return ["--version"]
    if kind == "auth" and provider == "cursor":
        return ["status", "--format", "json"]
    if kind == "auth" and provider == "codex":
        return ["login", "status"]
    if kind == "auth" and provider == "claude":
        return ["auth", "status", "--json"]
    if kind == "usage" and provider == "agy":
        return ["-p", "/usage", "--output-format", "json"]
    if kind == "usage" and provider == "grok":
        return ["usage", "--json"]
    raise ValueError("没有可用的探测命令")


def _capture(provider: str, kind: str, argv: list[str], env: dict, timeout: int, stop: threading.Event | None = None) -> dict:
    source = SOURCES.get(f"{provider}_{kind}", "本地命令")
    try:
        proc = spawn(argv, env=child_env(env), cwd=None)
    except OSError as exc:
        return _static(provider, kind, "error", source, f"无法启动：{exc}")
    deadline = time.monotonic() + timeout
    timed_out = False
    while proc.poll() is None:
        if stop is not None and stop.is_set():
            timed_out = True
            kill_tree(proc.pid)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            kill_tree(proc.pid)
            break
        time.sleep(0.05)
    try:
        out, err = proc.communicate(timeout=3)
    except Exception:
        kill_tree(proc.pid)
        out, err = b"", b""
    text = redact((out or b"").decode("utf-8", errors="replace"))
    err_text = redact((err or b"").decode("utf-8", errors="replace"))
    combined = (text + "\n" + err_text).strip()
    if timed_out:
        summary = "命令超时。已结束 AutoWork 启动的进程树。未知的后台守护进程不会被自动清理，也没有为了探测去启动它。"
        state = "unknown"
    elif kind == "version":
        state = "reported" if combined else "unknown"
        summary = combined.splitlines()[0] if combined else "命令没有输出，版本未知。"
    elif kind == "auth":
        state, summary = _auth_summary(provider, proc.returncode, combined)
    else:
        state, summary, extra = _usage_summary(provider, proc.returncode, text, err_text)
        result = _base(provider, kind, state, source, summary)
        result["exit_code"] = proc.returncode
        result["output"] = combined[:2000]
        result.update(extra)
        return result
    result = _base(provider, kind, state, source, summary)
    result["exit_code"] = proc.returncode
    result["output"] = combined[:2000]
    if kind == "usage":
        result["warning"] = "这次探测是手动触发的，不能当成持续有效的配额。"
    return result


def _auth_summary(provider: str, code: int | None, text: str) -> tuple[str, str]:
    if provider == "codex":
        if code == 0:
            return "reported", "codex login status 退出码为 0。原文已做密钥样文本清理：\n" + text[:500]
        return "reported", "codex login status 非 0，不能据此确认已登录。\n" + text[:500]
    if "not authenticated" in text.lower() or "not logged" in text.lower():
        return "reported", "状态命令表示未登录。\n" + text[:500]
    if code == 0 and text:
        return "reported", "状态命令有输出。密钥样字段已清理。\n" + text[:500]
    return "unknown", "登录状态命令没有给出可判断的结果。保持未知。\n" + text[:500]


def _usage_summary(provider: str, code: int | None, stdout: str, stderr: str) -> tuple[str, str, dict]:
    extra: dict = {
        "warning": "结构未被官方文档完全保证。下面只展示命令实际返回的字段，缺失的重置时间保持空白。",
        "fields": None,
    }
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return (
            "unknown",
            "命令没有返回可解析的 JSON。不估算剩余额度。\n" + redact(stderr, 400),
            extra,
        )
    if provider == "agy":
        groups, usage = _agy_groups(payload)
        extra["fields"] = {"groups": groups, "usage": usage}
        extra["remaining_percent"] = _agy_remaining(payload)
        if isinstance(usage, dict) and any(int(usage.get(key) or 0) > 0 for key in ("input_tokens", "output_tokens", "total_tokens")):
            extra["warning"] += " 返回的 token 计数大于 0，不能假定这次没有消耗额度。"
        if groups:
            return "unverified_sample", "解析到配额分组字段。这仍是未验证采样，不是官方保证的余额。", extra
        return "unknown", "JSON 里没有可识别的配额分组。不填剩余额度。", extra
    # Grok：只列出实际出现的顶层键，不翻译成统一余额。
    if isinstance(payload, dict):
        extra["fields"] = {"keys": sorted(payload.keys())[:40], "preview": redact(json.dumps(payload, ensure_ascii=False), 1500)}
        return "unverified_sample", "命令返回了 JSON。官方参考页未把该命令列为稳定配额接口，数字仅作未验证原文。", extra
    return "unknown", "JSON 不是对象。不填剩余额度。", extra


_REMAINING = re.compile(r"Limit Remaining\t(\d{1,3})%")


def _agy_remaining(payload) -> float | None:
    """各分组的周限、5 小时限剩余百分比里取最小的，代表当前最紧的那一项。"""
    text = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(text, str):
        return None
    values = [int(item) for item in _REMAINING.findall(text)]
    return float(min(values)) if values else None


def remaining_percent(store, provider: str) -> float | None:
    """给调度用：只有 60 分钟内采到的数字才算数，过了就当未知。共用额度的 CLI 互相借用采样。"""
    for member in _quota_group(provider):
        value = _fresh_remaining(store, member)
        if value is not None:
            return value
    return None


def _quota_group(provider: str) -> tuple[str, ...]:
    for group in SHARED_QUOTA:
        if provider in group:
            return (provider, *(name for name in group if name != provider))
    return (provider,)


def _fresh_remaining(store, provider: str) -> float | None:
    saved = _load(store, provider, "usage")
    if not saved or not saved.get("sampled_at"):
        return None
    try:
        sampled = datetime.fromisoformat(saved["sampled_at"])
    except ValueError:
        return None
    if sampled.tzinfo is None:
        sampled = sampled.replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - sampled).total_seconds() > USAGE_MAX_AGE_SEC:
        return None
    value = saved.get("remaining_percent")
    return float(value) if isinstance(value, (int, float)) else None


def _agy_groups(payload: dict) -> tuple[list | None, dict | None]:
    node = payload
    if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        node = payload["result"]
    usage = node.get("usage") if isinstance(node, dict) else None
    groups = None
    command = node.get("command") if isinstance(node, dict) else None
    if isinstance(command, dict) and isinstance(command.get("data"), dict):
        maybe = command["data"].get("groups")
        if isinstance(maybe, list):
            groups = maybe
    if groups is None and isinstance(node, dict) and isinstance(node.get("groups"), list):
        groups = node["groups"]
    if isinstance(groups, list):
        slim = []
        for item in groups[:12]:
            if isinstance(item, dict):
                slim.append({key: item.get(key) for key in list(item)[:12]})
        groups = slim
    if isinstance(usage, dict):
        usage = {key: usage.get(key) for key in list(usage)[:12]}
    else:
        usage = None
    return groups, usage


def _base(provider: str, kind: str, state: str, source: str, summary: str) -> dict:
    return {
        "provider": provider,
        "kind": kind,
        "state": state,
        "mock": False,
        "summary": summary,
        "source": source,
        "sampled_at": _now(),
        "stale_after_sec": STALE_AFTER_SEC,
    }


def _static(provider: str, kind: str, state: str, source: str, summary: str) -> dict:
    return _base(provider, kind, state, source, summary)


def _load(store, provider: str, kind: str) -> dict | None:
    raw = store.get_kv(_key(provider, kind))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict) and data.get("sampled_at"):
        data["stale"] = _is_stale(data.get("sampled_at"))
    return data


def _key(provider: str, kind: str) -> str:
    return f"probe:{provider}:{kind}"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _is_stale(sampled_at: str | None) -> bool | None:
    if not sampled_at:
        return None
    try:
        sampled = datetime.fromisoformat(sampled_at)
    except ValueError:
        return None
    if sampled.tzinfo is None:
        sampled = sampled.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - sampled).total_seconds() > STALE_AFTER_SEC


def _redact_env(env: dict) -> dict:
    import re

    shown = {}
    for key, value in env.items():
        if re.search(r"(?i)key|token|secret|password", key):
            shown[key] = "[已隐藏]"
        else:
            shown[key] = value
    return shown
