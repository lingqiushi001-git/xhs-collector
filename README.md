# xhs-collector

在 macOS 或 Windows 上同步小红书收藏，生成视频逐字稿、图文原文与核心总结，并维护 Markdown 和 XLSX 台账。Python 3.9 或更新版本，使用 Edge、Chrome 或 Chromium。

## 安装

可编辑安装需要支持 PEP 660 的 pip。旧版自带 pip 可在虚拟环境中先用 `python -m pip install --upgrade pip` 升级。

macOS

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/xhs-collector --json doctor
```

Windows PowerShell

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\xhs-collector.exe --json doctor
```

激活虚拟环境后，也可以用 `python -m xhs_collector` 代替 `xhs-collector`，例如 `python -m xhs_collector --json doctor`。

用 `xhs-collector --version` 查看版本，或用 `xhs-collector --json --version` 从 `metrics.version` 读取版本。

各版本更新见 [变更日志](CHANGELOG.md)。

## 首次运行

配置独立的产物目录。环境变量 `XHS_OUTPUT_DIR` 可指向用户选择的目录。生产运行时建议将产物放在源代码目录之外，并为每个账号使用独立的 `--profile` 和产物目录。以下命令假设虚拟环境已激活。

```sh
xhs-collector init --profile default
xhs-collector --json auth login --profile default
xhs-collector --json auth status --profile default
xhs-collector --json run daily --profile default
xhs-collector --json report --profile default
```

`init` 返回 `metrics.output_configured` 和 `metrics.usable`。尚未设置 `output_dir` 时，初始化仍成功，两项均为 `false`。配置产物目录后执行 `init`，两项均为 `true`。

`auth login` 打开专属浏览器窗口，等待用户扫码，然后在本机绑定账号。状态查询默认离线，`auth status --verify` 可主动重新验证。同步通过专属浏览器操作收藏页，只消费收藏分页和当前账号的响应。它在历史存在但捕获为空、全量少于历史有效条目的 95%、分页异常或账号不匹配时拦截发布。增量模式在连续三页均为已知条目时提前结束。建议定期使用 `--mode full` 检查缺失条目。

## 配置与状态

配置优先级为 CLI 参数、`XHS_*` 环境变量、配置文件、默认值。初始化会创建配置占位文件。默认私有目录位于 Windows 本地应用数据目录或 macOS 的 Application Support。可通过 `XHS_HOME` 使用另一处本机目录。配置文件相对于该目录位于 `profiles/<profile>/config.yaml`，也可用 `--config` 指定文件。产物目录与私有目录必须分开。

模板和字段说明见 [配置示例](config/example.config.yaml) 和 [JSON Schema](config/config.schema.json)。配置支持模板所示的分层 YAML 键值、行内列表或等价 JSON。常用环境变量包括 `XHS_OUTPUT_DIR`、`XHS_PROFILE`、`XHS_LAYOUT`、`XHS_BROWSER_CHANNEL`、`XHS_BROWSER_EXECUTABLE`、`XHS_SYNC_DEFAULT_MODE`。其他字段使用 `XHS_<章节>_<字段>`。浏览器自动探测 Edge、Chrome 和 Chromium，可以显式指定可执行文件。诊断检查凭据环境变量是否存在，远端状态标记为未验证。

`standard` 布局使用 `videos/`、`images/`、`ledger.md`、`ledger.xlsx`。`custom` 需要提供四项映射，统一使用以产物目录为根、用斜杠分隔的相对路径。首次发布会记录产物目录和台账映射。普通发布遇到未接管台账、人工修改或云盘冲突副本会中止。已有产物可先预演对账，再按需接管。

Markdown 和 XLSX 使用同一份七列表格数据。XLSX 由 Python 标准库 `zipfile` 生成。每个文件通过同目录临时文件原子替换，若中途失败，下次写入命令会先续发已记录的版本。可通过 `report --run-id <run_id>` 查询本机运行记录。候选快照、账号绑定和待发布清单保留在本机私有状态目录。若云盘文件处于占位状态，先通过系统界面将文件保留在本机。

单独运行 `sync` 时，如果续发了中断的发布，本次运行会返回 `resumed_publication: true` 后退出，不抓取新分页。`run daily` 会先完成续发，再继续同步和分发。

## 分发与总结

```sh
xhs-collector --json dispatch --max-notes 12 --max-calls 18
xhs-collector --json run daily --max-notes 12 --max-calls 18
xhs-collector --json report --run-id <run_id>
```

`run daily` 在同一个专属浏览器会话内先同步收藏，再分发待处理笔记。同步安全闸或账号校验拦截时，结果会记录两阶段各自的状态。单独运行 `dispatch` 时，已有合格原文的任务可直接补总结。

`--max-notes` 限制处理笔记数，`--max-calls` 限制本轮分发的实际点点和模型请求数。点点日额度由 `dispatch.daily_call_cap` 控制，按 `runtime.timezone` 换日，由分发与逐字稿修复共享。明确未发送的请求释放预留，发送结果不明的请求保守计入额度。触发冷却或用完日额度时返回 `20 QUOTA_OR_RATELIMIT`，并提供 `retry_at`。默认每批优先处理视频，并给图文预留名额。

点点负责视频逐字稿与图文原文。图文原文先落盘，模型失败时可从本地 Markdown 补总结。总结器通过 Python 标准库调用 OpenAI 兼容接口。配置以下环境变量，或在 `llm` 配置节设置接口、模型和凭据变量名。

| 环境变量 | 用途 |
| --- | --- |
| `XHS_LLM_BASE_URL` | OpenAI 兼容接口地址，例如 `https://example.invalid/v1` |
| `XHS_LLM_MODEL` | 服务端模型标识 |
| `XHS_LLM_API_KEY` | 运行时凭据，也可使用同名系统凭据条目 |

`XHS_LLM_API_KEY_ENV` 可指定另一凭据变量名或系统凭据条目名。用 `XHS_CAPABILITIES_SUMMARY=disabled` 停用总结，提取到的原文仍可保存。图文与视频的点点能力可通过 `XHS_CAPABILITIES_IMAGE_EXTRACT` 和 `XHS_CAPABILITIES_VIDEO_TRANSCRIPT` 独立设为 `disabled`。`capabilities.video_transcript` 的 `local_asr` 是 P4 预留选项，尚未启用，目前请使用 `dd` 或 `disabled`。运行只需要 Python 和已配置的浏览器。

## 修复和换机接管

```sh
xhs-collector --json repair --what reconcile
xhs-collector --json repair --what reconcile --apply
xhs-collector --json repair --what summary --note-id <note_id> --apply
```

`repair` 默认只读预演，可显式传 `--dry-run`。需要写入时传 `--apply`。换机时先 `init`、配置原产物布局并预演 `reconcile`，确认补链统计后应用，再按需绑定浏览器账号。

| `--what` | 用途 |
| --- | --- |
| `reconcile` | 从现有七列台账和磁盘稿件重建本机状态，补齐可定位的文档路径，保留存量稿件内容 |
| `normalize` | 清理历史稿件残留、规范链接和总结标题，重新校验质量 |
| `summary` | 使用本地合格原文补总结 |
| `transcript` | 重试点点提取，支持用 `--note-id` 指定目标 |
| `meta` | 从本地资产目录挂接缺失的封面 |

`reconcile`、`normalize`、`summary` 和 `meta` 均可关闭浏览器执行，修复预演不访问远端。已有台账由 `reconcile` 接管后纳入原子发布。新生成稿件使用规范链接，台账文档路径用斜杠分隔。

## 定时宿主

- Windows 使用任务计划程序，选择能够访问专属浏览器目录的用户会话。
- macOS 使用 `launchd` 用户代理，配置同一虚拟环境的入口与运行环境。
- 任务命令使用 `xhs-collector --json run daily`。模型凭据通过宿主环境或系统凭据提供。

JSON 模式的标准输出为单个版本化对象，日志走标准错误。退出码与自动化用法见 [Skill 入口](skills/xhs-collector/SKILL.md)。

## 排障

`doctor` 通过 `metrics.capabilities` 报告实际生效的能力开关，通过 `metrics.llm` 下的布尔值报告模型端点和模型名是否已配置，并通过 `metrics.local.output_directory_writable` 提示产物目录是否可写。在 Windows 下，`os.access` 的结果仅作为访问控制列表（ACL）权限的轻量提示。

遇到 `53 PROVIDER_ERROR` 且 `stop_reason` 为 `UNEXPECTED_OPERATION_FAILURE` 时，可加 `--debug` 或设置 `XHS_DEBUG=1` 重试。异常堆栈经 `redact()` 脱敏，凭据和私有目录等敏感值用 `[已隐去]` 遮蔽，输出到标准错误（`stderr`）。`--json` 模式的标准输出（`stdout`）仍为单行 JSON。

| `stop_reason` | 含义与处理 |
| --- | --- |
| `PRIVATE_DIRECTORY_UNAVAILABLE` | 私有目录或其上级目录不可达，检查 `XHS_HOME` 指向的路径及其访问权限。 |
| `OUTPUT_DIRECTORY_REQUIRED` | 尚未设置 `output_dir`，请配置产物目录。 |
| `UNEXPECTED_OPERATION_FAILURE` | 发生未处理异常，加 `--debug` 查看 `stderr` 中的脱敏堆栈。 |
