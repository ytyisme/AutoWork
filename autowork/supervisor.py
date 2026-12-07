"""有界并发的任务监督。失败后不换供应商，重启后不领养进程。"""

from __future__ import annotations

import re
import threading
import time
import uuid
from pathlib import Path

from autowork.adapters import build_launch, default_work_dir
from autowork.discover import discover
from autowork.events import approval_marker, auth_marker, decode_chunk, parse_line, redact
from autowork.probes import ProbeBusy, run_probe, remaining_percent
from autowork.process import child_env, kill_tree, observe_recorded_tree, spawn
from autowork.store import Store

USAGE_PROBE_SEC = 30 * 60
# grok 的 usage 只能在交互界面里看，非交互命令读不到，所以不定期跑它。
USAGE_PROBE_PROVIDERS = ("agy",)


def log_text(text: str) -> str:
    """图片读取会把整段 base64 打进输出，先丢掉，后面的分析文字才能留下来。"""
    if len(text) < 1500:
        return text
    sample = re.sub(r"\s+", "", text[-600:])
    if len(sample) >= 120 and re.fullmatch(r"[A-Za-z0-9+/=]+", sample):
        return "〔二进制内容已省略〕\n"
    return text


class Supervisor:
    def __init__(self, store: Store):
        self.store = store
        self.boot_id = str(uuid.uuid4())
        self._lock = threading.Lock()
        self._procs: dict[str, object] = {}
        self._workers: list[threading.Thread] = []
        self._cancel: set[str] = set()
        self._stop = False
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._probing: set[str] = set()
        self._usage_due = 0.0
        self.recovered = 0

    def start(self) -> int:
        self.recovered = self.store.recover_running()
        self._thread = threading.Thread(target=self._loop, name="autowork-supervisor", daemon=True)
        self._thread.start()
        return self.recovered

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop = True
        self._wake.set()
        with self._lock:
            items = list(self._procs.items())
            workers = list(self._workers)
        for task_id, proc in items:
            pid = getattr(proc, "pid", 0)
            kill_state = "skipped"
            if pid:
                kill_state = kill_tree(pid)
                if kill_state not in {"finished", "signaled", "skipped"} and observe_recorded_tree(pid) == "gone":
                    kill_state = "finished"
            for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if kill_state in {"finished", "signaled", "skipped"}:
                self.store.finish(
                    task_id,
                    "interrupted",
                    error="监督进程正在退出，已结束自己启动的进程树。没有把任务交给其他会话。",
                )
            else:
                self.store.finish(
                    task_id,
                    "unconfirmed",
                    error=_unconfirmed_error(kill_state),
                )
        if self._thread is not None:
            self._thread.join(timeout=3)
        for worker in workers:
            worker.join(timeout=3)

    def cancel(self, task_id: str) -> bool:
        if self.store.cancel_if_queued(task_id):
            return True
        task = self.store.get_task(task_id)
        if not task or task["status"] != "running":
            return False
        with self._lock:
            self._cancel.add(task_id)
        self._wake.set()
        return True

    def _loop(self) -> None:
        while not self._stop:
            settings = self.store.settings()
            limit = int(settings["concurrency"])
            self._maybe_probe_usage(settings)
            while not self._stop and self.store.count_status("running") < limit:
                with self._lock:
                    blocked = frozenset(self._probing) | {name for name in settings["providers"] if remaining_percent(self.store, name) == 0}
                task = self.store.take_next_queued(self.boot_id, blocked=blocked)
                if task is None:
                    break
                worker = threading.Thread(
                    target=self._execute,
                    args=(task["id"],),
                    name=f"autowork-task-{task['id'][:8]}",
                    daemon=True,
                )
                with self._lock:
                    self._workers.append(worker)
                worker.start()
            self._wake.wait(0.2)
            self._wake.clear()

    def _maybe_probe_usage(self, settings: dict) -> None:
        """每 30 分钟读一次 agy 的 /usage。只在这个 CLI 没有运行中的任务时读，读的时候不派任务给它。"""
        if self._stop or time.monotonic() < self._usage_due:
            return
        self._usage_due = time.monotonic() + USAGE_PROBE_SEC
        busy = self.store.active_providers(("running",))
        for provider in USAGE_PROBE_PROVIDERS:
            with self._lock:
                if provider in self._probing or provider in busy:
                    continue
                self._probing.add(provider)
            threading.Thread(
                target=self._probe_usage,
                args=(provider,),
                name=f"autowork-usage-{provider}",
                daemon=True,
            ).start()

    def _probe_usage(self, provider: str) -> None:
        try:
            run_probe(provider, "usage", self.store.settings(), self.store, confirm_unverified=True)
        except (ProbeBusy, ValueError):
            pass
        finally:
            with self._lock:
                self._probing.discard(provider)
            self.wake()

    def _execute(self, task_id: str) -> None:
        task = self.store.get_task(task_id)
        if task is None:
            return
        settings = self.store.settings()
        try:
            from autowork.sessions import prepare
            task["cwd"] = task["cwd"] or str(default_work_dir(self.store.data_dir))
            task = prepare(self.store, task, settings)
            task["detail"].setdefault("input_chars", len(task["prompt"]))
            task["detail"].setdefault("reused_chars", 0)
            task["detail"].setdefault("usage_measured", None)
            self.store.update_detail(task_id, task["detail"])
            cwd = task["cwd"] or str(default_work_dir(self.store.data_dir))
            task["claude_permission"] = (task.get("detail") or {}).get("claude_permission") or "plan"
            task["grok_verbatim"] = bool((task.get("detail") or {}).get("grok_verbatim"))
            task["grok_video"] = bool((task.get("detail") or {}).get("grok_video"))
            task["grok_images"] = bool((task.get("detail") or {}).get("grok_images"))
            discovery = discover(task["provider"], settings)
            launch = build_launch(task, settings, discovery, cwd)
        except Exception as exc:
            self._failed(task_id, str(exc))
            self._after(settings)
            return
        if task_id in self._cancel or self._stop:
            self.store.finish(task_id, "cancelled", error="在进程启动前取消。")
            self._after(settings)
            return
        try:
            proc = spawn(launch["argv"], env=child_env(launch["env"]), cwd=launch["cwd"])
        except OSError as exc:
            self._failed(task_id, f"无法启动进程：{exc}")
            self._after(settings)
            return
        detail = dict(task["detail"])
        detail["argv"] = launch["argv"]
        detail["cwd"] = launch["cwd"]
        detail["method"] = launch["method"]
        detail["warnings"] = list(detail.get("warnings") or []) + launch["warnings"]
        detail["env"] = _public_env(launch["env"])
        detail["boot_id"] = self.boot_id
        self.store.mark_started_process(task_id, proc.pid, detail)
        with self._lock:
            self._procs[task_id] = proc
        encoding = settings.get("child_encoding") or "utf-8"
        self._pump(proc, task, settings, encoding)
        self._after(settings)

    def _failed(self, task_id: str, error: str) -> None:
        from autowork.sessions import complete
        from autowork.jobs import continue_job
        with self.store.lock:
            if self.store.finish(task_id, "failed", error=error):
                complete(self.store, self.store.get_task(task_id), "")
        continue_job(self.store, task_id)

    def _pump(self, proc, task: dict, settings: dict, encoding: str) -> None:
        task_id = task["id"]
        chunks: list[str] = []
        native = [task.get("resume_id") or ""]
        usage = [None]
        lock = threading.Lock()

        def reader(stream, name: str) -> None:
            while True:
                blob = stream.readline(65536)
                if not blob:
                    break
                text = log_text(decode_chunk(blob, encoding))
                if name == "出":
                    from autowork.sessions import native_id
                    captured = native_id(task["provider"], text)
                    if captured:
                        native[0] = captured
                    from autowork.events import measured_usage
                    observed = measured_usage(task["provider"], text)
                    if observed:
                        usage[0] = observed
                with lock:
                    chunks.append(text)
                    if len(chunks) > 400:
                        del chunks[:-200]
                self.store.append_log(task_id, f"〔{name}〕{text}", int(settings["max_log_bytes"]))
                if approval_marker(text):
                    self.store.set_signal(task_id, approval=True)
                if auth_marker(text):
                    self.store.set_signal(task_id, auth=True)
                parsed = parse_line(task["provider"], text)
                if parsed:
                    self.store.add_event(
                        task_id,
                        name,
                        parsed["kind"],
                        parsed["summary"],
                        parsed["payload"],
                        int(settings["max_events_per_task"]),
                    )

        threads = [
            threading.Thread(target=reader, args=(proc.stdout, "出"), daemon=True),
            threading.Thread(target=reader, args=(proc.stderr, "误"), daemon=True),
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + int(task["timeout_sec"])
        timed_out = False
        cancelled = False
        kill_result = "skipped"

        def end_recorded_process() -> None:
            nonlocal kill_result
            result = kill_tree(proc.pid)
            if result not in {"finished", "signaled", "skipped"}:
                kill_result = result if result else "unconfirmed"
            elif kill_result == "skipped":
                kill_result = result

        while proc.poll() is None:
            if self._stop or task_id in self._cancel:
                cancelled = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.05)
        if self._stop or task_id in self._cancel:
            cancelled = True
        if cancelled or timed_out:
            end_recorded_process()
        try:
            # 只回收本次启动的 Popen，上界 0.5 秒。Windows 上退出码可以先写好，句柄稍后才被通知。
            # 等不到时保留 kill_tree 或身份核对已经给出的 finished，不把这个间隔再加长。
            proc.wait(timeout=0.5)
        except Exception:
            if kill_result in {"finished", "signaled", "skipped"}:
                end_recorded_process()
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        for thread in threads:
            thread.join(timeout=1)
        if (task_id in self._cancel or self._stop) and kill_result == "skipped":
            cancelled = True
            end_recorded_process()
        elif task_id in self._cancel or self._stop:
            cancelled = True
        if kill_result not in {"finished", "signaled", "skipped"} and observe_recorded_tree(proc.pid) == "gone":
            kill_result = "finished"
        with self._lock:
            self._procs.pop(task_id, None)
        fresh = self.store.get_task(task_id)
        status, error = _classify(fresh, proc.returncode, timed_out, cancelled, chunks, kill_result)
        # 完成状态和记忆一起持锁，下一条任务不可在两者之间启动。
        with self.store.lock:
            detail = dict(self.store.get_task(task_id)["detail"])
            detail["usage_measured"] = usage[0]
            self.store.update_detail(task_id, detail)
            finished = self.store.finish(task_id, status, exit_code=proc.returncode, error=error)
            if finished:
                from autowork.sessions import complete
                from autowork.jobs import customer_text
                complete(self.store, self.store.get_task(task_id), customer_text("".join(chunks)), native[0])
                if status != "unconfirmed":
                    from autowork.jobs import continue_job
                    continue_job(self.store, task_id)
        if status == "unconfirmed":
            _reconcile_unconfirmed(self.store, task_id, proc, cancelled, timed_out)

    def _after(self, settings: dict) -> None:
        self.store.prune(int(settings["max_tasks"]))
        self.wake()


def _unconfirmed_error(result: str) -> str:
    return (
        "没有确认 AutoWork 记下的进程以及取消前已经存在的子孙已经退出"
        f"（{result}）。并发名额会释放，但这条任务不会自动重跑，也不能按原内容新建副本。"
        "没有按命令行或映像名寻找其他进程。"
    )


def _confirmed_after_kill(cancelled: bool, timed_out: bool) -> tuple[str, str]:
    if cancelled:
        return "cancelled", "已取消，并结束了 AutoWork 启动的进程树。没有自动重跑。"
    if timed_out:
        return "timed_out", "到达超时时间，已结束进程树。没有自动重跑。"
    return "cancelled", "已取消，并结束了 AutoWork 启动的进程树。没有自动重跑。"


def _reconcile_unconfirmed(store: Store, task_id: str, proc, cancelled: bool, timed_out: bool) -> None:
    """未确认写下时，记下的创建时间还在。之后只有这些身份都被证明不在，才改成结束。

    当前父子表变空不算证明。不重新结束进程，也不重新排队。
    """
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        state = observe_recorded_tree(getattr(proc, "pid", 0))
        if state == "gone":
            status, error = _confirmed_after_kill(cancelled, timed_out)
            store.reconcile_unconfirmed(task_id, status, error=error, exit_code=getattr(proc, "returncode", None))
            return
        if state != "present":
            return
        time.sleep(0.05)


def _classify(
    task: dict | None,
    exit_code: int | None,
    timed_out: bool,
    cancelled: bool,
    chunks: list[str],
    kill_result: str,
) -> tuple[str, str | None]:
    tail = redact("".join(chunks)[-800:], 800)
    if kill_result not in {"finished", "signaled", "skipped"}:
        return "unconfirmed", _unconfirmed_error(kill_result)
    if cancelled or timed_out:
        return _confirmed_after_kill(cancelled, timed_out)
    auth = bool(task and task["auth_signal"])
    approval = bool(task and task["approval_signal"])
    if exit_code == 0:
        if approval:
            return "succeeded", "进程退出码为 0，但输出里出现批准或拒绝提示。AutoWork 没有代为同意。"
        return "succeeded", None
    if auth:
        return "failed", "需要先在该 CLI 自己的登录流程里认证。AutoWork 不读取、不导出凭据。\n" + tail
    if approval:
        return "approval_required", "非交互运行需要批准。AutoWork 没有自动同意，也没有添加强制开关。\n" + tail
    return "failed", (tail or f"进程退出码 {exit_code}。没有自动更换供应商。")


def _public_env(env: dict) -> dict:
    import re

    shown = {}
    for key, value in env.items():
        if re.search(r"(?i)key|token|secret|password", key):
            shown[key] = "[已隐藏]"
        else:
            shown[key] = value
    return shown


def data_dir_from(path: Path) -> Path:
    return Path(path)
