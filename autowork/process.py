"""子进程启动与进程树结束。shell 始终为 False。"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path


# 整次取消的上界。到时后不再批准新的 PID，也不能把结果写成已经结束。
KILL_TIMEOUT_SEC = 5
# 一次父 PID 快照的条目上限。超过就放弃，不根据半截快照结束进程。
MAX_SNAPSHOT_PIDS = 100000


def windows_kill_argv(pid: int) -> list[str]:
    """保留给参数形状测试。取消路径不调用它。

    taskkill /T 要先找到仍然存在的根 PID。根已经退出时它报找不到进程，
    不会沿子进程里留下的父 PID 继续结束子孙。
    """
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    taskkill = str(Path(system_root) / "System32" / "taskkill.exe")
    return [taskkill, "/PID", str(int(pid)), "/T", "/F"]


def select_descendant_pids(root: int, parent_of: dict[int, int], protected: set[int]) -> list[int]:
    """纯函数：给定一张父子表，只保留 root 的子孙，子孙在前，root 在最后。

    父进程已经不在表里时，子进程仍可按留下的父 PID 被选中。protected 里的进程即使被标成子进程也不纳入。
    """
    if root <= 0 or root in protected:
        return []
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        if pid <= 0 or pid in protected:
            continue
        children.setdefault(int(ppid), []).append(int(pid))
    ordered: list[int] = []
    seen = set(protected)
    seen.add(root)

    def walk(pid: int) -> None:
        for child in children.get(pid, []):
            if child in seen or child in protected or child <= 0:
                continue
            seen.add(child)
            walk(child)
            ordered.append(child)

    walk(root)
    ordered.append(root)
    return ordered


class ProcessSnapshot:
    """一次只读的 PID 关系。没有命令行，也没有映像名。"""

    def __init__(self, parent_of: dict[int, int], creation_of: dict[int, int], unreadable: set[int]):
        self.parent_of = parent_of
        self.creation_of = creation_of
        self.unreadable = unreadable


def windows_cancel_targets(
    root: int,
    parent_of: dict[int, int],
    protected: set[int],
    *,
    root_alive: bool,
) -> list[int]:
    """要结束的 PID，叶子在前。

    根已经不在时不再把这个 PID 放进名单，避免 PID 被系统重新使用后打到无关进程。
    子孙仍按快照里的父 PID 保留。
    """
    selected = select_descendant_pids(root, parent_of, protected)
    if root_alive:
        return selected
    return [pid for pid in selected if pid != root]


def tree_state_from_snapshot(root: int, snap: ProcessSnapshot, protected: set[int] | None = None) -> str:
    """父子关系快照。能看到目标就是 present。表是空的只是 unknown，不是已经退出。"""
    if root in snap.unreadable:
        return "present"
    root_alive = root in snap.creation_of
    targets = windows_cancel_targets(root, snap.parent_of, protected or set(), root_alive=root_alive)
    if targets:
        return "present"
    return "unknown"


_RECORDED_IDENTITIES: dict[int, dict[int, int]] = {}
_RECORDED_LOCK = threading.Lock()


def remember_identities(root: int, identities: dict[int, int]) -> None:
    """记住取消前看到的 PID 和创建时间。根退出后父子关系会断，不能只靠新的父 PID 表。"""
    if root <= 0:
        return
    with _RECORDED_LOCK:
        bucket = _RECORDED_IDENTITIES.setdefault(root, {})
        for pid, creation in identities.items():
            if pid > 0 and isinstance(creation, int) and creation > 0:
                bucket[int(pid)] = int(creation)


def forget_identity(root: int, pid: int) -> None:
    with _RECORDED_LOCK:
        bucket = _RECORDED_IDENTITIES.get(root)
        if not bucket:
            return
        bucket.pop(int(pid), None)
        if not bucket:
            _RECORDED_IDENTITIES.pop(root, None)


def clear_recorded_identities(root: int | None = None) -> None:
    with _RECORDED_LOCK:
        if root is None:
            _RECORDED_IDENTITIES.clear()
        else:
            _RECORDED_IDENTITIES.pop(root, None)


def remembered_identities(root: int) -> dict[int, int]:
    with _RECORDED_LOCK:
        return dict(_RECORDED_IDENTITIES.get(root, {}))


def _linux_stat(pid: int) -> tuple[str, str | None, int | None]:
    """missing、unreadable 或 ok，加上状态字符和 starttime。"""
    stat = Path(f"/proc/{pid}/stat")
    if not stat.exists():
        return "missing", None, None
    try:
        text = stat.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "unreadable", None, None
    marker = text.rfind(")")
    parts = text[marker + 2 :].split()
    if not parts:
        return "unreadable", None, None
    state = parts[0]
    if len(parts) < 20:
        return "unreadable", state, None
    try:
        return "ok", state, int(parts[19])
    except ValueError:
        return "unreadable", state, None


def read_process_creation(pid: int) -> tuple[str, int | None]:
    """返回 ok/gone/unknown 和创建时间。Linux 用 /proc 的 starttime，Windows 用进程创建时间。

    ok 只表示读到了创建时间。进程已经结束但句柄还在时，创建时间仍然读得到。
    """
    if pid <= 0:
        return "unknown", None
    if os.name == "nt":
        state, created = _read_creation_ticks(pid)
        if state == "ok" and created:
            return "ok", int(created)
        if state == "gone":
            return "gone", None
        return "unknown", None
    kind, _state, created = _linux_stat(pid)
    if kind == "missing":
        return "gone", None
    if kind != "ok" or not created:
        return "unknown", None
    return "ok", int(created)


def identity_observation(
    expected_creation: int | None,
    observed_creation: int | None,
    exit_code: int | None,
    *,
    opened: bool = True,
    last_error: int = 0,
) -> str:
    """判断记下的那个身份，而不是现在碰巧占用这个 PID 的进程。

    present：创建时间相同，而且退出码仍是 259。
    gone：PID 无效，创建时间已经换成另一个进程，或创建时间相同但退出码不是 259。
    unknown：无权打开、创建时间没读到，或创建时间相同但没有退出码。不能把这些说成已经退出。
    退出码只在创建时间对上之后才使用。对不上时，结束决定仍由 termination_decision 给出 skipped_reused。
    Windows 上退出码可以先写好，进程句柄过一会儿才被通知。这里把非 259 的退出码当成已经退出，不等待那个句柄。
    """
    if not opened:
        if last_error == ERROR_INVALID_PARAMETER:
            return "gone"
        return "unknown"
    if expected_creation is None or observed_creation is None:
        return "unknown"
    if int(observed_creation) != int(expected_creation):
        return "gone"
    if exit_code is None:
        return "unknown"
    if exit_code == STILL_ACTIVE:
        return "present"
    return "gone"


def identity_liveness(pid: int, creation: int) -> str:
    """present：同一个身份还在运行。gone：这个身份已经退出或 PID 已换人。unknown：不能证明。"""
    if pid <= 0 or not creation:
        return "unknown"
    if os.name == "nt":
        opened, last_error, observed, exit_code = _probe_windows_identity(pid)
        return identity_observation(
            creation,
            observed,
            exit_code,
            opened=opened,
            last_error=last_error,
        )
    kind, state, observed = _linux_stat(pid)
    if kind == "missing":
        return identity_observation(creation, None, None, opened=False, last_error=ERROR_INVALID_PARAMETER)
    if kind != "ok":
        return "unknown"
    # Z/X 是已经退出、尚未被回收的同一个身份。这和 Windows 上句柄还握着但退出码已写出是同一件事。
    exit_code = 0 if state in {"Z", "X"} else STILL_ACTIVE
    return identity_observation(creation, observed, exit_code)


def observe_recorded_tree(root: int) -> str:
    """只根据记下的 PID 和创建时间判断。当前父子表是空的，不能当成子孙已经退出。"""
    recorded = remembered_identities(root)
    if not recorded:
        return "unknown"
    for pid, creation in recorded.items():
        state = identity_liveness(pid, creation)
        if state == "present":
            return "present"
        if state != "gone":
            return "unknown"
    clear_recorded_identities(root)
    return "gone"


def termination_decision(
    expected_creation: int | None,
    opened: bool,
    last_error: int,
    observed_creation: int | None,
) -> str:
    """决定能不能对这一次 OpenProcess 调用 TerminateProcess。

    gone：PID 已无效，原来的进程不在了。
    skipped_reused：PID 还在，但创建时间和快照不一致，这是另一个进程。
    unconfirmed：进程可能还在，但不能安全地结束或确认。
    kill：创建时间一致，可以结束这次打开的句柄。
    其他错误向上抛，不能当成已经退出。
    """
    if not opened:
        if last_error == ERROR_INVALID_PARAMETER:
            return "gone"
        if last_error == ERROR_ACCESS_DENIED:
            return "unconfirmed"
        raise OSError(last_error, "OpenProcess 结束前核对失败")
    if expected_creation is None or observed_creation != expected_creation:
        return "skipped_reused"
    return "kill"


def cancel_recorded_tree(
    root: int,
    snapshot_fn,
    terminate_fn,
    confirm_fn,
    stop: threading.Event,
    protected: set[int],
    identity_fn=None,
) -> str:
    """按快照结束 root 的子孙，再结束仍然是同一个进程的 root。

    返回 finished 或 unconfirmed。finished 只表示每一个记下的创建时间都已经证明不在。
    父子表变空不够，根退出后子孙可能改挂到别的父进程。stop 置位后不再打开新的 PID。
    """
    if root <= 0 or root in protected:
        return "skipped"
    recorded: dict[int, int] = {}
    proven_gone: set[int] = set()
    saw_linked_tree = False
    unconfirmed = False
    probe = identity_fn or identity_liveness
    for _ in range(8):
        if stop.is_set():
            return "unconfirmed"
        snap = snapshot_fn()
        if stop.is_set():
            return "unconfirmed"
        if not isinstance(snap, ProcessSnapshot):
            raise TypeError("快照必须是 ProcessSnapshot")
        root_alive = root in snap.creation_of
        targets = windows_cancel_targets(root, snap.parent_of, protected, root_alive=root_alive)
        visible = {}
        for pid in targets:
            if pid in snap.creation_of:
                visible[pid] = snap.creation_of[pid]
        if visible:
            saw_linked_tree = True
            recorded.update(visible)
            remember_identities(root, visible)
        if not targets:
            # 上一轮如果看见进程还在退出，不能把这个暂时状态保留到快照已经空了以后。
            # 记下的 PID 仍然无法查询，或者改挂后不在这张父子表里时，不能把它说成已经结束。
            if root in snap.unreadable and root not in recorded:
                continue
            outstanding = [pid for pid in recorded if pid not in proven_gone]
            if not outstanding:
                if saw_linked_tree:
                    clear_recorded_identities(root)
                    return "finished"
                return "unconfirmed"
            still = False
            for pid in outstanding:
                state = probe(pid, recorded[pid])
                if state == "gone":
                    proven_gone.add(pid)
                    forget_identity(root, pid)
                else:
                    still = True
            if not still:
                clear_recorded_identities(root)
                return "finished"
            unconfirmed = True
            continue
        blocked = False
        saw_target = False
        for pid in targets:
            if stop.is_set():
                return "unconfirmed"
            if pid in protected or pid <= 0:
                blocked = True
                continue
            saw_target = True
            if pid in snap.unreadable or pid not in snap.creation_of:
                unconfirmed = True
                blocked = True
                continue
            expected = snap.creation_of[pid]
            decision = terminate_fn(pid, expected)
            if decision == "kill":
                raise RuntimeError("terminate_fn 必须自己完成结束并返回 killed，不能把 kill 交回调用方")
            if decision == "killed":
                if stop.is_set():
                    return "unconfirmed"
                state = confirm_fn(pid, expected)
                if state == "gone":
                    proven_gone.add(pid)
                    forget_identity(root, pid)
                else:
                    unconfirmed = True
                    blocked = True
            elif decision == "gone":
                proven_gone.add(pid)
                forget_identity(root, pid)
            elif decision == "skipped_reused":
                # PID 上现在是另一个进程。旧身份不能再结束，但这个 PID 还在表里，不能把整棵树说成已经退出。
                proven_gone.add(pid)
                forget_identity(root, pid)
                blocked = True
            else:
                unconfirmed = True
                blocked = True
        if saw_target and not blocked and saw_linked_tree:
            outstanding = [pid for pid in recorded if pid not in proven_gone]
            if not outstanding:
                clear_recorded_identities(root)
                return "finished"
    return "unconfirmed"


def _run_bounded(argv: list[str], timeout: float) -> int | None:
    """运行结束进程用的外部程序。超时后只结束这次拉起的那个程序，然后返回。"""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
    )
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return None


def spawn(argv: list[str], *, env: dict[str, str], cwd: str | None) -> subprocess.Popen:
    if not argv or not isinstance(argv, list):
        raise ValueError("argv 必须是非空列表")
    # 新会话让取消时能对进程组发信号。Windows 上这是 CREATE_NEW_PROCESS_GROUP。
    # .cmd 不会靠这个开关变成可执行文件；调用方必须先解析成 exe 或显式 cmd.exe。
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
        shell=False,
    )


def descendant_pids(pid: int) -> list[int]:
    """从 /proc 找子孙。没有 /proc 时返回空列表，调用方仍会结束进程组。"""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    children: dict[int, list[int]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        marker = stat.rfind(")")
        if marker < 0:
            continue
        parts = stat[marker + 2 :].split()
        if len(parts) < 2:
            continue
        try:
            ppid = int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    found: list[int] = []
    stack = [pid]
    seen = {pid}
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            if child in seen:
                continue
            seen.add(child)
            found.append(child)
            stack.append(child)
    return found


def kill_tree(pid: int) -> str:
    """结束 AutoWork 自己记下的一个 PID 及其取消时已经存在的子孙。

    返回 skipped、signaled、finished 或 unconfirmed。
    finished 表示这次调用确认名单已经空了。unconfirmed 不是成功。
    """
    if pid <= 0 or pid == os.getpid():
        return "skipped"
    if os.name == "nt":
        return _kill_windows_tree(pid, bound=float(KILL_TIMEOUT_SEC) + 2)
    targets = descendant_pids(pid)
    _signal_many(pid, targets, signal.SIGTERM)
    time.sleep(0.15)
    _signal_many(pid, targets, signal.SIGKILL)
    return "signaled"


def _kill_windows_tree(pid: int, bound: float) -> str:
    """在上界内结束已辨认的进程。不调用 taskkill，也不在句柄上等待。

    上界到达后会置位 stop。已经进入的那一次系统调用仍可能返回，
    但 stop 置位后不会再批准下一个 PID。调用方把这时的结果当作 unconfirmed。
    """
    if pid <= 0 or pid == os.getpid():
        return "skipped"
    stop = threading.Event()
    outcome = {"status": "unconfirmed"}

    def work() -> None:
        try:
            outcome["status"] = cancel_recorded_tree(
                pid,
                lambda: _windows_process_snapshot(pid),
                _terminate_matching_identity,
                lambda target, expected: _confirm_identity_gone(target, expected, stop),
                stop,
                {0, os.getpid()},
            )
        except Exception:
            outcome["status"] = "unconfirmed"

    thread = threading.Thread(target=work, name=f"autowork-kill-{pid}", daemon=True)
    thread.start()
    thread.join(bound)
    stop.set()
    if thread.is_alive():
        thread.join(0.3)
    if not thread.is_alive() and outcome["status"] == "finished":
        return "finished"
    # 工作线程返回未确认时，只相信记下的创建时间。父子表变空不能把结果改成 finished。
    if observe_recorded_tree(pid) == "gone":
        return "finished"
    return "unconfirmed"


def _windows_process_snapshot(root: int) -> ProcessSnapshot:
    """读取全部 PID 的父 PID，但只对 root 及其子孙打开进程查询创建时间。

    不读取命令行，也不使用映像名。父进程已经退出时，子进程条目里的父 PID 仍可指向它。
    """
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snapshot or snapshot == invalid:
        raise OSError(ctypes.get_last_error() or 1, "无法读取进程父子关系")
    parent_of: dict[int, int] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        seen = 0
        while ok:
            seen += 1
            if seen > MAX_SNAPSHOT_PIDS:
                raise OSError("进程快照没有在上限内结束")
            parent_of[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    creation_of: dict[int, int] = {}
    unreadable: set[int] = set()
    interesting = set(select_descendant_pids(root, parent_of, set()))
    for pid in interesting:
        state, created = _read_creation_ticks(pid)
        if state == "ok" and created is not None:
            creation_of[pid] = created
        elif state == "unreadable":
            unreadable.add(pid)
    return ProcessSnapshot(parent_of, creation_of, unreadable)


def _process_handle(pid: int, access: int):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = kernel32.OpenProcess(access, False, int(pid))
    error = int(ctypes.get_last_error())
    return kernel32, handle, error


def _creation_ticks(kernel32, handle) -> int:
    import ctypes
    from ctypes import wintypes

    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    ok = kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user))
    if not ok:
        raise OSError(ctypes.get_last_error() or 1, "GetProcessTimes")
    return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)


def _exit_code(kernel32, handle) -> int | None:
    import ctypes
    from ctypes import wintypes

    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    code = wintypes.DWORD()
    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
        return None
    return int(code.value)


def _probe_windows_identity(pid: int) -> tuple[bool, int, int | None, int | None]:
    """打开一次句柄，同时读创建时间和退出码。打不开时不把未知错误当成已退出。"""
    kernel32, handle, error = _process_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return False, int(error), None, None
    try:
        try:
            created = _creation_ticks(kernel32, handle)
        except OSError:
            return True, 0, None, None
        return True, 0, int(created), _exit_code(kernel32, handle)
    finally:
        _close_handle(kernel32, handle)


def _close_handle(kernel32, handle) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle(ctypes.c_void_p(int(handle)))


def _read_creation_ticks(pid: int) -> tuple[str, int | None]:
    kernel32, handle, error = _process_handle(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        if error == ERROR_INVALID_PARAMETER:
            return "gone", None
        return "unreadable", None
    try:
        return "ok", _creation_ticks(kernel32, handle)
    except OSError:
        return "unreadable", None
    finally:
        _close_handle(kernel32, handle)


def _terminate_matching_identity(pid: int, expected_creation: int | None) -> str:
    if pid <= 0 or pid == os.getpid():
        return "skipped_protected"
    access = PROCESS_QUERY_LIMITED_INFORMATION | 0x0001
    kernel32, handle, error = _process_handle(pid, access)
    if not handle:
        return termination_decision(expected_creation, False, error, None)
    try:
        observed = _creation_ticks(kernel32, handle)
        decision = termination_decision(expected_creation, True, 0, observed)
        if decision != "kill":
            return decision
        import ctypes
        from ctypes import wintypes

        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        if not kernel32.TerminateProcess(handle, 1):
            # 创建时间已经核对过。句柄还被启动方握着时，再次结束会失败，但退出码已经不是 259。
            code = _exit_code(kernel32, handle)
            if code is not None and code != STILL_ACTIVE:
                return "gone"
            return "unconfirmed"
        return "killed"
    finally:
        _close_handle(kernel32, handle)


def _confirm_identity_gone(pid: int, expected_creation: int | None, stop: threading.Event) -> str:
    """同一个身份退出码已经写出就算 gone，不必等到最后一个句柄关闭。"""
    deadline = time.monotonic() + 0.25
    while True:
        if stop.is_set():
            return "unconfirmed"
        if not expected_creation:
            return "unconfirmed"
        state = identity_liveness(pid, int(expected_creation))
        if state == "gone":
            return "gone"
        if state != "present":
            return "unconfirmed"
        if time.monotonic() >= deadline:
            return "alive"
        time.sleep(0.02)


def _signal_many(pid: int, targets: list[int], sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    for item in [pid, *targets]:
        try:
            os.kill(item, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def child_env(overlay: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.upper() in {"AUTOWORK_TOKEN", "AUTOWORK_SESSION"}:
            del env[key]
    for key, value in overlay.items():
        env[key] = value
    return env


# OpenProcess 的 last-error。信号 0 不是 Windows 的存活探测：
# os.kill(pid, 0) 对活着的 PID 和无效 PID 都会抛出 WinError 87。
ERROR_INVALID_PARAMETER = 87
ERROR_ACCESS_DENIED = 5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def windows_liveness_from_open(opened: bool, last_error: int, exit_code: int | None = None) -> bool:
    """解释一次 OpenProcess 以及可选的退出码。

    返回 True 表示进程已经退出。87 表示 PID 无效。5 表示无权查询，不能当成已退出。
    打开成功但没有退出码时，不能判断；退出码 259 表示仍在运行。
    其他退出码表示进程已经结束，即使还有句柄留着这个 PID 对象。
    其他打开错误继续抛出。
    """
    if not opened:
        if last_error == ERROR_INVALID_PARAMETER:
            return True
        if last_error == ERROR_ACCESS_DENIED:
            return False
        raise OSError(last_error, "OpenProcess 存活检查失败")
    if exit_code is None or exit_code == STILL_ACTIVE:
        return False
    return True


def windows_liveness_raw(pid: int) -> dict:
    """只读诊断。不结束进程。opened、last_error、exit_code 哪一步没发生就留空。"""
    import ctypes
    from ctypes import wintypes

    detail = {"pid": int(pid), "opened": False, "last_error": None, "exit_code": None}
    if os.name != "nt" or pid <= 0:
        return detail
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        detail["last_error"] = int(ctypes.get_last_error())
        return detail
    detail["opened"] = True
    try:
        detail["exit_code"] = _exit_code(kernel32, handle)
        if detail["exit_code"] is None:
            detail["last_error"] = int(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)
    return detail


def _windows_is_gone(pid: int) -> bool:
    detail = windows_liveness_raw(pid)
    if not detail["opened"]:
        return windows_liveness_from_open(False, int(detail["last_error"] or 0))
    if detail["exit_code"] is None:
        raise OSError(int(detail["last_error"] or 1), "GetExitCodeProcess")
    return windows_liveness_from_open(True, 0, int(detail["exit_code"]))


def is_gone(pid: int) -> bool:
    if os.name == "nt":
        return _windows_is_gone(pid)
    stat = Path(f"/proc/{pid}/stat")
    if not stat.exists():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False
    try:
        text = stat.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    marker = text.rfind(")")
    parts = text[marker + 2 :].split()
    if not parts:
        return False
    return parts[0] in {"Z", "X"}
