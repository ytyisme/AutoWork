# 运行说明

## 启动

在解压后的目录里执行 `scripts/launch.sh`、`scripts/launch.bat` 或 `scripts/launch.ps1`。脚本只把当前目录设为 AutoWork 根目录，然后用找到的解释器执行 `python -m autowork`。它不修改 PATH，不安装 Python 或其他软件，也不改写各 CLI 的安装目录。

Windows 上 `py` 可能不存在，应用商店的 Python 别名也会失败。启动脚本按这个顺序找已经装好的解释器：

1. 环境变量 `AUTOWORK_PYTHON` 指向的 `python.exe`。设置了但文件不能作为 Python 3.11+ 运行时，脚本直接退出，不会改去试别的解释器。
2. `%APPDATA%\uv\python\cpython-*-windows-*\python.exe` 和 `%LOCALAPPDATA%\uv\python` 下的同类目录。能运行的里面选版本号最高的。不调用 `uv python install`。
3. PATH 里的 `python`，跳过 `WindowsApps` 应用商店别名。
4. 最后才试 `py -3`，同样跳过应用商店别名，并且先做一次短探测。

```bat
set AUTOWORK_PYTHON=%APPDATA%\uv\python\cpython-3.15.2-windows-x86_64-none\python.exe
scripts\launch.bat --port 47321 --data-dir %USERPROFILE%\.autowork
```

`launch.bat` 以 CRLF 保存，并且只有 ASCII。`cmd.exe` 不把单独的 LF 当成换行，上一行的多字节字符还可能把下一行吃掉，验收里就出现过命令碎片 `RK_HOST`。`launch.ps1` 以 UTF-8 BOM 加 CRLF 保存，正文也只有 ASCII。Windows PowerShell 5.1 对没有 BOM 的脚本按系统 ANSI 代码页读取，UTF-8 中文会把引号并进双字节字符，解析报引号不匹配并以退出码 1 结束。不要求安装 PowerShell 7。

Windows 自动查找失败时，可显式设置上述解释器路径。本次批处理自检用此方式通过。

默认地址是 `http://127.0.0.1:47321/`。端口占用时使用 `--port`。启动参数变更需要重启对应进程。

管理页请打开终端打印的完整链接。页面会写入 `SameSite=Strict; HttpOnly` 的会话 cookie，并要求脚本再带上 `X-AutoWork-Token`。没有这两个凭证，管理接口拒绝访问。

## 手机访问和数据位置

仅在可信网络中需要手机访问时，启动脚本可附加 `--host 0.0.0.0`。手机打开终端提示的局域网地址加 `/agent`。若未列出地址，可使用电脑在该网络的 IPv4 和实际端口。只给用户日汇入口，保留管理链接自用。两个入口共用 HTTP 监听，详见[访问边界](security.md)。

工单、任务记录和上传目录随数据目录保存。日汇账号默认在项目的 `config/rihui.users.json`，可用 `RIHUI_USERS` 指定文件。会话文件 `rihui.sessions.json` 与账号文件同目录。切换数据目录不会自动切换账号文件。不要公开这些文件、运行日志或上传内容。

## Windows 约定路径

这些是已知安装事实，不是本次 Linux 进程探测到的结果。AutoWork 在 Windows 上会检查它们，但不会修改：

| CLI | 包装脚本 | 直接程序 | 其他 |
| --- | --- | --- | --- |
| Antigravity | `D:\MyInstall\AI\bin\agy.cmd` | `D:\MyInstall\AI\antigravity\bin\agy.exe` | 约定 v1.5.10 |
| Grok | `D:\MyInstall\AI\bin\grok.cmd` | `D:\MyInstall\AI\grok\bin\grok.exe` | 约定 v1.0.89 |
| Cursor | `D:\MyInstall\AI\bin\agent.cmd` 与 `cursor-agent.cmd` | `D:\MyInstall\AI\cursor-agent\versions\2026.11.17-f532c45\node.exe` 加同目录 `index.js` | 约定 v2026.11.17-f532c45。没有 `agent.exe`。`agent.cmd` 会走 promote-staged 和 PowerShell，AutoWork 不执行它。`agent` 保持为 Cursor |
| Codex | `D:\MyInstall\AI\bin\codex.cmd` | `D:\MyInstall\AI\codex\bin\codex.exe` | 约定 v0.170.0，`CODEX_HOME=D:\MyInstall\codex-home` |
| Claude | `D:\MyInstall\AI\bin\claude.cmd` | `D:\MyInstall\AI\claude-code\bin\claude.exe` | 本机看到 v2.1.332。不传 `--dangerously-skip-permissions` |

也可以通过设置接口填写直接 exe 和额外环境变量。`CODEX_HOME` 只放进 Codex 子进程，不写进系统环境。

## `.cmd` 怎么执行

Windows 的 `CreateProcess` 在 `shell=False` 时不能把 `.cmd` 当成可执行文件。AutoWork 因此不做这种假设。

1. 读取包装脚本文本。
2. 只接受简单的 `set`、以及一条以 `%*` 结尾的程序行。`%~dp0` 按脚本所在目录替换。
3. 然后直接启动解析出的 exe，并把读到的环境变量放进子进程。
4. 出现 `&`、管道、重定向、多条命令或无法展开的 `%` 时，拒绝执行。
5. 只有设置里明确打开「cmd.exe 回退」时，才使用 `cmd.exe /d /s /c` 加上逐个引用后的单个命令字符串。这仍然是 `shell=False` 的参数数组。默认关闭。
6. 含换行的参数不会交给 cmd.exe。

这条引用规则按 CommandLineToArgvW 加 cmd 脱字符实现，并在字符串层面做了测试。当前开发环境没有 `cmd.exe`，所以没有在 Windows 上实际跑过这条回退。

## 取消

Linux 和 macOS：子进程使用新会话，取消时向进程组发送 SIGTERM，再发送 SIGKILL，并沿 `/proc` 找子孙。父进程先退出后，Linux 会把子进程改挂到别的父进程，`/proc` 里的父子链可能断开。

Windows 不使用 `taskkill /T`。那个开关要先找到仍然存在的根 PID；根已经退出时它停止，子孙继续运行。取消时先只读一张 PID 到父 PID 的表，选出记下的 PID 的子孙。叶子在前。根已经不在表里时，不再对这个 PID 调用结束，以免系统把 PID 分给了别的进程。每个要结束的 PID 都先打开句柄并核对创建时间，创建时间不一致就不调用 `TerminateProcess`。不调用 `WaitForSingleObject`，不按映像名或命令行匹配，也不结束 AutoWork 自己的 PID。只对这棵树里的 PID 查询创建时间。

上界到达后不再批准下一个 PID。已经进入的那一次系统调用仍可能返回。取消前会记下看到的 PID 和创建时间。根退出后，子进程可能改挂到别的父进程，这时父子表是空的，不能据此说子孙已经退出。只有每一个记下的身份都被证明不在，结果才是 `finished`。证明可以是 PID 无效、这个 PID 已经是另一个创建时间，或创建时间仍然相同但退出码不是 259。最后一种是进程已经结束、启动方的句柄还留着。活着的子孙退出码仍是 259，必须保持未确认。无权打开、创建时间没读到、或没有退出码时，也不能说成已经退出。创建时间对不上时，结束决定仍是跳过这个 PID，不读取它的退出码来调用 `TerminateProcess`；这个 PID 还出现在父子表里时，整次取消也不能写成已经结束。还有身份活着、读不到，或根本没有记下身份时，保持未确认。之后的只读核对也用这些身份，不用一张新的空父子表把未确认改成已取消或已超时。改写不重新结束进程，也不自动重跑。并发名额在未确认时就会释放，另一个本来就在排队的不同任务仍可能在孤儿还活着时开始；这是未确认状态的边界，不是重试。

服务关闭时先标记停止并通知正在跑的探测，等请求线程离开，再关闭 SQLite。客户端已经断开时不再写第二条响应。

这些 Windows 调用没有在这次修改后的代码上重新执行。`826c3bb` 的 Windows 复测是 47 项里 1 项失败、2 项跳过。超时取消和真实的根退出、孙进程仍在都已通过，3 秒界限保持不变。失败的是新建的 `test_held_handle_exit_runs_cancel_and_reconcile`：`_terminate_matching_identity` 返回 killed 后，`exit_code=1`、`is_gone` 为真、身份是 gone、创建时间仍可读，但 `Popen.poll()` 仍是 None。当时进程句柄上的等待约 50 毫秒返回 258，下一拍才返回 0，`poll()` 才得到 1。退出码可见和句柄被通知不是同一瞬间。生产结果仍按退出码写成 finished，不为了这个间隔去等句柄。夹具只在断言自己的 `poll()` 之前，用原来的 3 秒上界等待并回收这个 Popen。Windows 仍未验证。端口 47322 上的服务保持停止，这里没有重新启动它。

存活检查在 Windows 上使用 `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`，打开成功后再读退出码。错误 87 表示 PID 无效，错误 5 表示无权查询，其他打开错误继续抛出。退出码 259 表示仍在运行；其他退出码表示进程已经结束，即使句柄还留着这个 PID 对象，也即使这个句柄还没有被通知。身份核对使用同一次打开读到的创建时间和退出码：创建时间相同且退出码不是 259，这个身份就是 gone；创建时间相同且仍是 259，才是 present。不调用 `WaitForSingleObject`。`os.kill(pid, 0)` 只留在 Linux/macOS 分支；在 Windows 上它对活着的进程也会抛出 WinError 87，不能用来判断进程是否已退出。

重启后，上次标成运行中的任务改成「已中断」，不会按 PID 领养，也不会自动重跑。

## 工作目录

任务没有填写目录时，使用数据目录下的 `work`，而不是 AutoWork 源码目录。真实 CLI 仍按它自己的权限工作。代码工单使用本地目录时，编码阶段为 Codex 选择 `workspace-write`，其他情况选择 `read-only`。Claude 编码阶段使用 `acceptEdits`，其余阶段使用 `plan`。其他工具的权限由各自实现决定。

## 探测与夹具

管理接口提供版本、登录状态和可选用量探测。账户配额与本地字符估计分开记录，未知值不能据此推算。探测命令和限制见[命令核对](research.md)。当前首页没有独立工具页。

`--self-check` 或单任务接口指定的夹具使用 `autowork/fixtures/fake_cli.py`。夹具不参与正常工单分派，其输出不能证明供应商登录、配额或实际执行能力。
