# 安全与脱敏说明（Security & Desensitization Guide）

本仓库为 **ContractSentinel（合同哨兵）** 桌面端悬浮审核组件的公开源码归档版本。在整理历史快照与开源发布前，已执行以下清理与脱敏：

1. **排除本机运行数据与大文件**：已忽略 `.venv/`、`logs/`、演示视频（`演示视频/`）、临时探测脚本（`probes/_*.py`）、本地 SQLite 数据库（`decisions.db`、`doc_library.db` 等）及 DPAPI 加密登录凭证（`storage/contractmind_session.bin`）。
2. **仅保留只读基线行为快照**：`storage/` 中仅保留 `rules_snapshot.json`、`contractmind_taxonomy.json`、`contractmind_standards.json` 与脱敏后的 `settings.json`（已清空 `contractmind_root` 本机路径）。
3. **路径与密钥脱敏**：所有文档与快照元数据中的模型网关域名、本机绝对路径与用户名已替换为 `https://local-llm.example/v1`、`<ContractMind_DIR>`、`<PROJECT_ROOT>`、`<USER_HOME>` 等占位符；仓库不含任何 API Key 或口令。

## 快速运行

1. 运行 `首次安装.bat` 创建 `.venv` 并安装依赖。
2. 如需连接后端，先启动主项目 **ContractMind** 后端，并在设置面板使用本地账号登录（或运行 `配置ContractMind路径.bat`）。