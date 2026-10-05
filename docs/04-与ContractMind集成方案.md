# 04 · 与 ContractMind 集成方案

> 版本 v0.1 · 前提：**ContractMind 目录只读**（不得修改、添加、删除任何文件）
> 本文所有接口事实来自其代码与 `docs/verification/openapi.json` 快照的交叉核对。

---

## 1. 集成原则

1. **只走公开 HTTP API**：不做进程注入、不读它的数据库、不改它的代码与配置。
2. **服务由你启动**：本项目不负责启动/停止 ContractMind（启动会写 `logs/`、`storage/`、数据库，违反只读约束）。
3. **登录用现有账号体系**：它没有机器认证（全仓只有 `HTTPBearer` JWT），所以用账号登录拿 Token。
4. **阶段一零改动即可闭环**：下文 §3 的映射表证明——"拉规则、归档合同、上报决策"三件事用它**现有 53 条接口**就能完成。
5. **深度集成必须先获得你的授权**（§6），且只做"新增"，不改既有 `/api/v1` 行为（遵循其 `AGENTS.md`）。

---

## 2. 集成边界一览

| 事项 | 阶段一（零改动） | 阶段二（需授权） |
|---|---|---|
| 拉取风险规则 / 标准条款 | ✅ `GET /api/v1/risk-rules`、`/standard-clauses` | 增量同步（`updated_at` 游标） |
| 合同归档 + 完整审核 | ✅ `POST /contracts/upload` → `POST /contracts/{id}/review` → 轮询 | 直接创建"屏幕会话"型记录，免上传中间文件 |
| 屏幕命中 → 远端风险 | ⚠️ 间接：远端自己算一遍，再按证据文本匹配 | ✅ 直接写入 `RiskFinding`（`source="SCREEN"`）或新表 |
| 接受/拒绝回传 | ✅ `POST /risks/{risk_id}/feedback` | 保留（复用反馈通道即可） |
| 修订建议 | ✅ `POST /chat/sessions/{sid}/messages`（返回 `revision`） | 批量修订接口 |
| 报告 | ✅ `GET /contracts/{id}/report/html|pdf` | 无需改 |
| 模型与系统状态 | ✅ `GET /system/status`、`/llm/status` | 无需改 |
| CORS 配置 | 无需改（Python 侧直连，无浏览器跨域概念） | 若设置面板直连则需登记 origin |

---

## 3. 阶段一：零改动集成映射表

**基址** `http://<host>:8000/api/v1`（本机默认 `127.0.0.1:8000`），除 `/health` 外全部需要 `Authorization: Bearer <token>`。

### 3.1 档位一：规则与能力同步（拉取，只读）

| 本地需求 | 远端接口 | 关键字段 / 注意 |
|---|---|---|
| 风险规则库 | `GET /risk-rules?q=&category=&enabled=true` | `code, name, category, description, default_level, keywords[], regex_pattern, condition_description, suggestion_template, applicable_contract_types[], enabled`；单次上限 1000 条 |
| 企业标准条款 | `GET /standard-clauses?...` | `code, name, contract_type, clause_category, standard_text, description, keywords[], required, risk_level_if_missing, enabled` |
| 模型 / OCR / 视觉状态 | `GET /system/status` | 用于设置面板显示"当前 Provider / 是否 Mock / 是否降级" |
| 模型连通性 | `GET /llm/status`；`POST /llm/test`（**ADMIN**，可能产生真实费用） | 测试按钮要二次确认 |
| 服务健康 | `GET /health`（**无认证**，实际路径含 `/api/v1`） | 其 `docs/API.md:15` 写成 `/health`，以实际为准 |

> 拉取后的 `rules_version = sha256(规则集合规范化 JSON)`，写入本地缓存；规则一变，本地分析缓存自动失效（但不影响用户已有的接受/拒绝记录）。

### 3.2 档位二：结果上报（推送）

| 本地事件 | 远端接口 | 映射 |
|---|---|---|
| 上传合同归档 | `POST /contracts/upload`（multipart，字段名 `file`；多图用 `files`，会按顺序合成 PDF） | 返回 201 + 合同对象 |
| 触发完整审核 | `POST /contracts/{id}/review`（同路径 `/re-review` 递增版本） | 202；队列 ≥20 时返回 429 `QUEUE_FULL`，同合同重复提交 409 `REVIEW_RUNNING` |
| 轮询进度 | `GET /contracts/{id}/review-status` | `status/stage/progress/stage_description`；11 个阶段：PARSE→OCR→VISUAL_ANALYSIS→CLASSIFICATION→ELEMENT_EXTRACTION→CLAUSE_SPLITTING→RISK_ANALYSIS→CLAUSE_COMPARISON→MISSING_CLAUSE→SUMMARY→REPORT |
| 取远端风险 | `GET /contracts/{id}/risks?version=` | 字段与我们本地 `hits` 高度同构（`risk_type/risk_name/risk_level/evidence/page_number/bbox/clause_number/reason/potential_impact/suggestion/suggested_clause/confidence/source`） |
| 取其他结果 | `GET /contracts/{id}/clauses｜elements｜pages｜visual-findings｜clause-comparisons｜missing-clauses` | 默认当前版本，可 `?version=` 指定历史 |
| **接受/拒绝回传** | `POST /risks/{risk_id}/feedback` | 请求体：`is_correct`（bool）、`corrected_risk_level`、`corrected_risk_type`、`corrected_suggestion`、`comment`；同一 `(risk_id, user_id)` 为 **upsert**，不会重复堆积 |
| 修订建议（可选，云端算） | `POST /contracts/{id}/chat/sessions` → `POST /chat/sessions/{sid}/messages` | 返回 `answer + citations + revision{original_clause, suggested_clause, changes, reason, risk_reduction}`；其内部会校验 `revision.original_clause` 必须来自检索条款，否则返回 409 `LLM_EVIDENCE_INVALID` |
| 报告 | `GET /contracts/{id}/report/html`、`/report/pdf` | HTML 带 CSP `default-src 'none'`；PDF 失败时仍返回 HTML |

**"接受/拒绝"的语义映射**（重要）：
ContractMind 的 `feedback.is_correct` 语义是"系统判断是否正确"。我们的语义是"用户是否采纳修订"。映射规则：

| 本地动作 | 远端 `is_correct` | 附带字段 |
|---|---|---|
| 接受修订 | `true` | `corrected_suggestion = suggested_clause`（采纳的文本） |
| 拒绝，且认为风险判断错误 | `false` | `corrected_risk_level` / `corrected_risk_type`（若用户给了修正）、`comment` |
| 拒绝，但承认有风险、只是不改 | `true` | `comment = "已确认风险，暂不修订"` |

### 3.3 档位三：合同归档（推送）

- **上传什么**：优先上传"屏幕会话对应的原始文件"（若已定位到本地文件且你同意上传）；否则上传由本地渲染的"屏幕采集全文"（DOCX 或 PDF）。
- **不重复上传**：以 `sha256(文件内容)` 为幂等键；本地 `documents.remote_contract_id` 缓存已上传的合同 ID，二次同步直接复用。
- **版本策略**：修订稿作为**新上传**处理（新合同），或对同一合同调用 `/re-review` 递增版本——默认选后者（保留版本谱系）。

---

## 4. 一键同步的语义与执行流程

**开关语义**（用户可见）：

| 开关状态 | 行为 |
|---|---|
| **关闭**（默认） | 零外发：不登录、不拉规则、不上传、不回传。规则使用本地内置快照（首次启动时打包一份基线，或纯手工配置） |
| **打开** | 按三个子开关执行；每次同步前在设置面板显示"本次将发送：合同 1 份 / 决策 3 条"，可预览与取消 |
| **暂停** | 保留已排队项，不发起新请求 |

```text
sync_all():
  if not enabled or paused: return
  if pull_rules:   GET /health → POST /auth/login(若无有效 token) → GET /risk-rules, /standard-clauses, /system/status
                   → 计算 rules_version，写本地缓存
  if archive:      for each 未归档的本地会话:
                     key = sha256(文件)
                     if documents.remote_contract_id: reuse
                     else: POST /contracts/upload → 记 contract_id
                     POST /contracts/{id}/review
                     poll GET /review-status（退避 2s→5s→10s，上限 10min）
                     GET /contracts/{id}/risks → 与本地 hits 匹配
  if report_results: for each 未同步的 decision:
                     POST /risks/{remote_risk_id}/feedback
                     mark synced（幂等键 = doc_sha256 + hit_text_hash + decision + remote_risk_id）
```

**命中匹配口径**（本地 hit ↔ 远端 risk）：沿用 ContractMind 自己的判重思路——`risk_type` 相同，且（证据相似度 ≥0.68 或 条款号相同）；多条候选时取相似度最高者，匹配不上则只做本地记录并在同步日志中标记"未匹配"（**不伪造对应关系**）。

**网络与鉴权细节**：

- Token 有效期默认 480 分钟（`ACCESS_TOKEN_EXPIRE_MINUTES`），过期后自动重新登录；`logout` 会撤销 jti，本项目不主动调用 logout（避免影响你在网页端的会话）。
- 登录失败 60 秒内 ≥12 次会返回 429（登录限流），同步线程必须退避，不要暴力重试。
- **所有 ContractMind 请求由 Python 侧（httpx）发起**：这样不涉及 CORS（CORS 只约束浏览器）。设置面板（WebView2）只与本机服务通信，不直连 ContractMind——因此**阶段一完全不需要改它的 `CORS_ORIGINS`**。
- 它的 `/api/*` 全部带 `Cache-Control: no-store`，所以不要在 HTTP 层做缓存，缓存一律落在本地 SQLite。

---

## 5. 幂等、失败与一致性

| 场景 | 处理 |
|---|---|
| 断网 | 写入 `sync_queue`（持久化），指数退避重试（最长 30 min 一次），恢复后自动补传 |
| 重复同步 | 三级幂等键：文件 `sha256`、命中 `text_hash`、决策唯一 ID；上传前先查本地 `remote_contract_id` |
| 远端合同被删除 | 本地解除关联并标记"远端已删除"，**不自动重传**（避免"复活"语义） |
| 远端重审导致版本变化 | 固定按"同步时的当前版本"匹配；版本号写入本地记录，便于追溯 |
| 队列满（429 QUEUE_FULL） | 延迟重试，并在设置面板显示"远端队列繁忙" |
| 同合同重复提交（409 REVIEW_RUNNING） | 视为"已在审核中"，改为轮询既有任务，不重复触发 |
| 规则版本变化 | 本地分析缓存失效并重新预热；用户已做的接受/拒绝**不重置** |
| 部分失败 | 逐项记录成功/失败，同步日志可导出；**不允许把部分成功显示为全部成功** |

---

## 6. 阶段二：深度集成（**需你明确授权**后才能做）

> **决策状态（D3）**：你已明确**暂不授权修改 ContractMind**，并要求在任务结束后统一列出需要改动的内容。因此本节内容**暂不执行**，全部登记在 **`docs/06-ContractMind改动需求清单.md`**，等你在任务结束后评估。

若阶段一暴露瓶颈（例如：希望屏幕命中直接出现在 ContractMind 工作台、希望桌面会话有独立列表、希望减少中间文件上传），再按以下最小改动方案执行——**只新增，不改既有行为**：

| 变更 | 位置 | 说明 |
|---|---|---|
| 新表 | `backend/app/models/entities.py` + `models/__init__.py` 导出 | `desktop_sessions`、`desktop_hits`、`desktop_revisions`、`desktop_sync_state`；若希望复用其工作台展示，则改为复用 `RiskFinding` 并加 `source="SCREEN"` |
| 新 schema | `backend/app/schemas/domain.py` | 沿用其 `extra="forbid"` 风格 |
| 新接口 | `backend/app/api/desktop.py` + `main.py:131-140` 路由注册 | `POST /desktop/sessions`、`POST /desktop/hits`、`GET /desktop/hits`、`POST /desktop/sync`、`GET /desktop/policies` |
| 新存储目录 | `backend/app/core/config.py` 的 `prepare_dirs` 元组 | 如需保存屏幕证据图，沿用 `safe_resource` + `is_relative_to` 的下载鉴权模式 |
| 迁移 | `backend/alembic/versions/<12位hex>_<snake_case>.py` | 不用 `create_all`；`upgrade head` 执行 |
| 鉴权 | `backend/app/api/dependencies.py` | 可选：新增"设备级 Token"依赖，减少用 ADMIN 账号的风险 |
| 新结果路由 | `backend/app/repositories/contracts.py` 的 `RESULT_MODELS` | 加 key 后 `/contracts/{id}/<path>` 会自动注册 |

**执行前提**：你会明确说"可以改 ContractMind"；届时我会先给出精确的 diff 预览与回滚方案（`git` 分支 + 迁移 `downgrade`），再动手。

---

## 7. 自检清单（证明"零改动"）

| 检查 | 方法 | 通过标准 |
|---|---|---|
| 目录未被写入 | 同步前后扫描 `<ContractMind 安装目录>` 全部文件的路径+mtime+大小（含 `.venv`、`__pycache__`、`logs`、`storage`） | 无任何差异 |
| 未 import 其代码 | 代码审查 + `sys.modules` 快照 | 若 import，必须 `sys.dont_write_bytecode=True` 且 `PYTHONPYCACHEPREFIX` 指向本项目 |
| 未启动其服务 | 端口 8000/5173 监听状态由你控制 | 本项目不执行任何启动脚本 |
| 关闭同步时零外发 | Wireshark / 本机防火墙日志 / httpx 日志 | 除模型服务（若为云端）外无出站 |
| 只用现有接口 | 比对 `docs/verification/openapi.json` | 请求路径与字段均在快照内 |
| 幂等 | 连续同步 3 次 | 远端记录数不变、无重复 feedback |
