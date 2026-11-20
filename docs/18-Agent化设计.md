# 18 · Agent 化设计（共享大脑 + 双端同步 + 二档半自主 + Skill 系统）

> 2026-11-10。用户四项决策：① 大脑与 ContractMind 共用（CM 上用什么模型就用什么；后续可能换 qwen3.8-27B / qwen3.5-9B / qwen3.5-4B / DeepSeek v4.1 API，**绝不写死**）；② 二档半自主（高置信自动、低置信问）；③ 能动写侧（自动归档/自动回传）；④ 直接上全量，设置里可加 Skill（如 GitHub 上的法律文书 skill）。

## 一、总体架构

```
屏幕 → 抓取(400ms) → ChangeTracker(变化+停顿) → OCR(本地)
                                              ↓
        AgentLoop（worker 线程，状态机，见 §5）
        ├─ 大脑 brain：与 CM 共用（动态解析，见 §2）
        ├─ 策略 policy：二档置信度分流（见 §4）
        ├─ 技能 skills：SKILL.md 标准格式注入（见 §6）
        ├─ 记忆：decisions.db（既有）+ agent_log（新增）
        └─ 同步：ContractMindSync（既有 10 端点，见 §3）
                  ↓
   岛（状态色/呼吸）   面板（agent 卡+活动流）   CM（双端一致）
```

原则：
- 不新建窗口、不新增分布式服务（CM AGENTS.md 约定）；agent 全部在组件进程内
- 大脑不可用时降级为纯规则（既有路径），**降级必须可见**
- 所有自动动作可撤销（既有 10 秒撤销窗 + decisions.db 留痕）

## 二、共享大脑（动态模型解析，绝不写死）

解析优先级（TTL 缓存 5 分钟，设置变更/CM 状态变化时刷新）：

| 优先级 | 条件 | 来源 |
|---|---|---|
| 1 | CM 运行中 | `GET /api/v1/llm/status`（实读确认：返回 provider / model / capabilities / mock）+ 读 CM 的 .env 取对应 provider 的 base_url / api_key（qwen→QWEN_BASE_URL/QWEN_API_KEY，local→LOCAL_LLM_*） |
| 2 | CM 未运行 | 直接读 CM 的 .env（paths.py 自动发现 CM 目录，本机 <ContractMind_DIR>） |
| 3 | 兜底 | 组件自身设置 vlm_base_url / vlm_model / api_key |

- 客户端复用既有 `VlmClient`（OpenAI 兼容 `POST {base}/chat/completions`）；只换 model 字符串 + base_url + key。CM 换模型时 agent 自动跟随，组件零改动
- 视觉能力：`capabilities.supports_vision=true` → 可发候选段落裁图；false（现状 qwen3.8-flash 纯文本）→ 纯文本（OCR 文本 + 规则 + 技能指令）
- 密钥不落明文：沿用 credential_store 的 DPAPI 模式
- 面板「合同大脑」卡显示：`共享大脑：qwen3.8-flash（与 ContractMind 同一模型）`

## 三、双端同步（Sentinel ↔ CM）

零新增 CM 接口起步（不破坏既有 /api/v1，CM AGENTS.md 约定）：

| 方向 | 用途 | 既有端点 |
|---|---|---|
| Sentinel→CM | 风险反馈（agent 自动回传与用户回传同一通道） | `POST /risks/{id}/feedback`（send_risk_feedback） |
| Sentinel→CM | 归档+触发评审（agent 自动归档） | `POST /contracts/upload` + `POST /contracts/{id}/review`（archive_contract） |
| Sentinel→CM | 对账：本地 findings vs CM 风险清单 | `GET /contracts/{id}/risks` + `missing-clauses`（reconcile） |
| CM→Sentinel | 规则/分类学/标准条款快照 | pull_rules / sync_taxonomy / sync_standards |
| CM→Sentinel | 认合同（屏幕文本→CM 合同库） | match_contract_by_text |
| CM→Sentinel | 问脑（二次意见 / 要条款） | ask_about_risk / ask_for_clause（CM chat session） |

一致性保证：agent 每自动接受一条本地 finding → 立即 feedback 到 CM → 两端风险状态永远一致；CM 停服时 agent 用本地快照（既有降级），恢复后按 decisions.db 的 synced 标记补同步未同步决策。

可选（Phase 3，纯增量）：CM 加 `GET /api/v1/agent/heartbeat`，CM 仪表盘可显示「Sentinel agent 在线 / 最后动作」。

## 四、二档半自主决策策略

| 置信度 | 动作 | 说明 |
|---|---|---|
| ≥ 0.85 且 动作∈{反馈, 标注} | 自动执行 | 记活动流，岛显示「自动」小标 |
| 0.60–0.85 | 先问大脑二次意见 | 同意→升自动；分歧→进「回传决策」队列（附理由） |
| < 0.60 | 仅标注 / 悬停卡 | 不打扰 |
| 写侧（归档） | 仅当 match 分 ≥ 0.80 且设置开「自动归档」 | 否则必问 |

- 阈值全部可在设置里调（默认如上）
- 大脑不可用（CM 停且未自配 API）→ 降级纯规则：只「标注+入队」，不自动写
- 所有自动动作走既有撤销窗（10 秒）+ decisions.db 留痕

## 五、目标状态机

```
IDLE → MONITORING(检出合同窗口) → ANALYZING(OCR+大脑) → DECIDING(策略)
     → SYNCING(CM 写) → REPORTING(摘要) → IDLE
```

- 岛：IDLE 灰 / MONITORING 蓝 / ANALYZING 蓝呼吸 / DECIDING 琥珀(等你) / SYNCING 绿 / 出错 红（复用既有呼吸微动效与状态点）
- 面板：「合同大脑」卡升级为「agent」卡 = 状态行 + 大脑行 + 活动流（最近 20 条：时间 / 动作 / 自动或问过 / 结果）

## 六、Skill 系统（SKILL.md 标准格式，兼容 DSH / Claude Code / Anthropic skills）

- 格式：一个目录 = 一个 skill
  - `SKILL.md`：YAML frontmatter（name / display_name / description / category / version / author）+ 正文（注入大脑的指令）
  - 可选 `references/`（正文里 `@references/xxx.md` 引用，按需读入）
  - 可选 `rules.json`（附加规则模式，并入规则引擎）
- 安装位置：项目 `skills/` 目录
- 设置里添加：① 本地路径（选目录）② GitHub URL（`https://github.com/user/repo[/path]` → raw 下载 SKILL.md + references，**只取文件不执行**）
- 触发：frontmatter 关键词 / 类别匹配，或大脑按文档内容路由
- 注入：大脑提示词 = 基础 system prompt + 触发 skill 正文 + CM 规则快照 + 文档上下文（OCR 文本）
- 预装：
  - 内置「法律文书」skill（自写，对齐 CM 的 14 类风险口径）
  - `zchstime/ai-contract-risk-review`（GitHub 现成：AI合同审阅与风险标注，中文，SKILL.md 标准格式，已实读验证：frontmatter 完整 + references/ 目录）

## 七、UI 改动（全部在既有组件内，不新增窗口）

- 岛：状态色 + 呼吸（既有动效基础设施）
- 面板中部：「合同大脑」卡升级为「agent」卡（状态 / 大脑 / 活动流）
- 设置抽屉：新增「agent」区（自主度 1/2/3 档、自动归档开关、置信度阈值、大脑来源只读行）+「技能」区（列表 / 添加本地 / GitHub / 启停 / 删除）

## 八、实施阶段

| 阶段 | 内容 | 验证 |
|---|---|---|
| 1 大脑+策略核心 | `agent/brain.py`（动态解析）+ `agent/policy.py`（置信度分流+二次意见）+ agent loop 线程 | 单测：解析三级回退、分流边界、降级 |
| 2 双端同步 | agent 自动动作接既有 ContractMindSync 端点；CM 停服降级；恢复补同步 | mock CM 单测 + 真 CM 联调 |
| 3 Skill 系统 | `agent/skills.py`（SKILL.md 解析 / GitHub 导入 / 触发路由）+ 内置法律文书 skill + 预装 ai-contract-risk-review | 单测：解析 / 导入 / 注入 |
| 4 UI | 岛状态色 + 面板 agent 卡 + 设置 agent/技能区 | QA 扩展 + 截图 |
| 5 QA+真机 | `scripts/qa_agent.py` 全绿 + demo 真机验证（CM 启动） | 真机 |

## 九、风险与对策

| 风险 | 对策 |
|---|---|
| CM 停且未自配 API | 降级纯规则，状态行可见「大脑离线（规则模式）」 |
| LLM 延迟（27B 更慢） | worker 线程不阻塞 UI；超时 60s；结果缓存（文档指纹） |
| token 成本 | 只发 OCR 文本（非整屏）；5 分钟缓存；预筛（无变化不调） |
| GitHub skill 安全 | 只下载文件、正文作提示词注入（非代码执行）；references 按需读入 |
| 自动归档误伤 | match 分门槛 + 设置开关 + 10 秒撤销 + CM 侧 review 任务可重审 |
