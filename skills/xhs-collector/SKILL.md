---
name: xhs-collector
description: 同步小红书收藏，分发视频逐字稿与图文总结，诊断产物目录冲突、查询状态并预演或应用台账修复。
---

# 收藏同步与分发

用 `xhs-collector --json <命令>` 或 `python -m xhs_collector --json <命令>` 获取单个版本化 JSON 对象。未安装时可用 `PYTHONPATH="<plugin_dir>/src" python -m xhs_collector --json <命令>`。通过 `stages`、`stop_reason` 和 `retry_at` 判断后续操作。

用 `xhs-collector --json --version` 查询 `metrics.version`。

- `doctor` 只读检查本地配置、浏览器、凭据变量及产物目录归属。通过 `metrics.capabilities`、`metrics.llm` 与 `metrics.local.output_directory_writable` 分别检查能力开关、模型端点配置与产物目录可写性。`metrics.local.output_owner_conflict` 为 `true` 时返回 `50 CONFIG_INVALID`，`stop_reason` 为 `OUTPUT_DIR_OWNED_BY_OTHER_PROFILE`。
- `init` 初始化 profile，并返回 `metrics.output_configured` 和 `metrics.usable`。尚未设置 `output_dir` 时，初始化仍成功，两项均为 `false`。`auth login` 人工扫码绑定，`auth status` 查询绑定。
- `sync --mode incremental|full` 同步收藏，`run daily` 在同一浏览器会话内同步和分发。
  独立 `sync` 检测到中断发布时，完成续发后返回 `resumed_publication: true` 并直接退出，本次不抓新页。`run daily` 会先续发，再继续同步与分发。
- `dispatch [--max-notes N] [--max-calls N]` 分发待处理稿件。前者限制笔记数，后者限制本轮点点和模型请求数。
- `report [--run-id ID]` 只读查询积压、质量、点点预算和运行记录。
- `repair --what reconcile|normalize|summary|transcript|meta [--note-id ID] [--dry-run|--apply]` 分别执行对账、清洗、补总结、重试提取或挂封面。默认只读预演，显式 `--apply` 才写入。

同一 `XHS_HOME` 下，不同 `--profile` 的产物目录必须互不重叠。新设备使用自己的私有目录，将 `output_dir` 指向已有产物，依次执行 `init`、`repair --what reconcile --dry-run` 和 `repair --what reconcile --apply`，从原台账与稿件恢复本机状态。

纯 Python 总结器读取 `XHS_LLM_BASE_URL`、`XHS_LLM_MODEL` 和 `XHS_LLM_API_KEY`。密钥可由系统凭据提供。已有合格原文时，用 `repair --what summary --apply` 从本地补总结。

`capabilities.video_transcript` 的 `local_asr` 为 P4 预留，当前使用 `dd` 或 `disabled`。

排障时，遇到 `53 PROVIDER_ERROR`（`UNEXPECTED_OPERATION_FAILURE`）或 `PRIVATE_DIRECTORY_UNAVAILABLE`，可用 `--debug` 或 `XHS_DEBUG=1` 重跑，`stdout` 仍为单行 JSON。未处理异常的脱敏堆栈写入 `stderr`。若返回 `PRIVATE_DIRECTORY_UNAVAILABLE`，检查 `XHS_HOME` 对应的私有目录、上级路径及访问权限。

退出码为 `0` 成功、`10` 需登录、`11` 浏览器不可用、`12` 锁占用、`20` 限额或限流、`30` 安全闸拦截、`40` 部分成功、`50` 配置错误、`51` 状态损坏、`52` 写入失败、`53` 数据来源错误。收到冷却或日额度的 `20` 时按 `retry_at` 安排重试。
