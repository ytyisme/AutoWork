"""使用本地 CLI 子进程验证真实调度、续接与隔离；不调用真实 AI。"""
from __future__ import annotations
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from autowork import memory, sessions
from autowork.config import clone_profiles
from autowork.jobs import assignment_view, create_job, list_jobs, handoff_job
from autowork.server import _materialize, _decide
from autowork.intake import clean_task
from autowork.store import Store, now
from autowork.supervisor import Supervisor

ROOT = Path(__file__).resolve().parents[1]


def wait(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.03)
    return False


class SessionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.store = Store(self.path / "data")
        settings = self.store.settings()
        settings["concurrency"] = 4
        settings["windows_hints_enabled"] = False
        for provider, cfg in settings["providers"].items():
            if provider != "fixture":
                cfg["executable"] = sys.executable
                cfg["executable_args"] = [str(ROOT / "autowork" / "fixtures" / "session_cli.py"), "--provider", provider]
        self.store.save_settings(settings)
        self.probe_patch = patch.object(Supervisor, "_maybe_probe_usage", return_value=None)
        self.probe_patch.start()
        self.supervisor = Supervisor(self.store)

    def tearDown(self):
        self.supervisor.stop()
        self.probe_patch.stop()
        self.store.close()
        self.temp.cleanup()

    def job(self, prompt="本轮目标", provider="codex", identity="", owner="甲"):
        return create_job(self.store, {"mode": "code", "source": str(self.path), "prompt": prompt, "provider": provider, "session_id": identity}, owner)

    def task(self, job):
        return self.store.get_task(job["stages"][0]["task_id"])

    def done(self, job, status="succeeded"):
        self.assertTrue(wait(lambda: self.task(job)["status"] == status), self.task(job))

    def calls(self):
        path = self.path / "session-calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_policy_preview_submission_and_manual_provider(self):
        settings = self.store.settings()
        self.assertEqual(settings["strategy"], "economy")
        for strategy, complexity, roles in (("economy", "高", ["code"]), ("balanced", "中", ["code"]), ("balanced", "高", ["code", "review"]), ("collaborate", "中", ["plan", "code", "review"])):
            body = {"mode": "code", "source": str(self.path), "prompt": strategy, "strategy": strategy, "complexity": complexity, "provider": "claude"}
            preview = assignment_view(self.store, "code", body)
            job = create_job(self.store, body)
            self.assertEqual([s["role"] for s in job["stages"]], roles)
            self.assertEqual([s["provider"] for s in preview["stages"]], [s["provider"] for s in job["stages"]])
            self.assertEqual(next(s for s in job["stages"] if s["role"] == "code")["provider"], "claude")

    def test_cross_provider_serialization_uses_latest_completion(self):
        first = self.job("第一轮[hold]")
        second = self.job("第二轮", "claude", first["session_id"])
        self.supervisor.start()
        self.assertTrue(wait(lambda: len(self.calls()) == 1))
        self.assertEqual(self.task(second)["status"], "queued")
        (self.path / "session-release").touch()
        self.done(first)
        self.done(second)
        self.assertIn("夹具确认完成", self.calls()[1]["prompt"])
        self.assertIn("摘要交接", self.task(second)["detail"]["continuity"])

    def test_restart_reuses_native_binding_and_switch_back_sends_gap(self):
        first = self.job("第一轮")
        self.supervisor.start()
        self.done(first)
        self.supervisor.stop()
        self.store.close()
        self.store = Store(self.path / "data")
        self.supervisor = Supervisor(self.store)
        second = self.job("第二轮", "codex", first["session_id"])
        self.supervisor.start()
        self.done(second)
        self.assertTrue(self.calls()[1]["resume"])
        third = self.job("中间改动", "claude", first["session_id"])
        self.done(third)
        fourth = self.job("切回原 AI", "codex", first["session_id"])
        self.done(fourth)
        self.assertTrue(self.calls()[3]["resume"])
        self.assertIn("中间改动", self.calls()[3]["prompt"])
        self.assertEqual(self.task(fourth)["detail"]["continuity"], "原生续接并补充中间摘要")
        self.assertEqual(self.task(fourth)["detail"]["usage_measured"]["cached_input_tokens"], 4)

    def test_failure_stops_and_next_explicit_send_uses_summary(self):
        first = self.job("正常")
        self.supervisor.start()
        self.done(first)
        failed = self.job("本轮[fail]", "codex", first["session_id"])
        self.done(failed, "failed")
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(list_jobs(self.store, "甲")[0]["status"], "failed")
        following = self.job("明确继续", "codex", first["session_id"])
        self.done(following)
        self.assertFalse(self.calls()[2]["resume"])
        self.assertIn("上次错误", self.calls()[2]["prompt"])
        self.assertEqual(len(self.calls()), 3)

    def test_clear_while_running_rejects_late_memory_and_queued_snapshot(self):
        first = self.job("旧目标[hold]")
        self.supervisor.start()
        self.assertTrue(wait(lambda: len(self.calls()) == 1))
        second = self.job("排队目标", "claude", first["session_id"])
        sessions.clear(self.store, first["session_id"], "甲")
        (self.path / "session-release").touch()
        self.done(first)
        self.done(second)
        self.assertEqual(memory.read(self.store, "甲", "session", first["session_id"]), "")
        self.assertFalse(sessions.get(self.store, first["session_id"], "甲")["bindings"])
        self.assertNotIn("旧目标", self.calls()[1]["prompt"])

    def test_cancel_invalidates_context_without_duplicate_execution(self):
        first = self.job("运行[hold]")
        self.supervisor.start()
        self.assertTrue(wait(lambda: len(self.calls()) == 1))
        self.assertTrue(self.supervisor.cancel(self.task(first)["id"]))
        self.done(first, "cancelled")
        self.assertFalse(sessions.get(self.store, first["session_id"], "甲")["bindings"])
        self.assertEqual(memory.read(self.store, "甲", "session", first["session_id"]), "")
        self.assertEqual(len(self.calls()), 1)

    def test_zero_quota_waits_without_auto_handoff(self):
        self.store.set_kv("probe:codex:usage", json.dumps({"sampled_at": now(), "remaining_percent": 0}))
        job = self.job("等额度")
        self.supervisor.start()
        time.sleep(.3)
        self.assertEqual(self.task(job)["status"], "queued")
        self.assertEqual(self.calls(), [])
        self.store.set_kv("probe:codex:usage", json.dumps({"sampled_at": now(), "remaining_percent": 10}))
        self.supervisor.wake()
        self.done(job)

    def test_unconfirmed_holds_session_across_providers(self):
        first = self.job("原任务")
        self.store.take_next_queued("fixture")
        self.store.finish(self.task(first)["id"], "unconfirmed")
        second = self.job("后续", "claude", first["session_id"])
        self.assertIsNone(self.store.take_next_queued("fixture"))
        with self.assertRaises(ValueError):
            self.job("原任务")
        self.assertEqual(self.task(second)["status"], "queued")

    def test_owner_project_account_and_permission_isolation(self):
        first = self.job()
        with self.assertRaises(ValueError):
            self.job("越权", identity=first["session_id"], owner="乙")
        other = self.path / "other"
        other.mkdir()
        with self.assertRaises(ValueError):
            create_job(self.store, {"mode": "code", "source": str(other), "prompt": "换项目", "session_id": first["session_id"]}, "甲")
        task = self.task(first)
        settings = self.store.settings()
        original = sessions.binding_key(task, settings)
        changed = dict(task, codex_sandbox="read-only")
        self.assertNotEqual(original, sessions.binding_key(changed, settings))
        changed = dict(task, cwd=str(other))
        self.assertNotEqual(original, sessions.binding_key(changed, settings))
        settings["providers"]["codex"]["extra_env"] = {"ACCOUNT": "other"}
        self.assertNotEqual(original, sessions.binding_key(task, settings))

    def test_budget_redaction_memory_edit_and_long_conversation(self):
        job = self.job("本轮完整目标")
        identity = job["session_id"]
        for scope, key in (("user", ""), ("project", str(self.path)), ("session", identity)):
            memory.write(self.store, "甲", scope, key, "api_key=secret-value " + "记" * 4000)
        item = sessions.get(self.store, identity, "甲")
        self.assertLessEqual(len(memory.context(self.store, item)), 3000)
        self.assertNotIn("secret-value", memory.context(self.store, item))
        task = self.task(job)
        task["detail"]["handoff_chars"] = 1000
        prepared = sessions.prepare(self.store, task, self.store.settings())
        self.assertLessEqual(len(prepared["prompt"]) - len(task["prompt"]), 2050)
        self.assertIn("本轮完整目标", prepared["prompt"])
        item = sessions.get(self.store, identity, "甲")
        key = prepared["detail"]["binding_key"]
        item["bindings"][key] = {"valid": True, "native_id": "old-id", "turns": 20, "revision": 0, "provider": "codex"}
        sessions.save(self.store, item)
        prepared = sessions.prepare(self.store, task, self.store.settings())
        self.assertFalse(prepared["resume_id"])
        prepared["status"] = "succeeded"
        sessions.complete(self.store, prepared, "完成", "new-id")
        self.assertEqual(sessions.get(self.store, identity, "甲")["bindings"][key]["turns"], 1)
        memory.edit(self.store, "甲", "session", identity, "新记忆")
        self.assertFalse(sessions.get(self.store, identity, "甲")["bindings"])
        sessions.complete(self.store, prepared, "迟到旧内容", "new-id")
        self.assertEqual(memory.read(self.store, "甲", "session", identity), "新记忆")

    def test_trusted_native_events_only(self):
        self.assertEqual(sessions.native_id("codex", '{"type":"thread.started","thread_id":"valid-id"}'), "valid-id")
        for line in ('{"type":"result","thread_id":"bad"}', '{"type":"thread.started","thread_id":"--latest"}', '最近会话 ID: guessed', '{"type":"assistant","session_id":"bad"}'):
            self.assertEqual(sessions.native_id("codex", line), "")

    def test_busy_first_message_cannot_be_overtaken_by_other_provider(self):
        first = self.job("先发")
        second = self.job("后发", "claude", first["session_id"])
        self.assertIsNone(self.store.take_next_queued("test", {"codex"}))
        self.assertEqual(self.store.take_next_queued("test")["id"], self.task(first)["id"])
        self.assertEqual(self.task(second)["status"], "queued")

    def test_collaboration_keeps_position_before_followup(self):
        first = create_job(self.store, {"mode": "code", "source": str(self.path), "prompt": "原三阶段", "strategy": "collaborate"}, "甲")
        second = self.job("稍后追问", "agy", first["session_id"])
        self.supervisor.start()
        self.done(second)
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        self.assertIn("稍后追问", calls[3]["prompt"])
        self.assertIn("原三阶段", calls[2]["prompt"])

    def test_explicit_handoff_cancels_original_queue_without_replay(self):
        first = self.job("明确交接")
        old_id = self.task(first)["id"]
        with self.assertRaises(ValueError):
            handoff_job(self.store, first["id"], "乙", "claude")
        changed = handoff_job(self.store, first["id"], "甲", "claude")
        self.assertEqual(self.store.get_task(old_id)["status"], "cancelled")
        self.supervisor.start()
        self.done(changed)
        self.assertEqual([call["provider"] for call in self.calls()], ["claude"])
        self.assertEqual(changed["stages"][0]["previous_task_ids"], [old_id])

    def test_task_memory_delete_rebuilds_session_and_invalidates_resume(self):
        first = self.job("删除标记 OLD_MARKER")
        self.supervisor.start()
        self.done(first)
        task_id = self.task(first)["id"]
        self.assertIn("OLD_MARKER", memory.read(self.store, "甲", "session", first["session_id"]))
        memory.edit(self.store, "甲", "task", task_id, "")
        self.assertNotIn("OLD_MARKER", memory.read(self.store, "甲", "session", first["session_id"]))
        second = self.job("新要求", identity=first["session_id"])
        self.done(second)
        self.assertFalse(self.calls()[1]["resume"])
        self.assertNotIn("OLD_MARKER", self.calls()[1]["prompt"])

    def test_url_resources_and_secret_redaction(self):
        from autowork.events import redact
        first = create_job(self.store, {"mode": "code", "source": "https://example.test/a", "prompt": "A"}, "甲")
        with self.assertRaises(ValueError):
            create_job(self.store, {"mode": "code", "source": "https://example.test/b", "prompt": "B", "session_id": first["session_id"]}, "甲")
        cleaned = redact('Authorization: Bearer secret-token-123 github_pat_abcdefgh123456 ghp_abcdefgh123456')
        for value in ("secret-token-123", "github_pat_abcdefgh123456", "ghp_abcdefgh123456"):
            self.assertNotIn(value, cleaned)

    def test_resume_preserves_sandbox_model_and_claude_print_parameters(self):
        from autowork.adapters import build_launch
        from autowork.discover import discover
        task = self.task(self.job())
        task.update(model="test-model", resume_id="explicit-id")
        settings = self.store.settings()
        launch = build_launch(task, settings, discover("codex", settings), str(self.path))
        argv = launch["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(argv[argv.index("--model") + 1], "test-model")
        self.assertLess(argv.index("--sandbox"), argv.index("resume"))
        task.update(provider="claude", claude_permission="plan")
        argv = build_launch(task, settings, discover("claude", settings), str(self.path))["argv"]
        self.assertIn("--verbose", argv)
        self.assertNotIn("--permission-prompts", argv)

    def test_only_installed_provider_wins_over_missing_capability_tags(self):
        from autowork.jobs import assign
        ready = {name: {"state": "ready" if name == "codex" else "missing"} for name in ("agy", "grok", "cursor", "codex", "claude")}
        for mode, strategy in (("qa", "economy"), ("code", "economy")):
            stages, _ = assign(mode, clone_profiles(), ready, strategy=strategy)
            self.assertEqual({stage["provider"] for stage in stages}, {"codex"})
        with self.assertRaisesRegex(ValueError, "省额度"):
            assign("code", clone_profiles(), ready, strategy="collaborate")
        with self.assertRaisesRegex(ValueError, "独立分工"):
            assign("code", clone_profiles(), ready, strategy="balanced", complexity="高")
        ready["agy"]["state"] = "ready"
        stages, _ = assign("qa", clone_profiles(), ready, quota={"agy": 0}, strategy="economy")
        self.assertEqual(stages[0]["provider"], "codex")


if __name__ == "__main__":
    unittest.main()
