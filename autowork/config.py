"""默认配置。分数是本地偏好，不是能力榜，也不是在线模型目录。"""

from __future__ import annotations

import copy

PROVIDERS = ("agy", "grok", "cursor", "codex", "claude", "fixture")
REAL_PROVIDERS = ("agy", "grok", "cursor", "codex", "claude")
# 历史订阅参考（美元/月）；不推算账户余额，也不参与自动派单。
PLAN_USD = {"agy": 20, "grok": 100, "cursor": 100, "codex": 100, "claude": 20}
# 共用同一份额度的 CLI。任一成员读到的剩余额度，对整组都有效。
SHARED_QUOTA = (("grok", "cursor"),)
KINDS = ("问答", "仓库修改", "审查", "长任务")
COMPLEXITIES = ("低", "中", "高")
FIXTURE_MODES = (
    "success",
    "fail",
    "stream",
    "unicode",
    "hold",
    "grandchild",
    "approval",
    "auth",
    "sleep",
)
PUBLIC_FIXTURE_MODES = ("success", "fail", "stream", "unicode", "approval", "auth")

# 这些名字出现在非提示词参数里就拒绝启动。提示词正文可以讨论它们。
EXACT_FORBIDDEN_ARGS = frozenset(
    {
        "--force",
        "-f",
        "--yolo",
        "--always-approve",
        "--approve-for-me",
        "--not-so-yolo",
        "--full-auto",
        "--approve-mcps",
        "--dangerously-skip-permissions",
        "--dangerously-bypass-approvals-and-sandbox",
        "--dangerously-bypass-hook-trust",
        "bypassPermissions",
        "danger-full-access",
    }
)

STALE_AFTER_SEC = 15 * 60
DEFAULT_PORT = 47321

# 用户本机的安装事实。这里只作为 Windows 探测提示，不代表本进程已经看到这些文件。
WINDOWS_LAYOUT = {
    "agy": {
        "wrappers": [r"D:\MyInstall\AI\bin\agy.cmd"],
        "exes": [r"D:\MyInstall\AI\antigravity\bin\agy.exe"],
        "version_note": "v1.5.10",
    },
    "grok": {
        "wrappers": [r"D:\MyInstall\AI\bin\grok.cmd"],
        "exes": [r"D:\MyInstall\AI\grok\bin\grok.exe"],
        "version_note": "v1.0.89",
    },
    "cursor": {
        "wrappers": [
            r"D:\MyInstall\AI\bin\agent.cmd",
            r"D:\MyInstall\AI\bin\cursor-agent.cmd",
        ],
        "exes": [],
        "tree": r"D:\MyInstall\AI\cursor-agent",
        "version_note": "v2026.11.17-f532c45",
    },
    "codex": {
        "wrappers": [r"D:\MyInstall\AI\bin\codex.cmd"],
        "exes": [r"D:\MyInstall\AI\codex\bin\codex.exe"],
        "env": {"CODEX_HOME": r"D:\MyInstall\codex-home"},
        "version_note": "v0.170.0",
    },
    "claude": {
        "wrappers": [r"D:\MyInstall\AI\bin\claude.cmd"],
        "exes": [r"D:\MyInstall\AI\claude-code\bin\claude.exe"],
        "version_note": "v2.1.332",
    },
}

WHICH_NAMES = {
    "agy": ("agy",),
    "grok": ("grok",),
    "cursor": ("agent", "cursor-agent"),
    "codex": ("codex",),
    "claude": ("claude",),
}


def default_settings() -> dict:
    return {
        "strategy": "economy",
        "concurrency": 2,
        "default_timeout_sec": 600,
        "max_log_bytes": 262144,
        "max_tasks": 200,
        "max_events_per_task": 400,
        "cmd_exe_fallback": False,
        "windows_hints_enabled": True,
        "child_encoding": "utf-8",
        "qa_provider": "",
        "routing_weights": {"suitability": 0.5, "complexity": 0.3, "preference": 0.2},
        "providers": {
            "agy": {
                "executable": "",
                "executable_args": [],
                "wrapper": "",
                "extra_env": {},
                "output_format": "stream-json",
                "allow_unverified_usage_probe": False,
            },
            "grok": {
                "executable": "",
                "executable_args": [],
                "wrapper": "",
                "extra_env": {},
                "output_format": "streaming-json",
                "no_auto_update": True,
                "allow_unverified_usage_probe": False,
            },
            "cursor": {
                "executable": "",
                "executable_args": [],
                "wrapper": "",
                "extra_env": {},
                "output_format": "stream-json",
                "trust_workspace": False,
            },
            "codex": {
                "executable": "",
                "executable_args": [],
                "wrapper": "",
                "extra_env": {},
                "output_format": "json",
            },
            "claude": {
                "executable": "",
                "executable_args": [],
                "wrapper": "",
                "extra_env": {},
                "output_format": "stream-json",
            },
            "fixture": {"executable": "", "wrapper": "", "extra_env": {}},
        },
    }


def default_profiles() -> list[dict]:
    """初始档案只表达可编辑的本地偏好，模型留空表示沿用 CLI 自己的默认。"""
    return [
        {
            "id": "agy-local",
            "provider": "agy",
            "label": "Antigravity 本地档案",
            "model": "",
            "capabilities": ["问答", "仓库修改"],
            "suitability": {"问答": 80, "仓库修改": 70, "审查": 62, "长任务": 68},
            "complexity": {"低": 74, "中": 72, "高": 64},
            "preference": 55,
            "enabled": True,
            "notes": "模型留空。这不是实时模型列表。",
        },
        {
            "id": "grok-local",
            "provider": "grok",
            "label": "Grok 本地档案",
            "model": "",
            "capabilities": ["问答", "长任务"],
            "suitability": {"问答": 78, "仓库修改": 66, "审查": 60, "长任务": 64},
            "complexity": {"低": 76, "中": 68, "高": 60},
            "preference": 52,
            "enabled": True,
            "notes": "模型留空。这不是实时模型列表。",
        },
        {
            "id": "cursor-local",
            "provider": "cursor",
            "label": "Cursor 本地档案",
            "model": "",
            "capabilities": ["仓库修改", "审查", "长任务"],
            "suitability": {"问答": 64, "仓库修改": 86, "审查": 80, "长任务": 84},
            "complexity": {"低": 50, "中": 78, "高": 88},
            "preference": 60,
            "enabled": True,
            "notes": "agent 保持为 Cursor CLI。模型留空。",
        },
        {
            "id": "codex-local",
            "provider": "codex",
            "label": "Codex 本地档案",
            "model": "",
            "capabilities": ["仓库修改", "审查"],
            "suitability": {"问答": 60, "仓库修改": 82, "审查": 86, "长任务": 80},
            "complexity": {"低": 48, "中": 76, "高": 86},
            "preference": 58,
            "enabled": True,
            "notes": "默认只计划 read-only 沙箱。模型留空。",
        },
        {
            "id": "claude-local",
            "provider": "claude",
            "label": "Claude 本地档案",
            "model": "",
            "capabilities": ["问答", "仓库修改", "审查", "长任务"],
            "suitability": {"问答": 76, "仓库修改": 74, "审查": 84, "长任务": 83},
            "complexity": {"低": 70, "中": 78, "高": 84},
            "preference": 56,
            "enabled": True,
            "notes": "模型留空。不传跳过权限的参数。",
        },
        {
            "id": "fixture-local",
            "provider": "fixture",
            "label": "夹具（不是供应商）",
            "model": "",
            "capabilities": ["本地测试"],
            "suitability": {"问答": 1, "仓库修改": 1, "审查": 1, "长任务": 1},
            "complexity": {"低": 1, "中": 1, "高": 1},
            "preference": 0,
            "enabled": False,
            "notes": "只用于无计费的本地子进程测试。不能当成账户数据。",
        },
    ]


def clone_settings() -> dict:
    return copy.deepcopy(default_settings())


def clone_profiles() -> list[dict]:
    return copy.deepcopy(default_profiles())
