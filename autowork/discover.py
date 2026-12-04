"""查找四个 CLI。只读路径，不改 PATH，不改安装，不读取凭据。"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from autowork.cmdresolve import parse_wrapper
from autowork.config import EXACT_FORBIDDEN_ARGS, REAL_PROVIDERS, WHICH_NAMES, WINDOWS_LAYOUT


def discover_all(settings: dict) -> dict[str, dict]:
    return {provider: discover(provider, settings) for provider in (*REAL_PROVIDERS, "fixture")}


def discover(provider: str, settings: dict) -> dict:
    if provider == "fixture":
        from autowork.adapters import fixture_script

        script = fixture_script()
        return _result(
            provider,
            state="ready" if script.is_file() else "missing",
            method="direct",
            prefix=[sys.executable, str(script)] if script.is_file() else [],
            env={"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            exists=script.is_file(),
            notes=["夹具是随 AutoWork 附带的本地脚本，不是 Antigravity、Grok、Cursor、Codex 或 Claude。"],
            display=str(script),
        )
    cfg = settings["providers"][provider]
    notes: list[str] = []
    user_env = _clean_env(cfg.get("extra_env") or {})
    executable = str(cfg.get("executable") or "").strip()
    wrapper = str(cfg.get("wrapper") or "").strip()
    if executable:
        found = _resolve_path(executable, provider, settings, user_env, notes, configured=True)
        if found and _usable(found):
            return found
        if found:
            notes.extend(found["notes"])
        else:
            notes.append("填写的可执行文件不存在。")
    if wrapper:
        found = _resolve_path(wrapper, provider, settings, user_env, notes, configured=True)
        if found and _usable(found):
            return found
        if found:
            notes.extend(found["notes"])
        elif not Path(wrapper).is_file():
            notes.append("填写的包装脚本不存在。")
    for name in WHICH_NAMES.get(provider, ()):
        located = shutil.which(name)
        if not located:
            continue
        notes.append(f"PATH 中找到 {name}：{located}")
        if provider == "cursor" and not _looks_like_cursor_tree(located):
            notes.append("该 agent 不在约定的 Cursor 目录里。请用版本探测确认它仍是 Cursor，AutoWork 不会改 PATH。")
        found = _resolve_path(located, provider, settings, user_env, notes, configured=False)
        if found and _usable(found):
            return found
        if found:
            notes.extend(found["notes"])
    if os.name == "nt" and settings.get("windows_hints_enabled", True):
        found = _windows_hints(provider, settings, user_env, notes)
        if found and _usable(found):
            return found
        if found:
            return found
    else:
        layout = WINDOWS_LAYOUT.get(provider)
        if layout:
            notes.append("当前不是 Windows，未把约定的 D:\\ 路径当成已发现。")
    return _result(
        provider,
        state="missing",
        method="none",
        prefix=[],
        env=user_env,
        exists=False,
        notes=notes or ["未发现可执行文件。"],
        display="",
    )


def _extend_new(notes: list[str], extra: list[str]) -> None:
    for line in extra:
        if line not in notes:
            notes.append(line)


def _usable(found: dict | None) -> bool:
    return bool(found and found.get("state") == "ready" and found.get("exists"))


def cursor_node_launch(root: Path, preferred: str = "2026.11.17-f532c45") -> dict | None:
    """只读 versions/<目录>/node.exe 与同目录 index.js。不执行 agent.cmd，不启动 PowerShell。"""
    versions = root / "versions"
    if not versions.is_dir():
        return None
    entries: list[tuple[Path, Path, str]] = []
    try:
        children = list(versions.iterdir())
    except OSError:
        return None
    root_resolved = root.resolve()
    for child in children:
        if not child.is_dir():
            continue
        node = child / "node.exe"
        index = child / "index.js"
        if not node.is_file() or not index.is_file():
            continue
        try:
            node.resolve().relative_to(root_resolved)
            index.resolve().relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        entries.append((node, index, child.name))
    if not entries:
        return None
    chosen = next((item for item in entries if item[2] == preferred), None)
    if chosen is None and len(entries) == 1:
        chosen = entries[0]
    if chosen is None:
        chosen = max(entries, key=lambda item: (_version_key(item[2]), item[2]))
    node, index, name = chosen
    others = [item[2] for item in entries if item[2] != name]
    return {"node": node, "index": index, "name": name, "others": others}


def _version_key(name: str) -> tuple:
    match = re.match(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})", name)
    if not match:
        return (0, 0, 0, name)
    return tuple(int(part) for part in match.groups())


def _unscoped_launcher(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:65536].lower()
    except OSError:
        return False
    return "powershell" in text or "promote-staged" in text


def _windows_hints(provider: str, settings: dict, user_env: dict, notes: list[str]) -> dict | None:
    layout = WINDOWS_LAYOUT.get(provider) or {}
    if provider == "cursor":
        tree = Path(str(layout.get("tree") or ""))
        preferred = str(layout.get("version_note") or "").lstrip("vV")
        if tree.is_dir():
            launch = cursor_node_launch(tree, preferred or "2026.11.17-f532c45")
            if launch:
                env, env_notes = _merge_env(provider, user_env, {})
                node_notes = list(notes)
                node_notes.extend(env_notes)
                node_notes.append("使用 Cursor 安装树里的 node.exe 与同目录 index.js。没有执行 agent.cmd，也没有启动 PowerShell 或 promote-staged。")
                node_notes.append("agent 保持为 Cursor CLI，没有替换成其他程序。")
                node_notes.append(f"选用的目录名是 {launch['name']}。这不是 --version 的输出，版本仍要靠采样。")
                if launch["others"]:
                    node_notes.append("还有其他 versions 目录未启动：" + "、".join(launch["others"]))
                return _result(
                    provider,
                    state="ready",
                    method="cursor_node",
                    prefix=[str(launch["node"]), str(launch["index"])],
                    env=env,
                    exists=True,
                    notes=node_notes,
                    display=f"{launch['node']} + {launch['index']}",
                )
            notes.append("安装树里没有 versions/<版本>/node.exe 与同目录的 index.js。")
        else:
            notes.append(f"约定的 Cursor 目录不存在：{tree}")
    for raw in list(layout.get("exes") or []) + list(layout.get("wrappers") or []):
        if Path(raw).exists():
            notes.append(f"命中约定路径 {raw}")
            found = _resolve_path(raw, provider, settings, user_env, notes, configured=False)
            if found:
                return found
        else:
            notes.append(f"约定路径不存在：{raw}")
    return None


def _looks_like_cursor_tree(path: str) -> bool:
    lowered = path.replace("/", "\\").lower()
    return "\\cursor-agent\\" in lowered or lowered.endswith("\\cursor-agent")


def _resolve_path(
    raw: str,
    provider: str,
    settings: dict,
    user_env: dict,
    notes: list[str],
    *,
    configured: bool,
) -> dict | None:
    path = Path(raw)
    if not path.is_file():
        return None
    own_notes = list(notes)
    if path.suffix.lower() in {".cmd", ".bat"}:
        parsed = parse_wrapper(path)
        own_notes.extend(parsed.notes)
        env, env_notes = _merge_env(provider, user_env, parsed.env)
        own_notes.extend(env_notes)
        if parsed.ok:
            return _result(
                provider,
                state="ready" if parsed.exists else "missing",
                method="parsed_wrapper",
                prefix=parsed.prefix,
                env=env,
                exists=parsed.exists,
                notes=own_notes,
                display=parsed.prefix[0],
                wrapper=str(path),
            )
        if provider == "cursor" and _unscoped_launcher(path):
            own_notes.append("这个 Cursor 启动脚本会调用 PowerShell 或 promote-staged。AutoWork 不执行它。")
            own_notes.append("可改用安装树里的 node.exe 加 index.js，或在设置里填写可执行文件和后续参数。")
            _extend_new(notes, own_notes)
            return None
        if settings.get("cmd_exe_fallback"):
            own_notes.append("静态解析失败，将按设置使用 cmd.exe /d /s /c。参数仍是数组，不把命令交给 shell 字符串。")
            return _result(
                provider,
                state="ready" if path.is_file() else "missing",
                method="cmd_exe",
                prefix=[],
                env=env,
                exists=path.is_file(),
                notes=own_notes,
                display=str(path),
                wrapper=str(path),
            )
        own_notes.append("已拒绝执行无法静态解析的包装脚本。可改为直接 exe，或明确打开 cmd.exe 回退。")
        _extend_new(notes, own_notes)
        return None
    env, env_notes = _merge_env(provider, user_env, {})
    own_notes.extend(env_notes)
    extra = _clean_args(settings["providers"][provider].get("executable_args") or []) if configured else []
    own_notes.append("直接执行该文件，不经过 cmd.exe。")
    if extra:
        own_notes.append("可执行文件后面附上设置里的参数，仍然是参数数组。")
    if configured:
        own_notes.append("使用设置里填写的路径。")
    return _result(
        provider,
        state="ready",
        method="direct",
        prefix=[str(path), *extra],
        env=env,
        exists=True,
        notes=own_notes,
        display=str(path),
    )


def _merge_env(provider: str, user_env: dict, parsed_env: dict) -> tuple[dict, list[str]]:
    notes: list[str] = []
    env: dict[str, str] = {}
    env.update(parsed_env)
    env.update(user_env)
    if (
        provider == "codex"
        and "CODEX_HOME" not in env
        and os.name == "nt"
    ):
        env["CODEX_HOME"] = r"D:\MyInstall\codex-home"
        notes.append("Windows 子进程会带上约定的 CODEX_HOME。没有修改系统环境。")
    return env, notes


def _clean_args(raw) -> list[str]:
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        raw = [line.strip() for line in raw.splitlines() if line.strip()]
    if not isinstance(raw, list):
        raise ValueError("可执行参数必须是列表")
    if len(raw) > 8:
        raise ValueError("可执行参数最多 8 个")
    cleaned: list[str] = []
    for item in raw:
        text = str(item)
        if text == "" or any(ch in text for ch in "\r\n\x00"):
            raise ValueError("可执行参数不能为空，也不能含换行")
        lowered = text.lower()
        if text in EXACT_FORBIDDEN_ARGS or "--dangerously" in lowered or lowered.startswith("--yolo"):
            raise ValueError("可执行参数不能绕过批准或沙箱")
        cleaned.append(text)
    return cleaned


def _clean_env(raw: dict) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    if not isinstance(raw, dict):
        raise ValueError("环境变量必须是对象")
    for key, value in raw.items():
        name = str(key)
        if not name.isidentifier():
            raise ValueError(f"环境变量名无效：{name}")
        text = "" if value is None else str(value)
        if text == "":
            continue
        if any(ch in text for ch in "\r\n\x00"):
            raise ValueError(f"{name} 的值含有换行或空字节")
        cleaned[name] = text
    return cleaned


def _result(
    provider: str,
    *,
    state: str,
    method: str,
    prefix: list[str],
    env: dict,
    exists: bool,
    notes: list[str],
    display: str,
    wrapper: str = "",
) -> dict:
    layout = WINDOWS_LAYOUT.get(provider, {})
    return {
        "provider": provider,
        "state": state,
        "method": method,
        "prefix": prefix,
        "env": env,
        "exists": exists,
        "notes": notes,
        "display": display,
        "wrapper": wrapper,
        "windows_layout": {
            "wrappers": layout.get("wrappers") or [],
            "exes": layout.get("exes") or [],
            "tree": layout.get("tree") or "",
            "env": layout.get("env") or {},
            "version_note": layout.get("version_note") or "",
            "label": "文档中的 Windows 约定，不是本次探测结果",
        },
    }
