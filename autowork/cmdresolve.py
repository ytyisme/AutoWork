"""Windows .cmd 包装脚本的静态解析，以及显式 cmd.exe 引用。

不把 shell 参数打开当成能安全执行 .cmd 的办法。优先读包装脚本里的 set 和
可执行文件；只有用户明确打开回退时，才组装 cmd.exe /d /s /c 的参数数组。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


class UnsafeWrapper(ValueError):
    pass


class UnsafeCommand(ValueError):
    pass


@dataclass
class ParsedWrapper:
    ok: bool
    prefix: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    exists: bool = False
    notes: list[str] = field(default_factory=list)


def quote_msvcrt(arg: str) -> str:
    """按 CommandLineToArgvW 的规则给单个参数加引号。"""
    if arg == "":
        return '""'
    if not any(c in arg for c in ' \t\n\v"'):
        return arg
    out = ['"']
    i = 0
    n = len(arg)
    while i < n:
        slashes = 0
        while i < n and arg[i] == "\\":
            slashes += 1
            i += 1
        if i == n:
            out.append("\\" * (slashes * 2))
            break
        if arg[i] == '"':
            out.append("\\" * (slashes * 2 + 1))
            out.append('"')
            i += 1
        else:
            out.append("\\" * slashes)
            out.append(arg[i])
            i += 1
    out.append('"')
    return "".join(out)


_CMD_META = set('()%!^"<>&|')


def quote_cmd_arg(arg: str) -> str:
    if any(c in arg for c in "\r\n"):
        raise UnsafeCommand("参数含换行，拒绝交给 cmd.exe")
    quoted = quote_msvcrt(arg)
    return "".join("^" + ch if ch in _CMD_META else ch for ch in quoted)


def build_cmd_c_line(args: list[str]) -> str:
    """生成 cmd.exe /d /s /c 的那一个命令字符串。外层引号配合 /s。"""
    if not args:
        raise UnsafeCommand("没有可执行参数")
    inner = " ".join(quote_cmd_arg(a) for a in args)
    return '"' + inner + '"'


def windows_cmd_argv(wrapper: str, args: list[str]) -> list[str]:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    cmd = str(Path(system_root) / "System32" / "cmd.exe")
    line = build_cmd_c_line([wrapper, *args])
    return [cmd, "/d", "/s", "/c", line]


def _unquoted_forbidden(line: str) -> bool:
    in_quote = False
    for ch in line:
        if ch == '"':
            in_quote = not in_quote
            continue
        if not in_quote and ch in "&|<>^()":
            return True
    return False


def _tokenize(line: str) -> list[str]:
    if _unquoted_forbidden(line):
        raise UnsafeWrapper("包装脚本含有重定向、管道、脱字符或括号，拒绝静态解析")
    tokens: list[str] = []
    buf: list[str] = []
    in_quote = False
    for ch in line:
        if ch == '"':
            in_quote = not in_quote
            continue
        if not in_quote and ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            continue
        buf.append(ch)
    if in_quote:
        raise UnsafeWrapper("包装脚本引号未闭合")
    if buf:
        tokens.append("".join(buf))
    return tokens


def _parent_text(wrapper: Path) -> str:
    """取出包装脚本所在目录。Windows 盘符路径即使在 POSIX 上也不按反斜杠拆错。"""
    text = str(wrapper)
    if text.startswith("\\\\") or re.match(r"^[A-Za-z]:[\\/]", text):
        normalized = text.replace("/", "\\")
        parent, _sep, _name = normalized.rpartition("\\")
        return parent
    return str(wrapper.parent)


def _replace_dp0(token: str, directory: str) -> str:
    """把 %~dp0 换成目录。替换结果按字面插入，避免 re 把 \\U 当成转义。"""
    if "%~dp0" not in token.lower():
        if "%" in token:
            raise UnsafeWrapper("可执行路径含有未支持的环境变量，拒绝猜测")
        return token
    prefix = directory
    if prefix and not prefix.endswith(("\\", "/")):
        prefix += "\\" if ("\\" in directory or re.match(r"^[A-Za-z]:", directory)) else os.sep

    def literal(match: re.Match[str]) -> str:
        return prefix

    expanded = re.sub(r"(?i)%~dp0[\\/]?", literal, token)
    if "%" in expanded:
        raise UnsafeWrapper("可执行路径仍含有未展开的 %")
    return expanded


def _expand_dp0(token: str, wrapper: Path) -> str:
    # 包装脚本里的 %~dp0 通常带反斜杠。按包装文件所在目录替换，不启动 cmd。
    return _replace_dp0(token, _parent_text(wrapper))


def parse_wrapper(path: Path) -> ParsedWrapper:
    notes = ["已读取包装脚本文本，没有通过 shell 执行它。"]
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return ParsedWrapper(ok=False, notes=[f"无法读取包装脚本：{exc}"])
    text = _decode_wrapper(raw)
    env: dict[str, str] = {}
    exec_tokens: list[str] | None = None
    for lineno, original in enumerate(text.splitlines(), 1):
        line = original.strip()
        if line.lower().startswith("@"):
            # @echo off / @set 这类批处理前缀。
            line = line[1:].strip()
        if not line:
            continue
        lowered = line.lower()
        if lowered.startswith("rem ") or lowered == "rem" or line.startswith("::"):
            continue
        if lowered in {"echo off", "echo on", "setlocal", "endlocal"} or lowered.startswith("setlocal "):
            notes.append(f"忽略第 {lineno} 行的 {line.split()[0]}")
            continue
        if lowered.startswith("chcp "):
            notes.append("忽略 chcp。AutoWork 不改控制台代码页。")
            continue
        set_match = re.match(r'(?i)^set\s+"([A-Za-z_][A-Za-z0-9_]*)=(.*)"\s*$', line)
        if not set_match:
            set_match = re.match(r"(?i)^set\s+([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if set_match:
            key, value = set_match.group(1), set_match.group(2)
            if "%" in value:
                notes.append(f"{key} 的值含有 %，按字面保存，没有展开。")
            env[key] = value
            continue
        try:
            tokens = _tokenize(line)
        except UnsafeWrapper as exc:
            return ParsedWrapper(ok=False, env=env, notes=notes + [f"第 {lineno} 行：{exc}"])
        if not tokens:
            continue
        if exec_tokens is not None:
            return ParsedWrapper(
                ok=False,
                env=env,
                notes=notes + ["包装脚本里有多条命令，拒绝静态解析。请直接填写 exe 路径。"],
            )
        exec_tokens = tokens
    if not exec_tokens:
        return ParsedWrapper(ok=False, env=env, notes=notes + ["包装脚本里没有可执行命令。"])
    if exec_tokens[-1] != "%*":
        return ParsedWrapper(
            ok=False,
            env=env,
            notes=notes + ["包装脚本没有用 %* 转发参数。请直接填写 exe 路径。"],
        )
    prefix: list[str] = []
    try:
        for token in exec_tokens[:-1]:
            prefix.append(_expand_dp0(token, path))
    except UnsafeWrapper as exc:
        return ParsedWrapper(ok=False, env=env, notes=notes + [str(exc)])
    if not prefix:
        return ParsedWrapper(ok=False, env=env, notes=notes + ["没有解析出可执行文件。"])
    target = Path(prefix[0])
    exists = target.is_file()
    if not exists:
        notes.append(f"解析出的程序目前不在本机：{prefix[0]}")
    else:
        notes.append(f"解析出程序：{prefix[0]}")
    if any(k.upper() == "CODEX_HOME" for k in env):
        notes.append("从包装脚本读到 CODEX_HOME，将只放进这个子进程的环境。")
    return ParsedWrapper(ok=True, prefix=prefix, env=env, exists=exists, notes=notes)


def _decode_wrapper(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")
