"""AutoWork 的调度、引用、路由和回环安全测试。这里的结果只覆盖当前平台。"""

from __future__ import annotations

import http.client
import inspect
import io
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from autowork.adapters import build_launch
from autowork.cmdresolve import UnsafeCommand, _expand_dp0, _replace_dp0, build_cmd_c_line, parse_wrapper, windows_cmd_argv
from autowork.config import WINDOWS_LAYOUT, clone_profiles, clone_settings
from autowork.discover import _resolve_path, _windows_hints, cursor_node_launch, discover
from autowork.events import decode_chunk
from autowork.intake import apply_settings, clean_task
from autowork.process import (
    ProcessSnapshot,
    _kill_windows_tree,
    _run_bounded,
    _terminate_matching_identity,
    _confirm_identity_gone,
    _exit_code,
    _windows_is_gone,
    _windows_process_snapshot,
    cancel_recorded_tree,
    clear_recorded_identities,
    identity_liveness,
    identity_observation,
    is_gone,
    observe_recorded_tree,
    read_process_creation,
    remembered_identities,
    remember_identities,
    tree_state_from_snapshot,
    kill_tree,
    select_descendant_pids,
    spawn,
    termination_decision,
    windows_cancel_targets,
    windows_kill_argv,
    windows_liveness_from_open,
    windows_liveness_raw,
)
from autowork.server import _requeue
from autowork.probes import _usage_summary, quota_view, run_safe_samples
from autowork.routing import route, validate_profiles
from autowork.security import host_allowed, loopback_host, origin_allowed
from autowork.server import _decide, _materialize, build_server, shutdown_server
from autowork.store import Store, StoreClosed
from autowork.supervisor import Supervisor

ROOT = Path(__file__).resolve().parents[1]


def wait_until(predicate, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class QuoteAndDiscoveryTests(unittest.TestCase):
    def test_cmd_quoting_escapes_metacharacters(self):
        line = build_cmd_c_line([r"C:\Program Files\wrap.cmd", "a & b", "x|y"])
        self.assertNotIn(" & ", line)
        self.assertNotIn("|", line.replace("^|", ""))
        self.assertIn("^&", line)
        self.assertTrue(line.startswith('"') and line.endswith('"'))
        with self.assertRaises(UnsafeCommand):
            build_cmd_c_line(["tool", "第一行\n第二行"])

    def test_wrapper_extracts_codex_home_without_executing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "codex.exe"
            exe.write_text("", encoding="utf-8")
            wrapper = root / "codex.cmd"
            wrapper.write_text(
                '@echo off\r\nsetlocal\r\nset "CODEX_HOME=D:\\MyInstall\\codex-home"\r\n"%~dp0codex.exe" %*\r\n',
                encoding="utf-8",
            )
            parsed = parse_wrapper(wrapper)
            self.assertTrue(parsed.ok)
            self.assertEqual(parsed.env["CODEX_HOME"], r"D:\MyInstall\codex-home")
            self.assertEqual(parsed.prefix, [str(exe)])
            self.assertTrue(parsed.exists)

    def test_unsafe_wrapper_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "agy.cmd"
            wrapper.write_text('@echo off\r\n"C:\\tools\\agy.exe" %* & calc.exe\r\n', encoding="utf-8")
            parsed = parse_wrapper(wrapper)
            self.assertFalse(parsed.ok)

    def test_user_env_overrides_wrapper_and_direct_argv_has_no_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "codex.exe"
            exe.write_bytes(b"")
            wrapper = root / "codex.cmd"
            wrapper.write_text(
                'set "CODEX_HOME=D:\\from-wrapper"\r\n"%~dp0codex.exe" %*\r\n',
                encoding="ascii",
            )
            settings = clone_settings()
            settings["providers"]["codex"]["wrapper"] = str(wrapper)
            settings["providers"]["codex"]["extra_env"] = {"CODEX_HOME": str(root / "home")}
            found = discover("codex", settings)
            self.assertEqual(found["method"], "parsed_wrapper")
            self.assertEqual(found["env"]["CODEX_HOME"], str(root / "home"))
            task = {
                "provider": "codex",
                "prompt": "hello && del C:\\Windows",
                "model": "",
                "codex_sandbox": "read-only",
                "agy_sandbox": False,
            }
            launch = build_launch(task, settings, found, str(root))
            self.assertEqual(launch["argv"][-1], task["prompt"])
            self.assertIn("--sandbox", launch["argv"])
            self.assertIn("read-only", launch["argv"])
            self.assertNotIn("danger-full-access", launch["argv"])
            self.assertNotIn("--force", launch["argv"])

    def test_linux_does_not_pretend_windows_paths_exist(self):
        if os.name == "nt":
            self.skipTest("这条断言只在非 Windows 上检查约定路径不会被误报为已发现")
        with patch("autowork.discover.shutil.which", return_value=None):
            found = discover("agy", clone_settings())
        self.assertEqual(found["state"], "missing")
        self.assertTrue(any("不是 Windows" in note for note in found["notes"]))

    def test_no_shell_true_in_package(self):
        for path in (ROOT / "autowork").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("shell=True", text)
            self.assertNotIn("shell = True", text)

    def test_windows_kill_argv_is_explicit(self):
        argv = windows_kill_argv(42)
        self.assertTrue(argv[0].lower().endswith("taskkill.exe"))
        self.assertIn("system32", argv[0].replace("/", "\\").lower())
        self.assertEqual(argv[1:], ["/PID", "42", "/T", "/F"])
        self.assertNotEqual(argv[0].lower(), "taskkill")

    def test_dp0_users_path_is_not_a_regex_escape(self):
        directory = r"C:\Users\wshys\AppData\Local\Temp\job"
        expanded = _replace_dp0(r"%~dp0codex.exe", directory)
        self.assertEqual(expanded, directory + r"\codex.exe")
        wrapper = Path(r"C:\Users\wshys\AppData\Local\Temp\codex.cmd")
        self.assertEqual(_expand_dp0(r"%~dp0codex.exe", wrapper), r"C:\Users\wshys\AppData\Local\Temp\codex.exe")

    def test_cursor_node_layout_skips_powershell_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version = root / "versions" / "2026.11.17-f532c45"
            version.mkdir(parents=True)
            node = version / "node.exe"
            index = version / "index.js"
            node.write_bytes(b"")
            index.write_text("/* cursor */", encoding="utf-8")
            other = root / "versions" / "2025.01.01-aaaa"
            other.mkdir()
            (other / "node.exe").write_bytes(b"")
            (other / "index.js").write_text("", encoding="utf-8")
            (root / "agent.cmd").write_text(
                '@echo off\r\npowershell -NoProfile -File "%~dp0promote-staged.ps1"\r\n"%~dp0versions\\node.exe" index.js %*\r\n',
                encoding="utf-8",
            )
            launch = cursor_node_launch(root, "2026.11.17-f532c45")
            self.assertEqual(launch["name"], "2026.11.17-f532c45")
            self.assertEqual(launch["others"], ["2025.01.01-aaaa"])
            layout = json.loads(json.dumps(WINDOWS_LAYOUT))
            layout["cursor"]["tree"] = str(root)
            settings = clone_settings()
            settings["cmd_exe_fallback"] = True
            notes: list[str] = []
            resolved = _resolve_path(str(root / "agent.cmd"), "cursor", settings, {}, notes, configured=False)
            self.assertIsNone(resolved)
            self.assertTrue(any("不执行" in note for note in notes))
            with patch("autowork.discover.WINDOWS_LAYOUT", layout):
                found = _windows_hints("cursor", settings, {}, [])
            self.assertEqual(found["state"], "ready")
            self.assertEqual(found["method"], "cursor_node")
            self.assertEqual(found["prefix"], [str(node), str(index)])
            self.assertNotIn("powershell", " ".join(found["prefix"]).lower())
            self.assertNotIn("promote-staged", " ".join(found["prefix"]).lower())
            self.assertTrue(any("没有执行 agent.cmd" in note for note in found["notes"]))
            ready = {
                "state": "ready",
                "exists": True,
                "method": "cursor_node",
                "prefix": [str(node), str(index)],
                "notes": ["没有执行 agent.cmd"],
            }
            with patch("autowork.discover.os.name", "nt"), patch("autowork.discover.shutil.which", return_value=str(root / "agent.cmd")), patch(
                "autowork.discover._resolve_path", return_value=None
            ), patch("autowork.discover._windows_hints", return_value=ready):
                found = discover("cursor", settings)
            self.assertEqual(found["method"], "cursor_node")
            task = {
                "provider": "cursor",
                "prompt": "审查这段代码",
                "model": "",
                "codex_sandbox": "read-only",
                "agy_sandbox": False,
            }
            built = build_launch(task, settings, {**ready, "env": {}}, str(root))
            self.assertEqual(built["argv"][:2], [str(node), str(index)])
            self.assertNotIn("--force", built["argv"])

    def test_explicit_executable_args_are_prefixed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node = root / "node.exe"
            index = root / "index.js"
            node.write_bytes(b"")
            index.write_text("", encoding="utf-8")
            settings = clone_settings()
            settings["providers"]["cursor"]["executable"] = str(node)
            settings["providers"]["cursor"]["executable_args"] = [str(index)]
            found = discover("cursor", settings)
            self.assertEqual(found["prefix"], [str(node), str(index)])
            with self.assertRaises(ValueError):
                apply_settings(settings, {"providers": {"cursor": {"executable_args": ["--force"]}}})

    def test_descendant_selection_skips_protected_pids(self):
        protected = {os.getpid()}
        selected = select_descendant_pids(10, {11: 10, 12: 11, os.getpid(): 11, 0: 10}, protected)
        self.assertEqual(selected, [12, 11, 10])
        self.assertNotIn(os.getpid(), selected)
        self.assertEqual(select_descendant_pids(os.getpid(), {3: os.getpid()}, {os.getpid()}), [])

    def test_bounded_helper_does_not_wait_out_a_sleeper(self):
        started = time.monotonic()
        code = _run_bounded([sys.executable, "-c", "import time; time.sleep(30)"], 0.4)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIsNone(code)

    def test_kill_tree_refuses_current_process(self):
        self.assertEqual(kill_tree(os.getpid()), "skipped")
        self.assertEqual(kill_tree(0), "skipped")

    def test_launch_scripts_do_not_install_or_prefer_store_alias(self):
        bat = (ROOT / "scripts" / "launch.bat").read_text(encoding="ascii")
        ps1 = (ROOT / "scripts" / "launch.ps1").read_text(encoding="utf-8-sig")
        for text in (bat, ps1):
            self.assertIn("AUTOWORK_PYTHON", text)
            self.assertIn("uv\\python", text.replace("/", "\\"))
            self.assertIn("WindowsApps", text)
            self.assertNotIn("uv python install", text)
            self.assertNotIn("setx", text.lower())
        self.assertLess(bat.index("AUTOWORK_PYTHON"), bat.index("where py"))
        self.assertLess(bat.index("uv\\python"), bat.index("where py"))
        self.assertIn("cpython-*-windows-", bat)
        self.assertIn("cpython-*-windows-", ps1)


class RoutingAndAdapterTests(unittest.TestCase):
    def test_default_profiles_route_with_reasons(self):
        settings = clone_settings()
        discoveries = {name: {"state": "missing"} for name in ("agy", "grok", "cursor", "codex", "fixture")}
        low = route({"kind": "问答", "complexity": "低", "provider": "", "model": ""}, clone_profiles(), settings, discoveries)
        self.assertEqual(low["provider"], "agy")
        self.assertTrue(any("适配度" in item for item in low["reasons"]))
        self.assertIn("不会", low["fallback"])
        high = route({"kind": "审查", "complexity": "高", "provider": "", "model": ""}, clone_profiles(), settings, discoveries)
        self.assertEqual(high["provider"], "codex")
        manual = route({"kind": "问答", "complexity": "低", "provider": "cursor", "model": "demo-model"}, clone_profiles(), settings, discoveries)
        self.assertEqual(manual["provider"], "cursor")
        self.assertEqual(manual["model"], "demo-model")
        self.assertTrue(any("手动指定" in item for item in manual["reasons"]))

    def test_claude_joins_code_assignment(self):
        from autowork.jobs import assign

        discoveries = {name: {"state": "ready"} for name in ("agy", "grok", "cursor", "codex", "claude")}
        stages, idle = assign("code", clone_profiles(), discoveries)
        by_role = {item["role"]: item["provider"] for item in stages}
        self.assertEqual(by_role, {"plan": "claude", "code": "cursor", "review": "codex"})
        self.assertEqual({item["provider"] for item in idle}, {"agy", "grok"})
        names = [item["name"] for item in stages] + [item["name"] for item in idle]
        self.assertIn("Claude", names)
        # agy 有已知额度（59%），排在额度未知的 CLI 前面。
        answer, _rest = assign("qa", clone_profiles(), discoveries, "", frozenset(), {"agy": 59.0})
        self.assertEqual(answer[0]["provider"], "agy")

    def test_rihui_users_stay_in_config_file(self):
        from autowork.rihui import list_accounts, login, session_user, set_account

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            path = Path(tmp) / "rihui.users.json"
            os.environ["RIHUI_USERS"] = str(path)
            try:
                self.assertEqual(list_accounts(store), [])
                self.assertIsNone(login(store, "rihui", "secret12"))
                set_account(store, "rihui", "secret12", "日汇")
                self.assertTrue(path.is_file())
                saved = path.read_text(encoding="utf-8")
                self.assertIn("rihui", saved)
                self.assertNotIn("autowork.db", saved)
                self.assertIsNone(login(store, "rihui", "wrong-pass"))
                token = login(store, "rihui", "secret12")
                self.assertEqual(session_user(store, token)["username"], "rihui")
                self.assertEqual(session_user(store, "") , {})
                sessions = Path(tmp) / "rihui.sessions.json"
                self.assertTrue(sessions.is_file())
                self.assertNotIn(token, path.read_text(encoding="utf-8"))
                import autowork.rihui as rihui
                rihui._SESSIONS.clear()
                rihui._CACHE_PATH = None
                self.assertEqual(session_user(store, token)["username"], "rihui")
            finally:
                os.environ.pop("RIHUI_USERS", None)
                store.close()

    def test_video_images_go_to_grok(self):
        from autowork.jobs import create_job

        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                job = create_job(store, {"mode": "qa", "prompt": "生成视频，海边走路", "images": [{"data": png}]}, owner="rihui")
                self.assertEqual(job["stages"][0]["provider"], "grok")
                self.assertEqual(job["stages"][0]["label"], "视频")
                self.assertEqual(job["images"], ["1.png"])
                task = store.get_task(job["stages"][0]["task_id"])
                self.assertIn("reference_to_video", task["prompt"])
                self.assertIn("只调用一次", task["prompt"])
                self.assertIn("duration 必须用 6", task["prompt"])
                self.assertNotIn("video.mp4", task["prompt"])
                long_job = create_job(store, {"mode": "qa", "prompt": "生成15秒视频，海边走路", "images": [{"data": png}]}, owner="rihui")
                long_task = store.get_task(long_job["stages"][0]["task_id"])
                self.assertIn("duration 必须用 15", long_task["prompt"])
                self.assertTrue(task["detail"]["grok_video"])
                self.assertFalse(task["detail"]["grok_verbatim"])
                self.assertTrue((Path(task["cwd"]) / "1.png").is_file())
                self.assertNotIn("--always-approve", task["prompt"])
            finally:
                store.close()

    def test_image_analysis_stays_a_reply(self):
        from autowork.jobs import create_job

        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                job = create_job(store, {"mode": "qa", "prompt": "分析内容", "images": [{"data": png}]}, owner="rihui")
                self.assertEqual(job["mode"], "qa")
                self.assertEqual(job["stages"][0]["provider"], "grok")
                self.assertEqual(job["stages"][0]["role"], "answer")
                task = store.get_task(job["stages"][0]["task_id"])
                self.assertIn("不要生成视频", task["prompt"])
                self.assertIn("分析内容", task["prompt"])
                self.assertNotIn("只调用一次", task["prompt"])
                self.assertFalse(task["detail"]["grok_video"])
                self.assertTrue(task["detail"]["grok_images"])
                self.assertTrue((Path(task["cwd"]) / "1.png").is_file())
            finally:
                store.close()

    def test_same_cli_waits_in_queue_order_while_others_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                def add(provider: str, text: str) -> str:
                    spec = clean_task(
                        {"title": text, "prompt": text, "kind": "问答", "complexity": "低", "provider": "fixture", "fixture_mode": "success", "timeout_sec": 30},
                        store.settings(),
                        store.data_dir,
                        allow_internal_modes=True,
                    )
                    fields = _materialize(spec, _decide(store, spec))
                    fields["provider"] = provider
                    return store.insert_task(fields)["id"]

                first = add("grok", "第一个问题")
                second = add("grok", "第二个问题")
                third = add("agy", "第三个问题")
                self.assertEqual(store.take_next_queued("t")["id"], first)
                self.assertEqual(store.take_next_queued("t")["id"], third)
                self.assertIsNone(store.take_next_queued("t"))
                self.assertTrue(store.finish(first, "succeeded"))
                self.assertEqual(store.take_next_queued("t")["id"], second)
            finally:
                store.close()

    def test_video_duration_reads_arabic_and_chinese_seconds(self):
        from autowork.jobs import _video_duration

        self.assertEqual(_video_duration("生成15秒视频"), 15)
        self.assertEqual(_video_duration("生成五秒视频"), 5)
        self.assertEqual(_video_duration("生成十二秒视频"), 12)
        self.assertEqual(_video_duration("生成视频"), 6)
        self.assertEqual(_video_duration("生成99秒视频"), 15)

    def test_agy_usage_reads_the_tightest_remaining_percent(self):
        from autowork.probes import _agy_remaining

        payload = {
            "status": "SUCCESS",
            "response": "Gemini Models\tWeekly Limit Remaining\t59%\t2026-12-09T02:16:21Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t100%\t2026-12-04T21:43:37Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n",
        }
        self.assertEqual(_agy_remaining(payload), 59.0)
        self.assertIsNone(_agy_remaining({"response": "没有配额行"}))

    def test_shared_quota_borrows_the_partner_sample(self):
        from autowork.probes import remaining_percent

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                sampled = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                store.set_kv("probe:cursor:usage", json.dumps({"sampled_at": sampled, "remaining_percent": 40.0}))
                self.assertEqual(remaining_percent(store, "grok"), 40.0)
                self.assertEqual(remaining_percent(store, "cursor"), 40.0)
                self.assertIsNone(remaining_percent(store, "codex"))
            finally:
                store.close()

    def test_queue_skips_blocked_cli_while_probing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                def add(provider: str) -> str:
                    spec = clean_task(
                        {"title": provider, "prompt": provider, "kind": "问答", "complexity": "低", "provider": "fixture", "fixture_mode": "success", "timeout_sec": 30},
                        store.settings(),
                        store.data_dir,
                        allow_internal_modes=True,
                    )
                    fields = _materialize(spec, _decide(store, spec))
                    fields["provider"] = provider
                    return store.insert_task(fields)["id"]

                agy_task = add("agy")
                grok_task = add("grok")
                self.assertEqual(store.take_next_queued("t", blocked=frozenset({"agy"}))["id"], grok_task)
                self.assertIsNone(store.take_next_queued("t", blocked=frozenset({"agy"})))
                self.assertEqual(store.take_next_queued("t")["id"], agy_task)
            finally:
                store.close()

    def test_auto_qa_prefers_idle_then_known_quota(self):
        from autowork.jobs import assign

        profiles = clone_profiles()
        for item in profiles:
            if item["provider"] in {"agy", "grok"}:
                item["enabled"] = True
                item["suitability"]["问答"] = 80
            else:
                item["enabled"] = False
        ready = {name: {"state": "ready"} for name in ("agy", "grok", "cursor", "codex", "claude")}

        def pick(busy, quota):
            stages, _ = assign("qa", profiles, ready, "", frozenset(busy), quota)
            return stages[0]["provider"]

        self.assertEqual(pick(set(), {"agy": 59.0, "grok": None}), "agy")
        self.assertEqual(pick(set(), {"agy": 10.0, "grok": 50.0}), "grok")
        self.assertEqual(pick({"agy"}, {"agy": 59.0, "grok": None}), "grok")
        # 额度未知时按本地能力/偏好，不把订阅价格当作可用额度。
        self.assertEqual(pick(set(), {}), "agy")

    def test_image_bytes_do_not_fill_the_log(self):
        from autowork.supervisor import log_text

        self.assertEqual(log_text("这是一张室内照片。"), "这是一张室内照片。")
        dumped = "〔出〕" + ("A" * 1700)
        self.assertEqual(log_text(dumped), "〔二进制内容已省略〕\n")

    def test_customer_text_reads_antigravity_response(self):
        from autowork.jobs import customer_text

        log = "\n".join(
            [
                '〔出〕{"event":"init","init":{"tools":["run_command"]}}',
                '〔出〕{"event":"step_update","step_update":{"text_delta":"可以的"}}',
                '〔出〕{"event":"step_update","step_update":{"text_delta":"，先画原理图。"}}',
                '〔出〕{"event":"result","result":{"status":"SUCCESS","response":"可以的，先画原理图。"}}',
            ]
        )
        self.assertEqual(customer_text(log), "可以的，先画原理图。")
        streamed = "\n".join(log.splitlines()[:-1])
        self.assertEqual(customer_text(streamed), "可以的，先画原理图。")
        blob = "A" * 300
        grok = "\n".join([blob, '〔出〕{"type":"text","data":"正在生成"}'])
        self.assertEqual(customer_text(grok), "正在生成")

    def test_chat_keeps_only_the_final_video(self):
        from autowork.jobs import _video_names

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "1.mp4").write_bytes(b"0" * 1200)
            (folder / "2.mp4").write_bytes(b"0" * 1200)
            final = folder / "成片.mp4"
            final.write_bytes(b"0" * 2000)
            self.assertEqual(_video_names(str(folder)), ["成片.mp4"])

    def test_faststart_moves_index_before_media(self):
        from autowork.jobs import _faststart, _top_boxes

        def box(kind: bytes, payload: bytes) -> bytes:
            return (len(payload) + 8).to_bytes(4, "big") + kind + payload

        stco = box(b"stco", b"\x00\x00\x00\x00" + (1).to_bytes(4, "big") + (48).to_bytes(4, "big"))
        moov = box(b"moov", box(b"stbl", stco))
        raw = box(b"ftyp", b"isom" + b"\x00" * 4) + box(b"mdat", b"x" * 16) + moov
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "成片.mp4"
            path.write_bytes(raw)
            _faststart(path)
            kinds = [item[0] for item in _top_boxes(path.read_bytes())]
            self.assertLess(kinds.index(b"moov"), kinds.index(b"mdat"))

    def test_profiles_reject_score_and_bypass_model(self):
        profiles = clone_profiles()
        profiles[0]["suitability"]["问答"] = 140
        with self.assertRaises(ValueError):
            validate_profiles(profiles)
        profiles = clone_profiles()
        profiles[0]["model"] = "--force"
        with self.assertRaises(ValueError):
            validate_profiles(profiles)

    def test_real_argv_never_adds_bypass_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = '--force\n你好 && whoami > pwned'
            for provider, filename in (("agy", "agy"), ("grok", "grok"), ("cursor", "agent"), ("codex", "codex"), ("claude", "claude")):
                exe = root / f"{filename} 程序"
                exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
                settings = clone_settings()
                settings["providers"][provider]["executable"] = str(exe)
                settings["providers"]["cursor"]["trust_workspace"] = False
                found = discover(provider, settings)
                task = {
                    "provider": provider,
                    "prompt": prompt,
                    "model": "",
                    "codex_sandbox": "read-only",
                    "agy_sandbox": False,
                }
                launch = build_launch(task, settings, found, str(root))
                self.assertEqual(launch["argv"].count(prompt), 1)
                for arg in launch["argv"]:
                    if arg == prompt:
                        continue
                    self.assertNotIn(arg, {"--force", "-f", "--yolo", "--always-approve", "--dangerously-skip-permissions", "danger-full-access"})
                if provider in {"agy", "grok"}:
                    self.assertEqual(launch["argv"][launch["argv"].index("-p") + 1], prompt)
                if provider == "cursor":
                    self.assertNotIn("--trust", launch["argv"])
                    self.assertEqual(launch["argv"][-1], prompt)
                if provider == "grok":
                    self.assertIn("--no-auto-update", launch["argv"])
                    self.assertNotIn("--always-approve", launch["argv"])
                if provider == "claude":
                    self.assertIn("--permission-mode", launch["argv"])
                    self.assertEqual(launch["argv"][launch["argv"].index("--permission-mode") + 1], "plan")
                    self.assertNotIn("bypassPermissions", launch["argv"])
                    self.assertNotIn("--dangerously-skip-permissions", launch["argv"])

    def test_cmd_fallback_quotes_prompt_when_explicitly_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "agy.cmd"
            wrapper.write_text("echo unsafe & calc\r\n", encoding="ascii")
            settings = clone_settings()
            settings["cmd_exe_fallback"] = True
            settings["providers"]["agy"]["wrapper"] = str(wrapper)
            found = discover("agy", settings)
            self.assertEqual(found["method"], "cmd_exe")
            task = {"provider": "agy", "prompt": "a & b", "model": "", "agy_sandbox": False, "codex_sandbox": "read-only"}
            launch = build_launch(task, settings, found, tmp)
            self.assertEqual(launch["argv"][1:4], ["/d", "/s", "/c"])
            self.assertNotIn(" & ", launch["argv"][4])
            self.assertIn("^&", launch["argv"][4])

    def test_settings_and_task_reject_fallback(self):
        updated = apply_settings(clone_settings(), {"concurrency": 3})
        self.assertEqual(updated["concurrency"], 3)
        with self.assertRaises(ValueError):
            apply_settings(clone_settings(), {"concurrency": 9})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                clean_task({"title": "x", "prompt": "y", "kind": "问答", "complexity": "低", "fallback_provider": "grok"}, clone_settings(), Path(tmp))
            with self.assertRaises(ValueError):
                clean_task({"title": "x", "prompt": "y", "kind": "问答", "complexity": "低", "model": "--force"}, clone_settings(), Path(tmp))

    def test_quota_views_do_not_invent_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            for provider, state in (("cursor", "unknown"), ("codex", "unknown"), ("claude", "unknown"), ("agy", "needs_validation"), ("grok", "needs_validation")):
                account = quota_view(provider, store)["account"]
                self.assertEqual(account["state"], state)
                self.assertIsNone(account["sampled_at"])
                blob = json.dumps(account, ensure_ascii=False)
                self.assertNotIn("remaining", blob)
                self.assertNotIn("reset_time", blob)
            state, _summary, extra = _usage_summary(
                "agy",
                0,
                json.dumps({"command": {"name": "usage", "data": {"groups": [{"name": "示例", "remaining_fraction": 0.5}]}}}),
                "",
            )
            self.assertEqual(state, "unverified_sample")
            self.assertEqual(extra["fields"]["groups"][0]["remaining_fraction"], 0.5)
            self.assertNotIn("reset_time", extra["fields"]["groups"][0])
            store.close()

    def test_gb18030_decoder(self):
        self.assertEqual(decode_chunk("中文".encode("gb18030"), "gb18030"), "中文")


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.supervisor = Supervisor(self.store)
        self.supervisor.start()

    def tearDown(self):
        self.supervisor.stop()
        self.store.close()
        self.tmp.cleanup()

    def enqueue(self, **kwargs):
        body = {
            "title": kwargs.get("title", "夹具任务"),
            "prompt": kwargs.get("prompt", "只是夹具"),
            "kind": "问答",
            "complexity": "低",
            "provider": "fixture",
            "fixture_mode": kwargs.get("mode", "success"),
            "timeout_sec": kwargs.get("timeout", 10),
            "cwd": kwargs.get("cwd", ""),
            "fixture_ready": kwargs.get("ready", ""),
            "fixture_release": kwargs.get("release", ""),
            "fixture_seconds": kwargs.get("seconds", ""),
        }
        spec = clean_task(body, self.store.settings(), self.store.data_dir, allow_internal_modes=True)
        return self.store.insert_task(_materialize(spec, _decide(self.store, spec)))

    def test_success_fail_stream_unicode_and_no_fallback(self):
        cwd = Path(self.tmp.name) / "工作 目录"
        cwd.mkdir()
        prompt = '咖啡 café 🧪 && echo injected\n--force'
        streamed = self.enqueue(title="流式", mode="stream", prompt="流式中文")
        coded = self.enqueue(title="中文", mode="unicode", prompt=prompt, cwd=str(cwd))
        failed = self.enqueue(title="失败", mode="fail")
        approved = self.enqueue(title="批准", mode="approval")
        denied = self.enqueue(title="登录", mode="auth")
        self.supervisor.wake()
        ids = [streamed["id"], coded["id"], failed["id"], approved["id"], denied["id"]]
        self.assertTrue(wait_until(lambda: all(self.store.get_task(item)["status"] not in {"queued", "running"} for item in ids), 12))
        self.assertEqual(self.store.get_task(streamed["id"])["status"], "succeeded")
        self.assertIn("流式中文", self.store.read_log(streamed["id"], 0)["text"])
        self.assertTrue(self.store.list_events(streamed["id"]))
        text = self.store.read_log(coded["id"], 0)["text"]
        self.assertIn("咖啡 café 🧪", text)
        self.assertIn(f"CWD={cwd}", text)
        argv_line = next(line for line in text.splitlines() if line.startswith("〔出〕ARGV=") or line.startswith("ARGV="))
        argv = json.loads(argv_line.split("ARGV=", 1)[1])
        self.assertEqual(argv[argv.index("--prompt") + 1], prompt)
        self.assertEqual(self.store.get_task(failed["id"])["status"], "failed")
        self.assertEqual(self.store.get_task(approved["id"])["status"], "approval_required")
        auth_task = self.store.get_task(denied["id"])
        self.assertEqual(auth_task["status"], "failed")
        self.assertIn("登录", auth_task["error"])
        time.sleep(0.4)
        self.assertEqual(len([task for task in self.store.list_tasks(20) if task["title"] == "失败"]), 1)
        self.assertTrue(all(task["mock"] for task in self.store.list_tasks(20)))

    def _assert_recorded_end(self, task_id, pids, confirmed):
        ended = wait_until(lambda: self.store.get_task(task_id)["status"] not in {"queued", "running"}, 8)
        task = self.store.get_task(task_id)
        self.assertTrue(ended, f"任务仍是 {task['status']}")
        gone = {pid: is_gone(pid) for pid in pids}
        if task["status"] == confirmed:
            self.assertTrue(all(gone.values()), gone)
            self.assertNotIn("没有确认", task["error"] or "")
            return
        self.assertEqual(task["status"], "unconfirmed", task["status"])
        self.assertIn("没有确认", task["error"] or "")
        if any(not value for value in gone.values()):
            return
        # 状态先变成未确认，随后 PID 才退出。is_gone 为 True 表示已经退出。
        # 这种转变必须把记录改成预期结果；一直停在未确认就是当时已经不成立。
        reconciled = wait_until(lambda: self.store.get_task(task_id)["status"] == confirmed, 2)
        task = self.store.get_task(task_id)
        gone_later = {pid: is_gone(pid) for pid in pids}
        self.assertTrue(
            reconciled and task["status"] == confirmed,
            "未确认写在记下的 PID 已经全部退出之后，而且没有改成 "
            f"{confirmed}。is_gone 为 True 表示该 PID 已不在：{gone_later}；"
            f"当前状态 {task['status']}；{task['error']}",
        )
        self.assertTrue(all(gone_later.values()), gone_later)
        self.assertNotIn("没有确认", task["error"] or "")

    def test_timeout_cancel_grandchild_and_concurrency(self):
        started = []
        failed = None
        try:
            ready_timeout = Path(self.tmp.name) / "timeout.ready"
            timed = self.enqueue(title="超时", mode="hold", timeout=5, seconds=30, ready=str(ready_timeout))
            self.supervisor.wake()
            self.assertTrue(wait_until(lambda: ready_timeout.exists(), 6))
            started.append(int(ready_timeout.read_text(encoding="utf-8").strip()))
            self._assert_recorded_end(timed["id"], started[-1:], "timed_out")

            ready_cancel = Path(self.tmp.name) / "cancel.ready"
            cancelled = self.enqueue(title="取消", mode="hold", timeout=30, seconds=30, ready=str(ready_cancel))
            self.supervisor.wake()
            self.assertTrue(wait_until(lambda: ready_cancel.exists(), 6))
            started.append(int(ready_cancel.read_text(encoding="utf-8").strip()))
            self.assertTrue(self.supervisor.cancel(cancelled["id"]))
            self._assert_recorded_end(cancelled["id"], started[-1:], "cancelled")

            ready_tree = Path(self.tmp.name) / "tree.ready"
            tree = self.enqueue(title="进程树", mode="grandchild", timeout=30, seconds=30, ready=str(ready_tree))
            self.supervisor.wake()
            self.assertTrue(wait_until(lambda: ready_tree.exists() and len(ready_tree.read_text(encoding="utf-8").split()) >= 3, 6))
            pids = [int(item) for item in ready_tree.read_text(encoding="utf-8").split()]
            started.extend(pids)
            self.assertTrue(self.supervisor.cancel(tree["id"]))
            self._assert_recorded_end(tree["id"], pids, "cancelled")
        except Exception as exc:
            failed = exc
        still = []
        for pid in started:
            if not is_gone(pid):
                kill_tree(pid)
            if not wait_until(lambda pid=pid: is_gone(pid), 2):
                still.append(pid)
        if failed is not None:
            raise failed
        if still:
            self.fail(f"有界清理后夹具进程仍在: {still}")

        release = Path(self.tmp.name) / "release"
        reads = [Path(self.tmp.name) / f"hold-{index}.ready" for index in range(3)]
        tasks = [
            self.enqueue(title=f"并发{index}", mode="hold", timeout=20, seconds=20, ready=str(reads[index]), release=str(release))
            for index in range(3)
        ]
        self.supervisor.wake()
        # 同一个 CLI 同一时间只跑一个，后面的排队等它结束。
        self.assertTrue(wait_until(lambda: reads[0].exists() and all(self.store.get_task(item["id"])["status"] == "queued" for item in tasks[1:]), 8))
        self.assertEqual(self.store.count_status("running"), 1)
        self.assertFalse(reads[1].exists())
        self.assertTrue(self.supervisor.cancel(tasks[2]["id"]))
        release.write_text("go", encoding="utf-8")
        self.assertTrue(wait_until(lambda: all(self.store.get_task(item["id"])["status"] not in {"queued", "running"} for item in tasks), 8))
        self.assertEqual(self.store.get_task(tasks[2]["id"])["status"], "cancelled")
        self.assertFalse(reads[2].exists())
        self.assertEqual(self.store.get_task(tasks[0]["id"])["status"], "succeeded")
        self.assertEqual(self.store.get_task(tasks[1]["id"])["status"], "succeeded")
        self.assertTrue(reads[1].exists())

    def test_restart_does_not_adopt_or_kill_recorded_process(self):
        ready = Path(self.tmp.name) / "orphan.ready"
        task = self.enqueue(title="残留", mode="hold", timeout=30, seconds=30, ready=str(ready))
        self.supervisor.wake()
        self.assertTrue(wait_until(lambda: ready.exists(), 6))
        pid = int(ready.read_text(encoding="utf-8").strip())
        other = Store(Path(self.tmp.name))
        restarted = Supervisor(other)
        try:
            recovered = restarted.start()
            self.assertEqual(recovered, 1)
            self.assertEqual(other.get_task(task["id"])["status"], "interrupted")
            time.sleep(0.3)
            self.assertFalse(is_gone(pid))
        finally:
            restarted.stop()
            other.close()
            result = kill_tree(pid)
            self.assertNotIn(result, {"timed_out", "failed"})
            self.assertTrue(
                wait_until(lambda: is_gone(pid), 8),
                "fixture PID was still alive after bounded cleanup of only that PID",
            )

    def test_spawn_unicode_path_and_history_limit(self):
        folder = Path(self.tmp.name) / "夹 具"
        folder.mkdir()
        script = folder / "fake cli.py"
        shutil.copy(ROOT / "autowork" / "fixtures" / "fake_cli.py", script)
        proc = spawn([sys.executable, str(script), "--mode", "success"], env=os.environ.copy(), cwd=str(folder))
        out, _err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("夹具", out.decode("utf-8"))
        for index in range(3):
            self.enqueue(title=f"历史{index}", mode="success", timeout=10)
        self.supervisor.wake()
        self.assertTrue(wait_until(lambda: self.store.count_status("succeeded") >= 3, 8))
        self.store.prune(1)
        terminal = [task for task in self.store.list_tasks(20) if task["status"] == "succeeded"]
        self.assertEqual(len(terminal), 1)


class HttpSecurityTests(unittest.TestCase):
    def test_bind_rejects_public_host(self):
        self.assertEqual(loopback_host("0.0.0.0"), "0.0.0.0")
        self.assertEqual(loopback_host("127.0.0.1"), "127.0.0.1")
        with self.assertRaises(SystemExit):
            loopback_host("192.168.1.8")
        self.assertFalse(host_allowed("evil.example:47321", 47321))
        self.assertTrue(host_allowed("inner4.mjytech.com:47321", 47321))
        self.assertTrue(origin_allowed("http://inner4.mjytech.com:47321", None, 47321))
        self.assertFalse(origin_allowed("http://evil.example", None, 47321))
        self.assertTrue(origin_allowed("http://127.0.0.1:47321", None, 47321))
        self.assertTrue(host_allowed("192.168.1.8:47321", 47321))
        self.assertTrue(origin_allowed("http://192.168.1.8:47321", None, 47321))
        self.assertTrue(host_allowed("[::1]:47321", 47321))
        self.assertFalse(host_allowed("192.168.001.8:47321", 47321))

    def test_closed_store_rejects_later_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.close()
            with self.assertRaises(StoreClosed):
                store.set_kv("probe", "{}")
            store.close()

    def test_safe_samples_stop_does_not_spawn(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            stop = threading.Event()
            stop.set()
            try:
                with patch("autowork.probes.spawn", side_effect=AssertionError("stop must not spawn")):
                    result = run_safe_samples(store.settings(), store, stop=stop)
                self.assertEqual(result["samples"], [])
                self.assertIn("未运行配额命令", result["usage"])
            finally:
                store.close()

    def test_loopback_session_and_fixture_task(self):
        def fixture_safe_samples(settings, store, stop=None):
            if stop is not None and stop.is_set():
                return {"samples": [], "usage": "未运行配额命令，也没有发送提示词。服务正在关闭，剩余采样没有启动。"}
            samples = [
                {"provider": provider, "kind": kind, "state": "unknown", "summary": "夹具没有运行命令"}
                for provider in ("agy", "grok", "cursor", "codex")
                for kind in ("version", "auth")
            ]
            return {
                "samples": samples,
                "usage": "未运行配额命令，也没有发送提示词。账户配额仍保持未知或需验证。",
            }

        with tempfile.TemporaryDirectory() as tmp, patch(
            "autowork.probes.spawn", side_effect=AssertionError("fixture HTTP must not spawn")
        ):
            httpd, store, supervisor, token = build_server(Path(tmp), 0, safe_samples=fixture_safe_samples)
            port = httpd.bind_port
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                self.assertEqual(httpd.server_address[0], "127.0.0.1")
                host = f"127.0.0.1:{port}"
                denied = self.request(port, "GET", "/api/overview", host)
                self.assertEqual(denied.status, 403)
                self.assertIsNone(denied.getheader("Access-Control-Allow-Origin"))
                options = self.request(port, "OPTIONS", "/api/tasks", host, origin="http://evil.example")
                self.assertEqual(options.status, 403)
                self.assertIsNone(options.getheader("Access-Control-Allow-Origin"))
                bad_host = self.request(port, "GET", "/", f"evil.example:{port}")
                self.assertEqual(bad_host.status, 421)
                bootstrap = self.request(port, "GET", f"/?token={token}", host)
                self.assertEqual(bootstrap.status, 303)
                cookie = bootstrap.getheader("Set-Cookie")
                self.assertIn("HttpOnly", cookie)
                self.assertIn("SameSite=Strict", cookie)
                no_header = self.request(port, "POST", "/api/tasks", host, cookie=cookie, origin=f"http://127.0.0.1:{port}", body={"title": "x"})
                self.assertEqual(no_header.status, 403)
                bad_origin = self.request(
                    port, "POST", "/api/tasks", host, cookie=cookie, origin="http://evil.example",
                    token=token, body={"title": "x", "prompt": "y", "kind": "问答", "complexity": "低"},
                )
                self.assertEqual(bad_origin.status, 403)
                rejected = self.request(
                    port, "POST", "/api/tasks", host, cookie=cookie, origin=f"http://127.0.0.1:{port}",
                    token=token, body={"title": "x", "prompt": "y", "kind": "问答", "complexity": "低", "fallback_provider": "grok"},
                )
                self.assertEqual(rejected.status, 400)
                bare_probe = self.request(port, "POST", "/api/probe/safe", host, body={})
                self.assertEqual(bare_probe.status, 403)
                self.assertIn("Origin", bare_probe.body.decode("utf-8"))
                self.assertIsNone(bare_probe.getheader("Access-Control-Allow-Origin"))
                sampled = self.request(
                    port, "POST", "/api/probe/safe", host, cookie=cookie, origin=f"http://127.0.0.1:{port}",
                    token=token, body={},
                )
                self.assertEqual(sampled.status, 200)
                payload = json.loads(sampled.body)
                kinds = {item["kind"] for item in payload["samples"]}
                self.assertEqual(kinds, {"version", "auth"})
                self.assertNotIn("remaining", sampled.body.decode("utf-8"))
                self.assertIn("未运行配额命令", payload["usage"])
                created = self.request(
                    port, "POST", "/api/tasks", host, cookie=cookie, origin=f"http://127.0.0.1:{port}",
                    token=token,
                    body={
                        "title": "界面夹具",
                        "prompt": "流式中文 café",
                        "kind": "问答",
                        "complexity": "低",
                        "provider": "fixture",
                        "fixture_mode": "unicode",
                        "timeout_sec": 15,
                    },
                )
                self.assertEqual(created.status, 201)
                task_id = json.loads(created.body)["task"]["id"]
                self.assertTrue(wait_until(lambda: store.get_task(task_id)["status"] == "succeeded", 8))
                page = self.request(port, "GET", "/", host, cookie=cookie)
                self.assertEqual(page.status, 200)
                script = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
                text = page.body.decode("utf-8") + script
                for label in ("自动工单", "问答", "改代码", "规划", "编码", "审查", "Claude"):
                    self.assertIn(label, text)
                profiles = self.request(port, "GET", "/api/profiles", host, cookie=cookie, token=token)
                self.assertIn("不是实时模型榜", profiles.body.decode("utf-8"))
            finally:
                shutdown_server(httpd, supervisor, store, thread)

    def request(self, port, method, path, host, *, cookie="", origin="", token="", body=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Host": host}
        payload = None
        if cookie:
            headers["Cookie"] = cookie.split(";", 1)[0]
        if origin:
            headers["Origin"] = origin
        if token:
            headers["X-AutoWork-Token"] = token
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            response.body = response.read()
            return response
        finally:
            sock = getattr(connection, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            connection.close()


def _root_exit_diagnostic(proc, pid: int) -> str:
    parts = [f"pid={pid}", f"returncode={proc.poll()}", f"is_gone={is_gone(pid)}"]
    if os.name == "nt":
        parts.append(f"raw={windows_liveness_raw(pid)}")
    return " ".join(parts)


def _stop_recorded_identities(identities: dict[int, int]) -> None:
    """只结束创建时间仍然相符的记下的 PID。不按父子表扩大范围。"""
    for pid, creation in identities.items():
        if identity_liveness(pid, creation) != "present":
            continue
        if os.name == "nt":
            _terminate_matching_identity(pid, creation)
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _linux_parent_map(pids: list[int]) -> dict[int, int]:
    parent_of = {}
    for pid in pids:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        marker = stat.rfind(")")
        parent_of[pid] = int(stat[marker + 2 :].split()[1])
    return parent_of


def _bare_newlines(data: bytes) -> tuple[int, int]:
    bare_lf = 0
    bare_cr = 0
    for index, value in enumerate(data):
        if value == 10 and (index == 0 or data[index - 1] != 13):
            bare_lf += 1
        if value == 13 and (index + 1 >= len(data) or data[index + 1] != 10):
            bare_cr += 1
    return bare_lf, bare_cr


def _cp936_fold(data: bytes) -> bytes:
    """Model a code-page 936 reader that consumes a lead byte plus the next byte.

    This is the Windows PowerShell 5 behavior that turns a UTF-8 Chinese script
    with no BOM into a file whose ASCII quotes no longer match. It is not a
    Windows process.
    """
    folded = bytearray()
    index = 0
    while index < len(data):
        value = data[index]
        if 0x81 <= value <= 0xFE and index + 1 < len(data):
            folded.append(0x3F)
            index += 2
        else:
            folded.append(value)
            index += 1
    return bytes(folded)


class WindowsSemanticsTests(unittest.TestCase):
    """Mocked Windows semantics. Nothing here runs cmd.exe, PowerShell, or taskkill.
    A pass is not a Windows runtime pass.
    """

    def test_launch_bat_crlf_survives_zip_bytes(self):
        bat = (ROOT / "scripts" / "launch.bat").read_bytes()
        bare_lf, bare_cr = _bare_newlines(bat)
        self.assertGreater(bat.count(b"\r\n"), 0)
        self.assertEqual(bare_lf, 0)
        self.assertEqual(bare_cr, 0)
        self.assertFalse(bat.startswith(b"\xef\xbb\xbf"))
        bat.decode("ascii")
        self.assertIn(b'set "AUTOWORK_HOST=127.0.0.1"\r\n', bat)
        self.assertNotIn(b"\nset", bat.replace(b"\r\n", b""))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(ROOT / "scripts" / "launch.bat", "scripts/launch.bat")
        with zipfile.ZipFile(buffer) as archive:
            stored = archive.read("scripts/launch.bat")
        self.assertEqual(stored, bat)
        stored_lf, stored_cr = _bare_newlines(stored)
        self.assertEqual(stored.count(b"\r\n"), bat.count(b"\r\n"))
        self.assertEqual((stored_lf, stored_cr), (0, 0))

    def test_launch_ps1_bom_and_ascii_keep_quotes_under_ansi_read(self):
        broken = 'Write-Host "没有找到可用的 Python 3.11+。"\n'.encode("utf-8")
        self.assertEqual(broken.count(0x22) % 2, 0)
        self.assertEqual(_cp936_fold(broken).count(0x22) % 2, 1)
        as_utf8 = (b"\xef\xbb\xbf" + broken).decode("utf-8-sig")
        self.assertEqual(as_utf8.count('"') % 2, 0)

        ps1 = (ROOT / "scripts" / "launch.ps1").read_bytes()
        self.assertTrue(ps1.startswith(b"\xef\xbb\xbf"))
        body = ps1[3:]
        body.decode("ascii")
        bare_lf, bare_cr = _bare_newlines(body)
        self.assertGreater(body.count(b"\r\n"), 0)
        self.assertEqual(bare_lf, 0)
        self.assertEqual(bare_cr, 0)
        for encoding in ("ascii", "cp1252", "gb18030"):
            text = body.decode(encoding)
            self.assertEqual(text.count('"') % 2, 0, encoding)
            self.assertEqual(text.count("'") % 2, 0, encoding)
        folded = _cp936_fold(body)
        self.assertEqual(folded.count(0x22) % 2, 0)
        self.assertEqual(folded.count(0x27) % 2, 0)
        self.assertEqual(ps1.decode("utf-8-sig").count('"') % 2, 0)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(ROOT / "scripts" / "launch.ps1", "scripts/launch.ps1")
        with zipfile.ZipFile(buffer) as archive:
            self.assertEqual(archive.read("scripts/launch.ps1"), ps1)

    def test_gitattributes_disables_text_conversion(self):
        attrs = (ROOT / ".gitattributes").read_bytes()
        normalized = attrs.replace(b"\r\n", b"\n").decode("ascii")
        self.assertIn("scripts/launch.bat -text\n", normalized)
        self.assertIn("scripts/launch.ps1 -text\n", normalized)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = os.environ.copy()
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["GIT_CONFIG_SYSTEM"] = os.devnull
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            env.pop("GIT_DIR", None)
            env.pop("GIT_WORK_TREE", None)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, env=env)
            subprocess.run(["git", "config", "core.autocrlf", "true"], cwd=repo, check=True, capture_output=True, env=env)
            (repo / ".gitattributes").write_bytes(b"scripts/launch.bat -text\nscripts/launch.ps1 -text\n")
            (repo / "scripts").mkdir()
            hostile = repo / "hostile.txt"
            hostile.write_bytes(b"line\r\n")
            hostile_filtered = subprocess.run(
                ["git", "hash-object", "--path", "hostile.txt", str(hostile)],
                cwd=repo,
                env=env,
                check=True,
                capture_output=True,
            ).stdout.decode().strip()
            hostile_plain = subprocess.run(
                ["git", "hash-object", "--no-filters", str(hostile)],
                cwd=repo,
                env=env,
                check=True,
                capture_output=True,
            ).stdout.decode().strip()
            self.assertNotEqual(hostile_filtered, hostile_plain)
            for rel in ("scripts/launch.bat", "scripts/launch.ps1"):
                raw = (ROOT / rel).read_bytes()
                target = repo / rel
                target.write_bytes(raw)
                filtered = subprocess.run(
                    ["git", "hash-object", "--path", rel, str(target)],
                    cwd=repo,
                    env=env,
                    check=True,
                    capture_output=True,
                ).stdout.decode().strip()
                plain = subprocess.run(
                    ["git", "hash-object", "--no-filters", str(target)],
                    cwd=repo,
                    env=env,
                    check=True,
                    capture_output=True,
                ).stdout.decode().strip()
                self.assertEqual(filtered, plain, rel)
                self.assertEqual(len(raw), (ROOT / rel).stat().st_size)

    def test_openprocess_liveness_does_not_treat_unknown_errors_as_gone(self):
        self.assertFalse(windows_liveness_from_open(True, 0))
        self.assertFalse(windows_liveness_from_open(True, 0, 259))
        self.assertTrue(windows_liveness_from_open(True, 0, 1))
        self.assertTrue(windows_liveness_from_open(False, 87))
        self.assertFalse(windows_liveness_from_open(False, 5))
        with self.assertRaises(OSError):
            windows_liveness_from_open(False, 6)
        windows_source = inspect.getsource(_windows_is_gone)
        self.assertNotIn("os.kill", windows_source)
        self.assertIn("windows_liveness_raw", windows_source)
        raw_source = inspect.getsource(windows_liveness_raw)
        self.assertIn("_exit_code", raw_source)
        self.assertNotIn("WaitForSingleObject", raw_source)
        self.assertIn("GetExitCodeProcess", inspect.getsource(_exit_code))
        self.assertIn("identity_observation", inspect.getsource(identity_liveness))
        self.assertIn("identity_liveness", inspect.getsource(_confirm_identity_gone))
        terminate_source = inspect.getsource(_terminate_matching_identity)
        self.assertLess(terminate_source.index("termination_decision"), terminate_source.index("TerminateProcess"))
        self.assertLess(terminate_source.index("TerminateProcess"), terminate_source.index("_exit_code"))
        decision_source = inspect.getsource(termination_decision)
        self.assertNotIn("STILL_ACTIVE", decision_source)
        self.assertNotIn("exit_code", decision_source)
        gone_source = inspect.getsource(is_gone)
        self.assertLess(gone_source.index('os.name == "nt"'), gone_source.index("os.kill(pid, 0)"))
        production = (ROOT / "autowork" / "process.py").read_text(encoding="utf-8")
        self.assertNotIn("WaitForSingleObject", production)
        argv = windows_kill_argv(4242)
        self.assertIn("/PID", argv)
        self.assertNotIn("/IM", argv)
        cancel_source = inspect.getsource(cancel_recorded_tree) + inspect.getsource(_kill_windows_tree)
        self.assertNotIn("taskkill.exe", cancel_source)
        self.assertNotIn("windows_kill_argv(", cancel_source)
        snapshot_source = inspect.getsource(_windows_process_snapshot)
        self.assertNotIn("entry.szExeFile", snapshot_source)
        self.assertIn("select_descendant_pids", snapshot_source)

    def test_parent_exit_keeps_grandchild_and_does_not_reuse_root_pid(self):
        """Mocked Windows parent map. taskkill is not executed.

        A dead root stays out of the kill list. The grandchild whose parent PID
        still names that root stays in the list, ahead of its parent.
        """
        parent_of = {11: 10, 12: 11}
        targets = windows_cancel_targets(10, parent_of, set(), root_alive=False)
        self.assertEqual(targets, [12, 11])
        self.assertNotIn(10, targets)
        killed = []
        passes = {"n": 0}

        def snapshot():
            passes["n"] += 1
            if passes["n"] == 1:
                return ProcessSnapshot({11: 10, 12: 11}, {11: 110, 12: 120}, set())
            return ProcessSnapshot({}, {}, set())

        def terminate(pid, expected):
            self.assertNotEqual(pid, 10)
            self.assertEqual(expected, {11: 110, 12: 120}[pid])
            killed.append(pid)
            return "killed"

        status = cancel_recorded_tree(10, snapshot, terminate, lambda pid, expected: "gone", threading.Event(), set())
        self.assertEqual(status, "finished")
        self.assertEqual(killed, [12, 11])

    def test_empty_relationship_keeps_live_identity_and_finishes_only_when_gone(self):
        """An empty parent map is not proof. The recorded creation time is."""
        def snapshots():
            passes = {"n": 0}

            def snapshot():
                passes["n"] += 1
                if passes["n"] == 1:
                    return ProcessSnapshot({11: 10}, {10: 1, 11: 2}, set())
                return ProcessSnapshot({}, {}, set())

            return passes, snapshot

        passes, snapshot = snapshots()
        try:
            status = cancel_recorded_tree(
                10,
                snapshot,
                lambda pid, expected: "killed",
                lambda pid, expected: "alive",
                threading.Event(),
                set(),
                identity_fn=lambda pid, creation: "present",
            )
            self.assertEqual(status, "unconfirmed")
            self.assertGreater(passes["n"], 1)
            self.assertIn(11, remembered_identities(10))
        finally:
            clear_recorded_identities(10)

        passes, snapshot = snapshots()
        status = cancel_recorded_tree(
            10,
            snapshot,
            lambda pid, expected: "killed",
            lambda pid, expected: "alive",
            threading.Event(),
            set(),
            identity_fn=lambda pid, creation: "gone",
        )
        self.assertEqual(status, "finished")
        self.assertEqual(passes["n"], 2)
        self.assertEqual(remembered_identities(10), {})

    def test_unreadable_root_without_targets_stays_unconfirmed(self):
        def snapshot():
            return ProcessSnapshot({}, {}, {10})

        status = cancel_recorded_tree(
            10,
            snapshot,
            lambda pid, expected: (_ for _ in ()).throw(AssertionError("unreadable root must not be killed")),
            lambda pid, expected: "gone",
            threading.Event(),
            set(),
        )
        self.assertEqual(status, "unconfirmed")

    def test_live_grandchild_survives_root_exit_and_stays_in_frozen_plan(self):
        """Live Linux processes only to show a child is not reaped with its parent.

        The Windows terminate API is not called. The plan uses the parent map
        frozen before the root exit, which is the Windows creator-PID shape.
        This is not a Windows verification. The mocked parent-map test covers that plan.
        """
        if os.name == "nt" or not Path("/proc/self/stat").is_file():
            self.skipTest("只读取 Linux /proc。这不是 Windows 验证；Windows 计划由模拟父子表测试覆盖，本轮没有在 Windows 上执行。")
        pids: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            ready = Path(tmp) / "ready"
            proc = spawn(
                [sys.executable, str(ROOT / "autowork" / "fixtures" / "fake_cli.py"), "--mode", "grandchild", "--ready", str(ready), "--seconds", "30"],
                env=os.environ.copy(),
                cwd=tmp,
            )
            try:
                self.assertTrue(wait_until(lambda: ready.exists() and len(ready.read_text(encoding="utf-8").split()) >= 3, 6))
                root_pid, child_pid, grand_pid = [int(item) for item in ready.read_text(encoding="utf-8").split()]
                pids.extend((grand_pid, child_pid, root_pid))
                frozen = _linux_parent_map([root_pid, child_pid, grand_pid])
                os.kill(root_pid, signal.SIGKILL)
                proc.wait(timeout=3)
                self.assertTrue(wait_until(lambda: is_gone(root_pid), 3))
                self.assertFalse(is_gone(grand_pid))
                targets = windows_cancel_targets(root_pid, frozen, {os.getpid()}, root_alive=False)
                self.assertIn(grand_pid, targets)
                self.assertNotIn(root_pid, targets)
                self.assertLess(targets.index(grand_pid), targets.index(child_pid))
            finally:
                for item in pids:
                    kill_tree(item)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass

    def test_live_grandchild_identity_survives_root_exit(self):
        """Real processes: root exit must not clear a grandchild we already identified.

        Linux uses /proc starttime. Windows uses the process creation time.
        Neither result is a mock of the other platform.
        """
        pids: list[int] = []
        identities: dict[int, int] = {}
        root_pid = 0
        with tempfile.TemporaryDirectory() as tmp:
            ready = Path(tmp) / "ready"
            proc = spawn(
                [sys.executable, str(ROOT / "autowork" / "fixtures" / "fake_cli.py"), "--mode", "grandchild", "--ready", str(ready), "--seconds", "30"],
                env=os.environ.copy(),
                cwd=tmp,
            )
            try:
                self.assertTrue(wait_until(lambda: ready.exists() and len(ready.read_text(encoding="utf-8").split()) >= 3, 6))
                root_pid, child_pid, grand_pid = [int(item) for item in ready.read_text(encoding="utf-8").split()]
                pids.extend((grand_pid, child_pid, root_pid))
                identities = {}
                for pid in (root_pid, child_pid, grand_pid):
                    state, creation = read_process_creation(pid)
                    self.assertEqual(state, "ok", pid)
                    identities[pid] = creation
                remember_identities(root_pid, identities)
                os.kill(root_pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
                exited = wait_until(lambda: proc.poll() is not None and is_gone(root_pid), 3)
                self.assertTrue(exited, _root_exit_diagnostic(proc, root_pid))
                self.assertIsNotNone(proc.poll())
                self.assertEqual(identity_liveness(root_pid, identities[root_pid]), "gone", _root_exit_diagnostic(proc, root_pid))
                self.assertFalse(is_gone(grand_pid))
                self.assertEqual(identity_liveness(grand_pid, identities[grand_pid]), "present")
                self.assertEqual(observe_recorded_tree(root_pid), "present")
            finally:
                if root_pid:
                    clear_recorded_identities(root_pid)
                _stop_recorded_identities(identities)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass

    def test_held_handle_exit_runs_cancel_and_reconcile(self):
        """结束进程后继续握着 Popen，整次取消和改写必须看到这个身份已经退出。

        活着的另一个进程仍是 present，取消不能因此 finished。
        退出码可以先于 Popen.poll() 出现。分类在 poll() 仍是 None 时完成，
        然后才在 3 秒内等待并回收自己的句柄。这不是只断言 is_gone 的替身。
        """
        from autowork.supervisor import _reconcile_unconfirmed, _unconfirmed_error

        procs = []
        root = 0
        try:
            victim = spawn([sys.executable, "-c", "import time; time.sleep(30)"], env=os.environ.copy(), cwd=None)
            bystander = spawn([sys.executable, "-c", "import time; time.sleep(30)"], env=os.environ.copy(), cwd=None)
            procs.extend((victim, bystander))
            creations = {}
            for proc in procs:
                ready = wait_until(
                    lambda proc=proc: read_process_creation(proc.pid)[0] == "ok",
                    3,
                )
                state, created = read_process_creation(proc.pid)
                self.assertTrue(ready and state == "ok" and created, proc.pid)
                creations[proc.pid] = created
            victim_pid = victim.pid
            bystander_pid = bystander.pid
            root = victim_pid
            if os.name == "nt":
                decision = _terminate_matching_identity(victim_pid, creations[victim_pid])
                self.assertIn(decision, {"killed", "gone"}, decision)
            else:
                os.kill(victim_pid, signal.SIGKILL)
            exited = wait_until(
                lambda: is_gone(victim_pid) and identity_liveness(victim_pid, creations[victim_pid]) == "gone",
                3,
            )
            if not exited:
                self.fail(_root_exit_diagnostic(victim, victim_pid))
            self.assertIsNone(victim.returncode)
            self.assertEqual(identity_liveness(victim_pid, creations[victim_pid]), "gone")
            self.assertTrue(is_gone(victim_pid))
            creation_state, creation_now = read_process_creation(victim_pid)
            self.assertEqual(creation_state, "ok", creation_state)
            self.assertEqual(creation_now, creations[victim_pid])
            self.assertEqual(identity_liveness(bystander_pid, creations[bystander_pid]), "present")
            self.assertFalse(is_gone(bystander_pid))
            remember_identities(victim_pid, {victim_pid: creations[victim_pid], bystander_pid: creations[bystander_pid]})
            self.assertEqual(observe_recorded_tree(victim_pid), "present")

            passes = {"n": 0}

            def both_then_empty():
                passes["n"] += 1
                if passes["n"] == 1:
                    return ProcessSnapshot(
                        {victim_pid: 1, bystander_pid: victim_pid},
                        {victim_pid: creations[victim_pid], bystander_pid: creations[bystander_pid]},
                        set(),
                    )
                return ProcessSnapshot({}, {}, set())

            def report_killed(pid, expected):
                self.assertEqual(expected, creations[pid])
                return "killed"

            held = threading.Event()
            status = cancel_recorded_tree(
                victim_pid,
                both_then_empty,
                report_killed,
                lambda pid, expected: _confirm_identity_gone(pid, expected, held),
                held,
                set(),
            )
            self.assertEqual(status, "unconfirmed")
            self.assertFalse(is_gone(bystander_pid))
            self.assertEqual(identity_liveness(bystander_pid, creations[bystander_pid]), "present")

            alone = {"n": 0}

            def victim_then_empty():
                alone["n"] += 1
                if alone["n"] == 1:
                    return ProcessSnapshot({victim_pid: 1}, {victim_pid: creations[victim_pid]}, set())
                return ProcessSnapshot({}, {}, set())

            finished = cancel_recorded_tree(
                victim_pid,
                victim_then_empty,
                report_killed,
                lambda pid, expected: _confirm_identity_gone(pid, expected, held),
                held,
                set(),
            )
            self.assertEqual(finished, "finished")
            self.assertIsNone(victim.returncode)
            self.assertEqual(identity_liveness(victim_pid, creations[victim_pid]), "gone")

            if os.name == "nt":
                decision = _terminate_matching_identity(bystander_pid, creations[bystander_pid])
                self.assertIn(decision, {"killed", "gone"}, decision)
            else:
                os.kill(bystander_pid, signal.SIGKILL)
            bystander_gone = wait_until(
                lambda: is_gone(bystander_pid) and identity_liveness(bystander_pid, creations[bystander_pid]) == "gone",
                3,
            )
            if not bystander_gone:
                self.fail(_root_exit_diagnostic(bystander, bystander_pid))
            self.assertIsNone(bystander.returncode)
            remember_identities(victim_pid, {victim_pid: creations[victim_pid], bystander_pid: creations[bystander_pid]})
            with tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp))
                spec = clean_task(
                    {
                        "title": "句柄仍在",
                        "prompt": "只是夹具",
                        "kind": "问答",
                        "complexity": "低",
                        "provider": "fixture",
                        "fixture_mode": "success",
                        "timeout_sec": 30,
                    },
                    store.settings(),
                    store.data_dir,
                    allow_internal_modes=True,
                )
                task = store.insert_task(_materialize(spec, _decide(store, spec)))
                running = store.take_next_queued("held-handle")
                self.assertEqual(running["id"], task["id"])
                self.assertTrue(store.finish(running["id"], "unconfirmed", error=_unconfirmed_error("unconfirmed")))
                try:
                    _reconcile_unconfirmed(store, running["id"], victim, True, False)
                    saved = store.get_task(running["id"])
                    self.assertEqual(saved["status"], "cancelled")
                    self.assertNotIn("没有确认", saved["error"] or "")
                finally:
                    clear_recorded_identities(victim_pid)
                    store.close()
            reaped = wait_until(lambda: victim.poll() is not None and bystander.poll() is not None, 3)
            if not reaped:
                self.fail(_root_exit_diagnostic(victim, victim_pid) + " | " + _root_exit_diagnostic(bystander, bystander_pid))
            self.assertIsNotNone(victim.poll())
            self.assertIsNotNone(bystander.poll())
            if os.name == "nt":
                raw = windows_liveness_raw(victim_pid)
                self.assertTrue(raw["opened"])
                self.assertNotEqual(raw["exit_code"], 259)
                self.assertIsNotNone(raw["exit_code"])
            self.assertEqual(identity_liveness(victim_pid, creations[victim_pid]), "gone")
            self.assertTrue(is_gone(victim_pid))
        finally:
            clear_recorded_identities(root)
            for proc in procs:
                if proc.poll() is None:
                    try:
                        if os.name == "nt":
                            os.kill(proc.pid, signal.SIGTERM)
                        else:
                            os.kill(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass

    def test_surviving_grandchild_and_reused_pid_stay_unconfirmed(self):
        """Mocked Windows identities. No TerminateProcess."""
        calls = []

        def snapshot():
            return ProcessSnapshot({11: 10, 12: 11}, {10: 1, 11: 2, 12: 3}, set())

        def terminate(pid, expected):
            calls.append(pid)
            return "killed"

        status = cancel_recorded_tree(
            10, snapshot, terminate, lambda pid, expected: "alive", threading.Event(), set()
        )
        self.assertEqual(status, "unconfirmed")
        self.assertIn(12, calls)
        self.assertLessEqual(calls.count(12), 8)
        self.assertNotIn(os.getpid(), calls)

        reused = []

        def reuse_snapshot():
            return ProcessSnapshot({11: 10}, {11: 50}, set())

        def reuse_terminate(pid, expected):
            decision = termination_decision(expected, True, 0, expected + 9)
            if decision == "kill":
                reused.append(pid)
            return decision

        status = cancel_recorded_tree(
            10, reuse_snapshot, reuse_terminate, lambda pid, expected: "gone", threading.Event(), set()
        )
        self.assertEqual(status, "unconfirmed")
        self.assertEqual(reused, [])

    def test_identity_decision_does_not_treat_unknown_errors_as_kill(self):
        self.assertEqual(termination_decision(5, False, 87, None), "gone")
        self.assertEqual(termination_decision(5, False, 5, None), "unconfirmed")
        with self.assertRaises(OSError):
            termination_decision(5, False, 6, None)
        self.assertEqual(termination_decision(5, True, 0, 5), "kill")
        self.assertEqual(termination_decision(5, True, 0, 9), "skipped_reused")
        self.assertEqual(termination_decision(None, True, 0, 5), "skipped_reused")
        self.assertEqual(identity_observation(5, 5, 259), "present")
        self.assertEqual(identity_observation(5, 5, 1), "gone")
        self.assertEqual(identity_observation(5, 5, None), "unknown")
        self.assertEqual(identity_observation(5, 9, 1), "gone")
        self.assertEqual(identity_observation(5, 9, 259), "gone")
        self.assertEqual(identity_observation(5, None, 1, opened=False, last_error=5), "unknown")
        self.assertEqual(identity_observation(5, None, None, opened=False, last_error=87), "gone")
        self.assertEqual(identity_observation(5, None, None, opened=False, last_error=6), "unknown")

    def test_snapshot_unblocked_after_bound_does_not_terminate(self):
        """Mocked blocking snapshot. Not a Windows runtime pass."""
        release = threading.Event()
        started = threading.Event()
        terminated = []

        def block(root):
            started.set()
            release.wait(5)
            return ProcessSnapshot({11: root}, {root: 1, 11: 2}, set())

        def terminate(pid, expected):
            terminated.append(pid)
            return "killed"

        with patch("autowork.process._windows_process_snapshot", block), patch(
            "autowork.process._terminate_matching_identity", terminate
        ), patch("autowork.process.observe_recorded_tree", return_value="present"):
            started_at = time.monotonic()
            result = _kill_windows_tree(4242, bound=0.3)
            elapsed = time.monotonic() - started_at
            self.assertTrue(started.wait(1))
            release.set()
            time.sleep(0.2)
        self.assertEqual(result, "unconfirmed")
        self.assertLess(elapsed, 1.5)
        self.assertEqual(terminated, [])
        self.assertEqual(_kill_windows_tree(os.getpid(), bound=0.2), "skipped")
        self.assertEqual(_kill_windows_tree(0, bound=0.2), "skipped")

    def test_followup_snapshot_distinguishes_empty_tree_from_live_tree(self):
        self.assertEqual(tree_state_from_snapshot(10, ProcessSnapshot({}, {}, set()), set()), "unknown")
        self.assertEqual(tree_state_from_snapshot(10, ProcessSnapshot({}, {}, {10}), set()), "present")
        self.assertEqual(
            tree_state_from_snapshot(10, ProcessSnapshot({12: 11, 11: 10}, {11: 2, 12: 3}, set()), set()),
            "present",
        )
        with patch("autowork.process.cancel_recorded_tree", return_value="unconfirmed"), patch(
            "autowork.process.observe_recorded_tree", return_value="gone"
        ):
            self.assertEqual(_kill_windows_tree(4242, bound=2), "finished")
        with patch("autowork.process.cancel_recorded_tree", return_value="unconfirmed"), patch(
            "autowork.process.observe_recorded_tree", return_value="present"
        ):
            self.assertEqual(_kill_windows_tree(4242, bound=2), "unconfirmed")
        with patch("autowork.process.cancel_recorded_tree", return_value="finished"), patch(
            "autowork.process.observe_recorded_tree", side_effect=AssertionError("finished 之后不应再读快照")
        ):
            self.assertEqual(_kill_windows_tree(4242, bound=2), "finished")

    def test_cancel_after_root_exit_is_unconfirmed_and_not_copied(self):
        """Root has exited. A descendant absent from the parent map can still be alive.

        The follow-up read must use the recorded creation time, not an empty
        relationship snapshot. This does not call a Windows API.
        """
        from autowork.supervisor import Supervisor

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            supervisor = Supervisor(store)
            spec = clean_task(
                {
                    "title": "根已退出",
                    "prompt": "只是夹具",
                    "kind": "问答",
                    "complexity": "低",
                    "provider": "fixture",
                    "fixture_mode": "success",
                    "timeout_sec": 30,
                },
                store.settings(),
                store.data_dir,
                allow_internal_modes=True,
            )
            task = store.insert_task(_materialize(spec, _decide(store, spec)))
            running = store.take_next_queued(supervisor.boot_id)
            self.assertEqual(running["id"], task["id"])
            supervisor._cancel.add(running["id"])
            calls = []

            class DeadRoot:
                pid = 54321
                returncode = 0
                stdout = io.BytesIO(b"")
                stderr = io.BytesIO(b"")

                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            def fake_kill(pid):
                calls.append(pid)
                remember_identities(pid, {77: 555})
                return "unconfirmed"

            try:
                with patch("autowork.supervisor.kill_tree", fake_kill), patch(
                    "autowork.process.identity_liveness", lambda pid, creation: "present"
                ):
                    supervisor._pump(DeadRoot(), running, store.settings(), "utf-8")
                saved = store.get_task(running["id"])
                self.assertEqual(calls, [54321])
                self.assertEqual(saved["status"], "unconfirmed")
                self.assertIn("没有确认", saved["error"] or "")
                self.assertNotIn("已结束", saved["error"] or "")
                self.assertEqual(store.count_status("running"), 0)
                self.assertEqual(len([item for item in store.list_tasks(20) if item["title"] == "根已退出"]), 1)
                with self.assertRaises(ValueError):
                    _requeue(store, supervisor, running["id"])
            finally:
                clear_recorded_identities(54321)
                store.close()

    def test_proven_gone_identities_can_leave_unconfirmed(self):
        """The same root-exit shape becomes cancelled only after every recorded identity is gone."""
        from autowork.supervisor import Supervisor

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            supervisor = Supervisor(store)
            spec = clean_task(
                {
                    "title": "身份已消失",
                    "prompt": "只是夹具",
                    "kind": "问答",
                    "complexity": "低",
                    "provider": "fixture",
                    "fixture_mode": "success",
                    "timeout_sec": 30,
                },
                store.settings(),
                store.data_dir,
                allow_internal_modes=True,
            )
            task = store.insert_task(_materialize(spec, _decide(store, spec)))
            running = store.take_next_queued(supervisor.boot_id)
            supervisor._cancel.add(running["id"])

            class DeadRoot:
                pid = 54322
                returncode = 0
                stdout = io.BytesIO(b"")
                stderr = io.BytesIO(b"")

                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            def fake_kill(pid):
                remember_identities(pid, {78: 556})
                return "unconfirmed"

            try:
                with patch("autowork.supervisor.kill_tree", fake_kill), patch(
                    "autowork.process.identity_liveness", lambda pid, creation: "gone"
                ):
                    supervisor._pump(DeadRoot(), running, store.settings(), "utf-8")
                saved = store.get_task(running["id"])
                self.assertEqual(saved["status"], "cancelled")
                self.assertNotIn("没有确认", saved["error"] or "")
                self.assertEqual(len([item for item in store.list_tasks(20) if item["title"] == "身份已消失"]), 1)
                self.assertEqual(store.count_status("running"), 0)
            finally:
                clear_recorded_identities(54322)
                store.close()

    def test_gone_tree_is_not_published_as_unconfirmed(self):
        """Kill reports unconfirmed, but every recorded identity is already gone.

        Publishing unconfirmed would be false. Not a Windows API call.
        """
        self._pump_kill_observation(observe=lambda pid, statuses: "gone", expect="timed_out")

    def test_present_unconfirmed_is_reconciled_after_tree_empties(self):
        """Status stays unconfirmed while a recorded identity is still present.

        It is rewritten only after that identity is gone. The rewrite is not a new kill.
        """
        seen: list[str] = []

        def observe(pid, statuses):
            seen.append(statuses())
            return "present" if seen.count("unconfirmed") < 1 else "gone"

        self._pump_kill_observation(observe=observe, expect="timed_out")
        self.assertIn("unconfirmed", seen)

    def _pump_kill_observation(self, observe, expect):
        from autowork.supervisor import Supervisor

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            supervisor = Supervisor(store)
            spec = clean_task(
                {
                    "title": "超时后核对",
                    "prompt": "只是夹具",
                    "kind": "问答",
                    "complexity": "低",
                    "provider": "fixture",
                    "fixture_mode": "success",
                    "timeout_sec": 30,
                },
                store.settings(),
                store.data_dir,
                allow_internal_modes=True,
            )
            task = store.insert_task(_materialize(spec, _decide(store, spec)))
            running = store.take_next_queued(supervisor.boot_id)
            running["timeout_sec"] = 0
            kills = []

            class Holding:
                pid = 38468
                returncode = None
                stdout = io.BytesIO(b"")
                stderr = io.BytesIO(b"")

                def poll(self):
                    return None

                def wait(self, timeout=None):
                    raise subprocess.TimeoutExpired(cmd="fixture", timeout=timeout or 0)

            def fake_kill(pid):
                kills.append(pid)
                return "unconfirmed"

            def fake_observe(pid):
                self.assertEqual(pid, 38468)
                return observe(pid, lambda: store.get_task(running["id"])["status"])

            try:
                with patch("autowork.supervisor.kill_tree", fake_kill), patch(
                    "autowork.supervisor.observe_recorded_tree", fake_observe
                ):
                    supervisor._pump(Holding(), running, store.settings(), "utf-8")
                saved = store.get_task(running["id"])
                self.assertEqual(kills, [38468])
                self.assertEqual(saved["status"], expect)
                self.assertNotIn("没有确认", saved["error"] or "")
                self.assertEqual(store.count_status("running"), 0)
                self.assertEqual(len([item for item in store.list_tasks(20) if item["title"] == "超时后核对"]), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
