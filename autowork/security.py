"""页面的 Host、Origin 和会话比较。"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import socket
from pathlib import Path

_DNS_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)*$")


def same(left: str, right: str) -> bool:
    left = left or ""
    right = right or ""
    if len(left) != len(right):
        return False
    return secrets.compare_digest(left, right)


def cookie_value(header: str, name: str) -> str:
    if not header:
        return ""
    for part in header.split(";"):
        if "=" not in part:
            continue
        key, value = part.strip().split("=", 1)
        if key == name:
            return value
    return ""


def host_allowed(value: str | None, port: int) -> bool:
    if not value:
        return False
    host = value.strip()
    if host != value:
        return False
    if any(ch in host for ch in "\r\n @"):
        return False
    split = _split_host(host)
    if split is None:
        return False
    name, raw_port = split
    if raw_port != str(port):
        return False
    return _page_host(name)


def origin_allowed(origin: str | None, referer: str | None, port: int) -> bool:
    if origin:
        return origin.startswith("http://") and host_allowed(origin[len("http://") :], port)
    if not referer or not referer.startswith("http://"):
        return False
    host = referer[len("http://") :].split("/", 1)[0]
    return host_allowed(host, port)


def loopback_host(host: str) -> str:
    if host not in {"127.0.0.1", "0.0.0.0"}:
        raise SystemExit("AutoWork 只绑定 127.0.0.1 或 0.0.0.0。")
    return host


def _split_host(value: str) -> tuple[str, str] | None:
    if value.startswith("["):
        end = value.find("]")
        if end <= 1 or not value[end:].startswith("]:"):
            return None
        return value[1:end], value[end + 2 :]
    if value.count(":") != 1:
        return None
    name, raw_port = value.rsplit(":", 1)
    return name, raw_port


def _page_host(name: str) -> bool:
    folded = name.casefold().rstrip(".")
    if folded in {"localhost", "127.0.0.1"} or folded in _local_names() or folded in _named_hosts():
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _named_hosts() -> set[str]:
    names = set()
    for part in os.environ.get("AUTOWORK_NAMES", "").split(","):
        _add_name(names, part)
    path = Path(__file__).resolve().parent.parent / "config" / "public-hosts.txt"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return names
    for line in text.splitlines():
        _add_name(names, line.split("#", 1)[0])
    return names


def _add_name(names: set[str], value: str) -> None:
    folded = value.strip().casefold().rstrip(".")
    if folded and _DNS_NAME.fullmatch(folded):
        names.add(folded)


def _local_names() -> set[str]:
    names = set()
    for value in (socket.gethostname(), socket.getfqdn()):
        if value:
            names.add(value.casefold())
    return names
