"""五个供应商的参数组装。默认不跳过批准，也不跳过沙箱。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from autowork.cmdresolve import windows_cmd_argv
from autowork.safety import assert_no_bypass

OUTPUTS = {
    "agy": {"text", "json", "stream-json"},
    "grok": {"plain", "json", "streaming-json", "streaming-messages-json"},
    "cursor": {"text", "json", "stream-json"},
    "codex": {"json"},
    "claude": {"text", "json", "stream-json"},
}


def fixture_script() -> Path:
    return Path(__file__).resolve().parent / "fixtures" / "fake_cli.py"


def command_argv(discovery: dict, args: list[str]) -> list[str]:
    """把探测或任务参数接到已解析的程序前面。包装脚本失败时不假装 shell 能执行。"""
    if discovery.get("method") == "cmd_exe":
        if not discovery.get("wrapper"):
            raise ValueError("没有包装脚本")
        return windows_cmd_argv(discovery["wrapper"], args)
    if not discovery.get("prefix") or not discovery.get("exists"):
        raise ValueError("未找到可执行文件")
    return list(discovery["prefix"]) + args


def build_launch(task: dict, settings: dict, discovery: dict, cwd: str) -> dict:
    provider = task["provider"]
    prompt = task["prompt"]
    if "\x00" in prompt:
        raise ValueError("提示词含有空字节")
    cfg = settings["providers"][provider]
    warnings: list[str] = []
    if provider == "fixture":
        args = _fixture_args(task)
        argv = list(discovery["prefix"]) + args
        warnings.append("这是夹具进程，不会调用真实 CLI，也不能当成账户数据。")
    elif discovery["state"] != "ready" or not discovery["exists"]:
        raise ValueError("未找到可执行文件，任务失败且不会改跑其他供应商。")
    else:
        args = _provider_args(task, cfg, cwd)
        resume = task.get("resume_id") or ""
        if resume:
            if provider == "codex":
                # 全局执行参数保留在 resume 子命令前，沙箱/模型不能因续接丢失。
                args = args[:-2] + ["resume", resume, "--", prompt]
            else:
                insertion = args.index("--") if "--" in args else len(args)
                args[insertion:insertion] = ["--conversation" if provider == "agy" else "--resume", resume]
        argv = command_argv(discovery, args)
        if discovery["method"] == "cmd_exe":
            warnings.append("本次通过 cmd.exe /d /s /c 调用包装脚本，参数已逐个引用。")
        if provider == "cursor":
            warnings.append("Cursor 的 print 模式会执行已被允许的动作；需要额外批准的动作会被拒绝。没有添加 --force。")
        if provider == "codex":
            warnings.append(f"Codex 沙箱：{task.get('codex_sandbox') or 'read-only'}。没有请求绕过批准。")
        if provider == "agy":
            warnings.append("没有添加 --dangerously-skip-permissions。需要批准的工具会停在 CLI 自己的策略上。")
        if provider == "grok":
            warnings.append("没有添加 --always-approve。不修改 Grok 自己的权限配置。")
        if provider == "claude":
            warnings.append("Claude 只使用 plan 或 acceptEdits。没有添加 --dangerously-skip-permissions。")
    assert_no_bypass(argv, prompt)
    return {
        "argv": argv,
        "env": dict(discovery.get("env") or {}),
        "cwd": cwd,
        "warnings": warnings,
        "method": discovery["method"],
        "mock": provider == "fixture",
    }


def _provider_args(task: dict, cfg: dict, cwd: str) -> list[str]:
    provider = task["provider"]
    prompt = task["prompt"]
    model = str(task.get("model") or "")
    if provider == "agy":
        output = cfg.get("output_format") or "stream-json"
        if output not in OUTPUTS["agy"]:
            raise ValueError("Antigravity 输出格式无效")
        args = ["-p", prompt, "--output-format", output]
        if model:
            args.extend(["--model", model])
        if task.get("agy_sandbox"):
            args.append("--sandbox")
        return args
    if provider == "grok":
        output = cfg.get("output_format") or "streaming-json"
        if output not in OUTPUTS["grok"]:
            raise ValueError("Grok 输出格式无效")
        args = []
        if cfg.get("no_auto_update", True):
            args.append("--no-auto-update")
        if task.get("grok_verbatim"):
            args.append("--verbatim")
        if task.get("grok_video"):
            args.extend(["--tools", "reference_to_video"])
        elif task.get("grok_images"):
            args.extend(["--tools", "Read"])
        args.extend(["--cwd", cwd, "-p", prompt, "--output-format", output])
        if model:
            args.extend(["-m", model])
        return args
    if provider == "cursor":
        output = cfg.get("output_format") or "stream-json"
        if output not in OUTPUTS["cursor"]:
            raise ValueError("Cursor 输出格式无效")
        args = ["-p", "--output-format", output, "--workspace", cwd]
        if model:
            args.extend(["--model", model])
        if cfg.get("trust_workspace"):
            args.append("--trust")
        args.extend(["--", prompt])
        return args
    if provider == "codex":
        sandbox = task.get("codex_sandbox") or "read-only"
        if sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("Codex 沙箱只能是 read-only 或 workspace-write")
        args = [
            "exec",
            "--json",
            "--sandbox",
            sandbox,
            "--cd",
            cwd,
            "--skip-git-repo-check",
        ]
        if model:
            args.extend(["--model", model])
        args.extend(["--", prompt])
        return args
    if provider == "claude":
        output = cfg.get("output_format") or "stream-json"
        if output not in OUTPUTS["claude"]:
            raise ValueError("Claude 输出格式无效")
        mode = task.get("claude_permission") or "plan"
        if mode not in {"plan", "acceptEdits"}:
            raise ValueError("Claude 权限模式只能是 plan 或 acceptEdits")
        args = [
            "-p",
            prompt,
            "--output-format",
            output,
            "--permission-mode",
            mode,
        ]
        if output == "stream-json":
            args.append("--verbose")
        if model:
            args.extend(["--model", model])
        return args
    raise ValueError("未知供应商")


def _fixture_args(task: dict) -> list[str]:
    mode = task.get("fixture_mode") or "success"
    args = ["--mode", mode, "--prompt", task["prompt"]]
    if task.get("fixture_ready"):
        args.extend(["--ready", task["fixture_ready"]])
    if task.get("fixture_release"):
        args.extend(["--release", task["fixture_release"]])
    if task.get("fixture_seconds"):
        args.extend(["--seconds", str(task["fixture_seconds"])])
    return args


def default_work_dir(data_dir: Path) -> Path:
    work = data_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    note = work / "说明.txt"
    if not note.exists():
        note.write_text(
            "这是 AutoWork 在未指定工作目录时使用的默认目录。\n"
            "真实 CLI 会在这里启动。它不是 AutoWork 的源码目录。\n",
            encoding="utf-8",
        )
    return work
