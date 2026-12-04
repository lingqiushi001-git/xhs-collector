# 变更日志

本文档记录各版本的主要变更，采用 Keep a Changelog 格式。

## [0.1.4] - 2026-12-04

### 新增

- `doctor` 报告 `metrics.capabilities`、`metrics.llm` 布尔配置状态与 `metrics.local.output_directory_writable`。
- 新增 `CHANGELOG.md` 及版本守护测试，持续集成（CI）增加 `python -m compileall -q src tests`。

## [0.1.3] - 2026-12-04

### 新增

- 新增 `__version__`、`--version` 与 `--json --version`。
- `--json <子命令> --help` 精准返回对应子命令的帮助，并区分选项值与子命令名。
- `init` 返回 `output_configured` 与 `usable`。
- `README.md` 新增「排障」小节与 `stop_reason` 表，同步更新 `SKILL.md`，并添加文档关键词与三方版本一致性测试。

### 变更

- Windows JavaScript 测试超时放宽至 20 秒。

## [0.1.2] - 2026-12-03

### 新增

- 新增脱敏 `--debug` / `XHS_DEBUG`，同步更新 `SKILL.md` 并新增退出码一致性测试。

### 变更

- CI 增加超时、去重与 `wheel` 打包隔离安装校验。

### 修复

- `doctor` 在私有目录不可达时返回 `PRIVATE_DIRECTORY_UNAVAILABLE`，并统一 `_doctor_metrics()` 异常兜底输出结构。
- 支持 `--json=` 前缀的错误输出。

## [0.1.1] - 2026-12-03

### 新增

- 增加 GitHub Actions 双平台 CI 与 `python -m xhs_collector` 入口。

### 变更

- 放宽开发依赖至 `pytest>=8`。

### 修复

- 修复 Windows 缺少家目录环境变量时提前求值 `Path.home()` 的问题。
- 修复分发尾项被 `adopt` 跳过的问题。

## [0.1.0] - 2026-12-03

### 新增

- 首个公开版本。支持 Windows / macOS 本地优先收藏同步、双通道提取与纯 Python 总结器、质量门禁、原子发布 Markdown / XLSX 七列台账、多 `--profile` 冲突保护、换机时通过 `repair --what reconcile` 接管产物，以及标准 Antigravity Plugin 封装。
