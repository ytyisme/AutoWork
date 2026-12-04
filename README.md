# AutoWork 自动工单

AutoWork 把问答和代码修改交给本机安装的 AI 命令行工具，提供管理员工单台和日汇智能体两个网页入口。它发现并启动 Antigravity `agy`、Grok `grok`、Cursor `agent` / `cursor-agent`、Codex `codex`、Claude `claude`，也提供一个标明为夹具的本地假进程，用来验证队列、超时、取消和输出。

认证留在各 CLI 自己的登录流程里。AutoWork 不读取凭据文件，不导出密钥，也不默认添加 `--force`、`--yolo`、`--always-approve`、`--dangerously-*`。任务一旦开始，失败、超时或限额都不会自动换一个供应商重跑。

## 当前功能

| 入口 | 怎么用 | 结果 |
| --- | --- | --- |
| 管理页 · 问答 | 输入问题，查看分派后点「开始」 | 一个 CLI 回答，完成后显示给客户的正文 |
| 管理页 · 改代码 | 输入需求和已有源码目录或 HTTP(S) 网址 | 三个不同 CLI 依次规划、编码、审查，最终展示审查结论 |
| 管理页 · 记录 | 选中工单，查看分工、阶段状态和当前输出 | 运行中可点「停止」，已写入的文件不会自动回滚 |
| 日汇智能体 `/agent` | 用管理员配置的账号登录，发送文字或附图提问 | 查看本账号记录、回答及生成的视频，可退出登录 |

### 工单如何执行

- 文字问答可通过设置指定 CLI，否则按启用档案分派。改代码至少要启用三个不同供应商。系统按各角色的适配分比较候选，优先分配领先优势最大的角色。同分时会参考档案偏好。分派时不保证程序已安装或已登录，开始前请检查「五个 CLI」。
- 改代码时，填写本机目录才能明确指定工作区。网址会写进任务说明，调度器不会自动克隆仓库。每步成功后才把已有输出交给下一步。失败、超时、需批准或取消会停止后续步骤。
- 「给客户」是页面展示。系统不会自动发送给客户。工单成功只表示各阶段任务成功结束，交付前仍需检查文件差异和实际测试结果。
- 管理页可查看全部工单，包括日汇账号提交的内容。底层还提供单任务预览、队列、日志、事件、手动重新排队、档案和探测接口。当前首页只展示工单操作和账号配置。工单分工与单任务加权评分分别由 `autowork/jobs.py` 和 `autowork/routing.py` 实现。

### 日汇智能体

在管理页展开「日汇智能体」，填写登录名、显示名和密码并写入配置。用户打开同一服务的 `/agent` 登录。每次发送独立创建工单，历史记录供查看，追问时请补充必要上下文。

- 附图问题交给 Grok。普通看图请求返回文字，附图且命中视频生成意图时请求生成视频。提示词指定第一张作首帧、其余作参考，目标为竖屏 9∶16、6 秒。实际生成取决于本机 Grok 和账号能力。
- 每次最多 8 张 JPG、PNG、WebP 或 GIF，单张最多 4,000,000 字节。编码后的整份请求还受 12,000,000 字节限制。多图发送失败时可减少张数或压缩图片。

## 运行

需要 Python 3.11 或更新版本。没有第三方依赖。

```bash
# macOS / Linux
./scripts/launch.sh
```

```bat
:: Windows
scripts\launch.bat
```

```powershell
# Windows PowerShell 5.1 或更新版本，不需要安装 pwsh
.\scripts\launch.ps1
```

`launch.bat` 是 CRLF 的 ASCII 脚本。`launch.ps1` 是带 UTF-8 BOM 的 ASCII 脚本，给 Windows PowerShell 5.1 用。

默认监听 `127.0.0.1:47321`。手机访问和账号文件位置见[运行说明](docs/running.md)。终端会打印一条带会话令牌的本机链接，用它打开页面。不要把链接发给别人。

自检只跑夹具，不调用真实 CLI：

```bash
python3 -m autowork --self-check
```

数据默认在用户目录 `.autowork`。可用 `AUTOWORK_HOME` 或 `--data-dir` 改位置。

## 测试

Windows 可先设置 `AUTOWORK_PYTHON` 为已有解释器的完整路径，再运行夹具自检和测试套件。

```bat
scripts\launch.bat --self-check
"%AUTOWORK_PYTHON%" -m unittest discover -s tests -v
```

`AUTOWORK_PYTHON` 可以指向已有的 uv 解释器，例如 `%APPDATA%\uv\python\cpython-3.15.2-windows-x86_64-none\python.exe`。启动脚本不会安装 Python，也不会改 PATH。

2026-12-04 在 Windows、Python 3.15.2 上通过批处理夹具自检和 23 项定向测试，覆盖路由与适配、调度和 HTTP。回环测试在允许本机连接后补跑通过。本次未跑完整套件，未联调真实 CLI、手机或视频生成。

## 文档

- [运行与 Windows 约定](docs/running.md)
- [命令、配额和许可核对](docs/research.md)
- [本机安全边界](docs/security.md)
