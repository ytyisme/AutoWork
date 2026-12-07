"""把各 CLI 的流式输出收成可读事件。认不出的行仍按原文保留。"""

from __future__ import annotations

import json
import re


_SECRET = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|authorization)([\"'\s:=]+)[^\s,}\"]+"
)


def redact(text: str, limit: int = 4000) -> str:
    cleaned = re.sub(r"(?i)(authorization[\"'\s:=]+)(?:Bearer|Basic)\s+[^\s,}\"']+", r"\1[已隐藏]", text or "")
    cleaned = _SECRET.sub(r"\1\2[已隐藏]", cleaned)
    cleaned = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b", "[GitHub密钥已隐藏]", cleaned)
    cleaned = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-[已隐藏]", cleaned)
    cleaned = re.sub(r"xai-[A-Za-z0-9_-]{8,}", "xai-[已隐藏]", cleaned)
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


def decode_chunk(data: bytes, encoding: str) -> str:
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def measured_usage(provider: str, line: str) -> dict | None:
    """仅保留供应商结果事件实际报告的 token 字段，缺失仍为未知。"""
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict) or (obj.get("type") or obj.get("event")) not in {"turn.completed", "result", "end"}:
        return None
    usage = obj.get("usage")
    if provider == "agy" and isinstance(obj.get("result"), dict):
        usage = obj["result"].get("usage")
    if not isinstance(usage, dict):
        return None
    fields = {key: value for key, value in usage.items() if key in {"input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"} and type(value) is int and value >= 0}
    return fields or None


def parse_line(provider: str, line: str) -> dict | None:
    text = line.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return {"kind": "text", "summary": redact(text, 500), "payload": {"text": redact(text, 2000)}}
    if not isinstance(obj, dict):
        return {"kind": "text", "summary": redact(text, 500), "payload": {"text": redact(text, 2000)}}
    kind, summary = _summarize(provider, obj)
    return {"kind": kind, "summary": redact(summary, 500), "payload": _shrink(obj)}


def _summarize(provider: str, obj: dict) -> tuple[str, str]:
    if provider == "agy" or "event" in obj and "step_update" in obj or obj.get("event") in {"init", "result", "step_update"}:
        event = str(obj.get("event") or "json")
        if event == "result":
            result = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            status = result.get("status") if isinstance(result, dict) else ""
            return "result", f"Antigravity 结果 {status or ''}".strip()
        if event == "step_update":
            step = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
            return "step", f"步骤 {step.get('step_type') or ''} {step.get('state') or ''}".strip()
        if event == "init":
            return "init", "Antigravity 会话已开始"
        return event, f"Antigravity 事件 {event}"
    kind = str(obj.get("type") or obj.get("event") or "json")
    if provider == "grok":
        if kind in {"text", "thought"}:
            return kind, "Grok 文本" if kind == "text" else "Grok 思考"
        if kind in {"end", "result"}:
            return "result", "Grok 结束"
        if kind == "error":
            return "error", "Grok 错误"
        return kind, f"Grok 事件 {kind}"
    if provider == "cursor":
        if kind == "result":
            return "result", "Cursor 结果"
        if kind == "assistant":
            return "assistant", "Cursor 回复"
        if kind in {"system", "init"}:
            return "init", "Cursor 会话事件"
        return kind, f"Cursor 事件 {kind}"
    if provider == "claude":
        if kind == "result":
            return "result", "Claude 结果"
        if kind == "assistant":
            return "assistant", "Claude 回复"
        if kind in {"system", "init"}:
            return "init", "Claude 会话已开始"
        return kind, f"Claude 事件 {kind}"
    if provider == "codex":
        if kind in {"turn.completed", "turn.failed"}:
            return "result", f"Codex {kind}"
        if kind.startswith("item."):
            return "item", f"Codex {kind}"
        if kind == "error":
            return "error", "Codex 错误"
        return kind, f"Codex 事件 {kind}"
    if provider == "fixture":
        return kind, f"夹具事件 {kind}"
    return kind, kind


def _shrink(obj: dict) -> dict:
    encoded = json.dumps(obj, ensure_ascii=False)
    if len(encoded) <= 4000:
        return json.loads(redact(encoded, 4000))
    return {"truncated": True, "preview": redact(encoded, 1500)}


def approval_marker(text: str) -> bool:
    lowered = text.lower()
    markers = (
        "approval required",
        "requires approval",
        "waiting for approval",
        "needs approval",
        "not approved",
        "action required",
        "soft-denied",
        "soft denied",
        "permission request",
    )
    return any(marker in lowered for marker in markers)


def auth_marker(text: str) -> bool:
    lowered = text.lower()
    markers = (
        "authentication required",
        "not authenticated",
        "please log in",
        "please login",
        "run 'agy' to log in",
        "sign in",
    )
    return any(marker in lowered for marker in markers)
