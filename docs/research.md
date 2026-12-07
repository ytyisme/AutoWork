# 实现前核对

2026-12-07 核对了本机五个 CLI 的版本和帮助。下表记录显式续接参数。早期命令资料和许可核对来自 2026-11-18。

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

配额探测默认关闭。启用后，调度器每 30 分钟在工具空闲时尝试采样。手动探测还需确认。解析不到有效数值时保留未知。`--dangerously-skip-permissions` 存在于文档，AutoWork 不传。可选的 `--sandbox` 只有任务勾选才传。

登录：Headless 文档只说未认证时运行提示词会报 authentication required。没有单独的非交互 whoami，所以登录状态保持未知，不用提示词去试。

## Grok `grok`

来源：

- https://docs.x.ai/build/cli/headless-scripting
- https://docs.x.ai/build/cli/reference
- https://docs.x.ai/build/modes-and-commands
- 源码用户指南提到 `streaming-messages-json`：https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/14-headless-mode.md

公开 Headless 页列出 `-p` / `--single`、`--output-format plain|json|streaming-json`、`-m`、`--cwd`、`--no-auto-update`、`--always-approve`。AutoWork 默认 `streaming-json` 和 `--no-auto-update`，不传 `--always-approve`。`streaming-messages-json` 只作为可改的输出格式，因为公开 Headless 页本次没有列出它，源码用户指南有。

本机 1.0.100 的 `grok usage --help` 列出了 `--json`。不带会话 ID 查询套餐需要后台服务。AutoWork 不定时探测 Grok，手动探测仍需启用并确认。本次只核对帮助，未查询真实套餐。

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

非交互入口是 `codex exec`，`--json` 输出 JSONL。文档写默认沙箱为 read-only。AutoWork 显式传沙箱参数。默认只读，本地代码工单的编码阶段使用 `workspace-write`。续接时保留父命令的沙箱和目录。不传 `danger-full-access`、`--yolo`、`--dangerously-bypass-approvals-and-sandbox` 或 `--approve-for-me`。

`codex login status` 是文档中的只读登录检查，退出码 0 表示已有凭证。AutoWork 展示清理后的原文，不解析成本地没有的余额。

`/usage` 在文档里是交互式斜杠命令。`codex app-server` 标成 Experimental，不使用。账户配额保持未知。

非交互页还写 `--full-auto` 已不再支持。参数检查仍拒绝这个字符串。

## Claude `claude`

来源是本机 `claude.exe --help`，版本 2.1.337。非交互用 `-p` / `--print`，输出用 `--output-format stream-json`。

权限只用 `--permission-mode plan` 或 `acceptEdits`。问答、规划和审查用 `plan`。只有改代码的编码步骤用 `acceptEdits`。流式打印附加 `--verbose`。当前版本帮助未列出旧参数 `--permission-prompts none`，适配器已移除它。不传 `--dangerously-skip-permissions`，也不传 `bypassPermissions`。

登录用 `claude auth status`，只读。没有把用量命令当成稳定配额接口，账户配额保持未知。

包装脚本 `D:\MyInstall\AI\bin\claude.cmd` 只设置 `TZ` 并调用 `D:\MyInstall\AI\claude-code\bin\claude.exe`。

## 原生会话参数

| 工具 | 本机版本 | 按标识恢复的入口 |
| --- | --- | --- |
| Antigravity | 1.5.25 | `--conversation ID` |
| Grok | 1.0.100 | `--resume ID` |
| Cursor | 2026.12.02-8b70b6c | `--resume ID` |
| Codex | 0.174.0 | `exec resume ID` |
| Claude | 2.1.337 | `--resume ID` |

帮助中存在参数只能证明命令行提供该入口。实际续接还依赖当前输出格式、标识、工作区、权限及供应商保存的会话。不能用“最近一次”替代指定 ID。升级 CLI 后应核对参数、事件格式和两轮连续问答，再判断实际兼容性。

## 配额结论

| 供应商 | 账户限额 | 证据 |
| --- | --- | --- |
| Antigravity | 需验证，默认不探测 | Headless 页承认 `/usage` 由 CLI 回答，但没有稳定的不计费 JSON 合同 |
| Grok | 需验证，默认不探测 | 本机帮助支持 `grok usage --json`，实际可用性和返回格式待验证 |
| Cursor | 未知 | 没有稳定非交互账户配额 API |
| Codex | 未知 | `login status` 只说明登录；不用实验 app-server |
| Claude | 未知 | `auth status` 只说明登录；不把用量命令当成配额 |

本地字符估算按供应商记录，不能换算套餐余额。调度只采用最近 60 分钟的有效额度样本。当前配置将 Grok 和 Cursor 放入同一额度组，缺少自身样本时可参考组内样本。这是本项目配置假设，不能据此断言不同供应商的账户通用。
