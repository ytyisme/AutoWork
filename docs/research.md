# 实现前核对

核对日期：2026-11-18。范围只覆盖本次适配器用到的命令、配额说法，以及三个候选仓库的许可。没有把它们的代码复制进来。

## 许可

| 仓库 | 观察到的许可 | 处理 |
| --- | --- | --- |
| https://github.com/yicheng47/runner | MIT，Copyright (c) 2026 Yicheng Wang (Jason Wang)。多 CLI 图形界面，供应商组合和 AutoWork 不同。 | 不复用代码，因此不把对方版权声明写进本程序。 |
| https://github.com/brandstaetter/agent-usage-dashboard | MIT，Copyright (c) 2026 Agent Usage Dashboard contributors。配额面板的一个子集。 | 不复用代码。 |
| https://github.com/greenfield-inc/Pane | AGPL-3.0，另有署名附加条款，Copyright (c) 2025 Dcouple Inc。终端代理管理器。 | 不复制代码，也不把 AGPL 程序并进这个独立草稿。 |

独立实现比按这些仓库改叉更小，也避免把 AGPL 义务带进来。

## Antigravity `agy`

来源：

- https://antigravity.google/docs/cli/headless
- https://antigravity.google/docs/cli/reference

观察到的稳定打印参数：`-p` / `--print` / `--prompt`，`--output-format text|json|stream-json`。流式事件有 `init`、`step_update`、`result`。Headless 文档写明 `/usage` 由 CLI 自己回答，不能塞进 `--input-format stream-json`，并建议单独运行 `agy -p /usage`。同一页没有把 `agy -p /usage --output-format json` 的配额 JSON 定义成稳定且保证不计费的接口。第三方实现声称它返回分组且 token 为 0，本次没有把它当成已证实。

因此配额探测默认关闭，必须手动确认。解析不到分组就不填剩余额度。`--dangerously-skip-permissions` 存在于文档，AutoWork 不传。可选的 `--sandbox` 只有任务勾选才传。

登录：Headless 文档只说未认证时运行提示词会报 authentication required。没有单独的非交互 whoami，所以登录状态保持未知，不用提示词去试。

## Grok `grok`

来源：

- https://docs.x.ai/build/cli/headless-scripting
- https://docs.x.ai/build/cli/reference
- https://docs.x.ai/build/modes-and-commands
- 源码用户指南提到 `streaming-messages-json`：https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/14-headless-mode.md

公开 Headless 页列出 `-p` / `--single`、`--output-format plain|json|streaming-json`、`-m`、`--cwd`、`--no-auto-update`、`--always-approve`。AutoWork 默认 `streaming-json` 和 `--no-auto-update`，不传 `--always-approve`。`streaming-messages-json` 只作为可改的输出格式，因为公开 Headless 页本次没有列出它，源码用户指南有。

CLI Reference 的子命令表没有 `usage`。交互式 `/usage` 在模式与命令页。`grok usage --json` 因此标成需验证，默认不跑，也不附加任何会启动守护进程的参数。超时后只结束 AutoWork 自己拉起的进程树。

没有只读 whoami。`grok login` 会开始登录，所以不拿它探测认证。

## Cursor `agent`

来源：

- https://cursor.com/docs/cli/reference/parameters
- https://cursor.com/docs/cli/reference/output-format
- https://cursor.com/docs/cli/reference/authentication
- https://cursor.com/docs/cli/using

`-p` / `--print` 配合 `--output-format text|json|stream-json`。`status` 与 `whoami` 等价，`--format json` 是只读认证状态。AutoWork 用 `status --format json`，并清理密钥样文本。

Using 页写明：非交互模式会执行已被允许的动作；需要批准的动作会被拒绝，除非传入 `--force`。AutoWork 不传 `--force`、`--yolo` 或 `--approve-mcps`。`--trust` 默认关闭，设置里可以单独打开，文案说明它只影响工作区信任提示。

没有稳定的非交互账户配额接口。交互式 `/usage` 不拿来刮。配额保持未知。

`agent` 这个命令名保持给 Cursor。发现 PATH 上的 `agent` 时，如果路径不在约定的 Cursor 目录，只提示确认，不替换二进制，也不改 PATH。

Windows 验收看到的安装树不是 `agent.exe`。`D:\MyInstall\AI\cursor-agent\agent.cmd` 会调用 promote-staged 和 PowerShell，真正的入口是 `versions\2026.11.17-f532c45\node.exe` 与同目录 `index.js`。AutoWork 只读取这个目录并直接启动这两个文件，不执行该 `.cmd`。目录名不是版本命令的输出；版本仍通过 `--version` 采样。这次没有把该脚本的全文从用户机器上传回来。

## Codex `codex`

来源：

- https://learn.chatgpt.com/docs/non-interactive-mode
- https://learn.chatgpt.com/docs/developer-commands

非交互入口是 `codex exec`，`--json` 输出 JSONL。文档写默认沙箱为 read-only。AutoWork 总是显式传 `--sandbox read-only`，只有任务改选时才传 `workspace-write`。不传 `danger-full-access`、`--yolo`、`--dangerously-bypass-approvals-and-sandbox` 或 `--approve-for-me`。

`codex login status` 是文档中的只读登录检查，退出码 0 表示已有凭证。AutoWork 展示清理后的原文，不解析成本地没有的余额。

`/usage` 在文档里是交互式斜杠命令。`codex app-server` 标成 Experimental，不使用。账户配额保持未知。

非交互页还写 `--full-auto` 已不再支持。参数检查仍拒绝这个字符串。

## Claude `claude`

来源是本机 `claude.exe --help`，版本 2.1.332。非交互用 `-p` / `--print`，输出用 `--output-format stream-json`。

权限只用 `--permission-mode plan` 或 `acceptEdits`。问答、规划和审查用 `plan`。只有改代码的编码步骤用 `acceptEdits`。同时传 `--permission-prompts none`，需要额外批准的动作会被拒绝，而不是挂起等待输入。不传 `--dangerously-skip-permissions`，也不传 `bypassPermissions`。

登录用 `claude auth status`，只读。没有把用量命令当成稳定配额接口，账户配额保持未知。

包装脚本 `D:\MyInstall\AI\bin\claude.cmd` 只设置 `TZ` 并调用 `D:\MyInstall\AI\claude-code\bin\claude.exe`。

## 版本交集

用户机器上的约定版本是 agy 1.5.10、grok 1.0.89、cursor-agent 2026.11.17-f532c45、codex 0.170.0、claude 2.1.332。适配器只使用上述文档和这些已知打印参数的交集，不追实验旗标，也不在本机替用户升级。

## 配额结论

| 供应商 | 账户限额 | 证据 |
| --- | --- | --- |
| Antigravity | 需验证，默认不探测 | Headless 页承认 `/usage` 由 CLI 回答，但没有稳定的不计费 JSON 合同 |
| Grok | 需验证，默认不探测 | 公开子命令表没有 `usage`；交互式 `/usage` 不能当成 `grok usage --json` |
| Cursor | 未知 | 没有稳定非交互账户配额 API |
| Codex | 未知 | `login status` 只说明登录；不用实验 app-server |
| Claude | 未知 | `auth status` 只说明登录；不把用量命令当成配额 |

本地「字符数 / 4」只属于 AutoWork 自己的任务记录，按供应商分开，不合成一个额度池。
