# Codex Quota Resume

**Resume a Windows Codex task in its original chat after a usage limit resets.**

[Download v0.1.6-alpha for Windows](https://github.com/HalAlexander/codex-quota-resume/releases/download/v0.1.6-alpha/codex-quota-resume-v0.1.6-alpha.zip) · [SHA-256](https://github.com/HalAlexander/codex-quota-resume/releases/download/v0.1.6-alpha/codex-quota-resume-v0.1.6-alpha.sha256) · [简体中文](#简体中文) · [MIT](LICENSE)

Enable the desktop switch, start a long task, and leave Codex open. If the task stops on a confirmed usage limit, the watcher records the interruption locally. When the allowance returns, it can queue one continuation in the same chat. If you have already taken over, it cancels the unsent request.

**Monitoring makes no model requests.** A continuation starts a real Codex turn. It can consume your allowance and use tools under the chat's existing permissions. Enable it only for work you are comfortable resuming unattended.

## Quick start

You need Windows, the installed Codex desktop app signed in with ChatGPT, and Python 3.10 or newer with Tk and `pythonw.exe`. No external Python packages are required. The desktop controls and the continuation message are in Simplified Chinese.

1. Extract the entire release ZIP into a folder you plan to keep. Run `Install.cmd` from that folder.
2. Open **Codex 额度续跑** on your desktop. Monitoring starts **off** on a fresh install.
3. Choose **选择项目…** for one exact project folder, or **全部项目** for all eligible local projects. Select **开启监控** to enable monitoring.
4. Start work in the desktop chat input box. Keep the PC awake, Windows signed in and Codex running for prompt recovery.

To stop monitoring, choose **关闭监控**. Turning it off or changing the project scope cancels pending requests. A message already sent to Codex stays in its queue.

**Already hit a limit?** Choose **补接最近中断** to review eligible interruptions from the last 24 hours. Confirm the chat before adding it. The watcher never needs a model call to find these candidates.

## What happens when the limit resets?

| Situation | Behavior in this alpha |
| --- | --- |
| Five-hour limit | Uses the reset time reported by Codex, with a 15-second buffer. A limit that resets in 20 minutes does not start a new five-hour wait. |
| Weekly or overlapping limits | Waits for the latest known reset among exhausted windows. The plan name does not determine the timer. |
| Unexpected early reset | The watcher can miss an early refill until the scheduled check. If you resume manually, a newer direct turn cancels the unsent request. |
| Different login or workspace | Waits for the matching login and workspace. The watcher never switches accounts. |
| Sleep, offline or Codex closed | Pending work stays on disk. Recovery requires Codex and connectivity. The watcher does not wake the PC. |

The primary use case is the five-hour window many Plus users encounter. Weekly limits can also affect Plus and Pro users. Check the [current plan rules](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-shared-usage-limits) and your own usage screen.

### What the watcher checks

- **Before registration**, it looks for a structured usage-limit failure and confirms the same failed turn through Codex. Normal completion, network errors, manual stops, subagents, pending tool calls and previous automatic continuations do not qualify.
- **Before sending**, it checks the login, workspace, allowance, project scope, latest turn and queue. A recognized direct desktop or Android turn can cancel an unsent request. Android input does not enroll a new task.
- **After submission**, it looks for the exact recovery message in the original chat. An uncertain submission is checked for a receipt instead of retried blindly. A receipt proves that a new turn started. It cannot guarantee that the work finished.

There is a small race if you type between the final check and the queue operation. The app must be able to load the original chat. The desktop CLI must support `codex queue --resume` and the installed App Server must expose the required chat, identity, queue and allowance data. Changes to Codex can affect compatibility.

### Evidence and limits

Earlier builds recovered three observed five-hour interruptions with one matching continuation each. The unchanged v0.1.6-alpha runtime was checked against a saved recovery and the included tests. A complete live five-hour recovery on this exact build remains unconfirmed. In two chats affected by one early weekly reset, the user resumed work before the next scheduled check. Treat paired logins as experimental.

## 简体中文

**在 Windows 版 Codex 因额度耗尽而中断后，等额度恢复，在原聊天继续一次。** 如果你已经发起新回合，后台会撤销尚未发送的旧待办。

[下载 Windows 版 v0.1.6-alpha](https://github.com/HalAlexander/codex-quota-resume/releases/download/v0.1.6-alpha/codex-quota-resume-v0.1.6-alpha.zip) · [校验文件](https://github.com/HalAlexander/codex-quota-resume/releases/download/v0.1.6-alpha/codex-quota-resume-v0.1.6-alpha.sha256)

### 安装和使用

1. 在 Windows 版 Codex 桌面应用中登录 ChatGPT。安装 Python 3.10 或更高版本，包含 Tk 和 `pythonw.exe`。无需额外安装 Python 包。
2. 将 ZIP 完整解压到长期保留的文件夹，双击 `Install.cmd`。程序直接从这个目录运行。
3. 打开桌面的 **Codex 额度续跑**。首次安装默认关闭。可用 **选择项目…** 限定一个项目根目录，或选择 **全部项目**，再点 **开启监控**。
4. 从桌面输入框启动任务。希望及时续跑时，请让电脑保持唤醒、Windows 保持登录、Codex 保持运行并联网。

**后台检测不调用模型。** 自动续跑会向原聊天发送一条中文继续指令，使用正常额度，并可能按原聊天的权限执行工具。建议先选择适合无人值守的项目。

- **已中断才开启**时，可点 **补接最近中断**，核对过去 24 小时内符合条件的候选聊天并确认。
- **关闭监控**或切换项目范围会取消未发送的待办。已进入 Codex 队列的消息仍由 Codex 处理。
- **卸载**时双击 `Uninstall.cmd`。它会移除当前安装的计划任务和桌面快捷方式，保留解压目录和私有记录。卸载输出中的 `retainedState` 指向保留的状态目录。

### 额度、账号和实测范围

| 场景 | 当前行为 |
| --- | --- |
| 五小时额度 | 按 Codex 报告的重置时间再留 15 秒。还剩 20 分钟就重置时，只等这段剩余时间和缓冲。 |
| 周额度或多项额度同时耗尽 | 取已耗尽窗口中最晚的已知重置时间。程序不按套餐名称写死等待时长。 |
| 额度提前重置 | 可能等到原定复查时间才发现。需要立即继续时可以手动接手。 |
| 换号 | 等待对应登录和工作区，不会自动切号。双登录功能须另行启用。 |
| 断网、休眠或关闭 Codex | 待办保存在本机，恢复后继续处理。程序不会唤醒电脑。 |

后台只为能核实的额度中断自动登记。正常结束、手动停止、普通网络错误、子代理回合、有未完成工具调用的回合和自动续跑回合均不自动登记。发送前重新核对登录、额度、原聊天最后一轮和队列。确认用户已经接手后会撤销未发送的待办。可识别的 Android 直接输入能撤销旧待办，不能自动登记新任务。

最后一次检查与提交之间仍有很短的并发窗口。结果不确定时，后台核对回执，避免重复提交。原聊天必须能被 Codex 加载。配套 CLI 需支持 `codex queue --resume`，App Server 需提供聊天、队列、登录和额度读取接口。Codex 更新可能影响兼容性。

早期版本有三次五小时额度耗尽后原聊天自动接回的记录。v0.1.6-alpha 已用历史回执和测试用例核验，尚未取得同一版本完整的五小时自然恢复回执。一次周额度提前重置后，两条中断的聊天都在原定复查时间前由用户手动接回。回执能证明原聊天启动了新回合，不能保证任务最终完成。

## Windows integration and privacy / Windows 集成与隐私

`Install.cmd` registers a per-user Task Scheduler task and creates a desktop shortcut. The task listens for Codex startup and checks once a minute whether the worker needs restarting. This check does not poll your allowance. The worker reads local session events and uses the installed Codex client. Codex may contact its service. There is no separate telemetry service.

Run `Uninstall.cmd` to remove this installation's task and shortcut. The extracted program and private state stay on disk. To move the program, extract the complete package into the new location and run its installer again under the same Windows user.

安装程序为当前 Windows 用户注册一个计划任务和桌面快捷方式。Codex 启动时会触发后台，每分钟另有一次进程补位检查。补位检查不查询额度。程序读取本机聊天事件，通过已安装的 Codex 客户端核实状态。客户端可能联网，工具没有独立遥测服务。迁移时请把完整程序放到新目录，再用同一 Windows 用户运行安装入口。

| Local data / 本地数据 | Default / 默认位置 |
| --- | --- |
| Codex home / Codex 数据目录 | `CODEX_HOME` or `%USERPROFILE%\.codex` |
| Installation record / 安装记录 | `%LOCALAPPDATA%\CodexQuotaResume\install.json` |
| Private state / 私有状态 | `%LOCALAPPDATA%\CodexQuotaResume\state` |

Keep the database, logs, session files and receipts private. They can contain paths, chat IDs, account fingerprints and recovery messages. Please redact them before reporting an issue.

数据库、日志、会话文件和回执可能包含本机路径、聊天编号、账号识别信息和恢复消息。反馈问题前请先脱敏，勿上传原始记录。

<details>
<summary>Advanced settings, receipts and experimental pairing / 高级设置、回执和实验性双登录</summary>

Run these commands from the extracted folder. With custom paths, place `--home` and `--state` before the subcommand. Setup accepts `-CodexHomePath`, `-StateDir` and `-PythonPath`.

在解压目录中执行下列命令。自定义路径时，在子命令前传入 `--home` 和 `--state`。安装时可以指定 `-CodexHomePath`、`-StateDir`、`-PythonPath`。

```powershell
.\Setup.ps1 -Mode Status
python -B .\app\quota_switch.py status
python -B .\app\quota_switch.py verify-next --notify
```

**Receipts** The last command enables local Windows notifications. Ordinary and cross-login recoveries each get a first-success receipt per runtime build. Verification requires automatic registration, confirmed allowance, one matching recovery input immediately after the failure and no queued duplicate. Manual backfills and older builds do not qualify.

**回执**  最后一条命令开启本机 Windows 提醒。普通续跑和跨账号续跑分别保存当前运行版本的首份成功回执。核验要求自动登记、原登录额度恢复、紧接失败回合的唯一恢复输入和队列无重复。手动补接和旧版本的登记不计入。可用 `--note` 添加本地提醒，`--discussion` 指定确认后打开的本机聊天。`--different-account` 和 `--cross-login` 可缩小核验范围。

**Experimental pairing is off by default.** Only use it for two personal ChatGPT logins you control in the same workspace, with file-backed Codex login storage. Run the first command once under each login. Run the second command only to revoke the pairing and cancel unsent shared recoveries.

**双登录默认关闭，属于实验功能。** 仅用于本人控制、处于同一工作区且使用本机文件登录存储的两个 ChatGPT 登录。分别登录后各执行一次第一条命令。第二条命令用于撤销配对并取消此模式尚未提交的待办。

```powershell
python -B .\app\quota_switch.py pair-local --approve-current
python -B .\app\quota_switch.py pair-local --clear
```

The watcher checks login file metadata and asks Codex to identify the active login. It needs evidence that one login covered the whole interrupted turn. Ambiguous turns are left for manual handling. A cross-login recovery was observed across an upgrade, with full verification on one build still pending.

后台观察登录文件属性，并通过 Codex 核实当前登录。需要同一登录覆盖整个中断回合，证据不足时留给用户处理。跨登录续跑曾在一次升级前后成功接回，仍缺少同一版本的完整实测。

A specific delegated text input can be authorized with `approve-handoff --thread <UUID> --input-sha256 <SHA-256>`. This exception covers one matching turn started within ten minutes. It does not authorize arbitrary delegated tasks.

针对明确授权的一条转交消息，可用 `approve-handoff` 指定目标聊天和完整纯文本的 SHA-256。仅匹配十分钟内启动的一轮，不会普遍开启转交任务的续跑。

</details>

## Tests and build / 测试与打包

```powershell
python -B -m unittest discover -s tests -v
python -B .\build_release.py --output .\dist
```

The unit tests use synthetic chats. The builder packages an explicit file list and writes a SHA-256 sidecar. With Codex open, `.\tests\windows_lifecycle.ps1` tests a separate temporary installation, including relocation and uninstall. It creates and removes a temporary Windows task and shortcut.

单元测试使用合成聊天。构建器按文件清单打包，另生成 SHA-256 校验文件。打开 Codex 后可运行 `.\tests\windows_lifecycle.ps1` 验证临时安装、迁移和卸载。此测试会创建并清理独立的 Windows 计划任务和快捷方式。

## Acknowledgements / 设计参考

[CodexBar](https://github.com/steipete/CodexBar/blob/main/docs/codex.md) informed the approach to local usage data. [Alertmanager](https://prometheus.io/docs/alerting/latest/alertmanager/) inspired duplicate suppression. [Codex Auto Resume](https://github.com/progressrdx/codex-auto-resume) and [Codex Auto Resume for Windows](https://github.com/songyb111-gachon/codex-auto-resume-windows) informed the authorization and installation workflows.

Independent community project. Unaffiliated with OpenAI. / 本项目由社区独立开发，与 OpenAI 无隶属关系。
