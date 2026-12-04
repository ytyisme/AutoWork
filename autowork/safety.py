"""参数安全检查。提示词可以包含这些字样，但不能变成独立参数。"""

from __future__ import annotations

from autowork.config import EXACT_FORBIDDEN_ARGS


class UnsafeArgv(ValueError):
    pass


def assert_no_bypass(argv: list[str], prompt: str) -> None:
    for arg in argv:
        if arg == prompt:
            continue
        if not isinstance(arg, str):
            raise UnsafeArgv("参数必须是字符串")
        if arg in EXACT_FORBIDDEN_ARGS:
            raise UnsafeArgv(f"拒绝绕过批准或沙箱的参数：{arg}")
        lowered = arg.lower()
        if "--dangerously" in lowered or lowered.startswith("--yolo"):
            raise UnsafeArgv(f"拒绝不安全参数：{arg}")
        if "\x00" in arg:
            raise UnsafeArgv("参数含有空字节")
