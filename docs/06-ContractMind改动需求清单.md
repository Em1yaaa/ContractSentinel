# 06 · ContractMind 改动需求清单

> **性质**：你已拍板 **D3 = 暂不授权修改 ContractMind**，并要求"如果有需要，在任务结束后统一给我列举需要修改的内容，我再考虑是否可以修改"。
> **本文档就是那份清单**，随开发进展累积；每条都给出"不改时的降级方案"，避免开发被阻塞。
> **纪律**：在你说"可以改"之前，本项目**只读** ContractMind，不新增、不修改、不删除其任何文件（含 `.venv`、`storage`、`logs`、`__pycache__`）。

**当前状态**：阶段一（零改动集成）已证明可行——`docs/04` §3 的映射表用其现有 53 条接口即可完成"拉规则 → 归档合同 → 读风险 → 回传决策 → 取报告"闭环。下列条目是"零改动方案的代价"，而非阻塞项。

---

## 清单

| 编号 | 触发场景 | 期望能力 | 建议改动（最小） | 现状与限制（只读调研事实） | **不改时的降级方案** | 优先级 | 估工 |
|---|---|---|---|---|---|---|---|
| CR-01 | 想让屏幕命中/桌面会话直接出现在 ContractMind 工作台 | 桌面会话与屏幕命中成为一等记录，可在工作台列表查看 | 新增 `desktop_sessions` / `desktop_hits` 表（或复用 `RiskFinding` 并加 `source="SCREEN"`）+ `api/desktop.py` 注册到 `main.py:131-140` | 现有 20 张表中没有桌面/屏幕维度；`RiskFinding.source` 已有 `RULE/LLM/HYBRID/VISUAL` 四值 | 命中只存本地；同步时把合同上传到远端，由远端自己算一遍，再按证据文本匹配（`docs/04` §4） | 中 | 3–5 天 |
| CR-02 | 组件需要长期稳定登录 ContractMind | 设备级凭据，不占用人工账号 | 在 `api/dependencies.py` 增加机器认证依赖（设备 Token / mTLS / HMAC 任一） | 全仓入站只有 `HTTPBearer` JWT；角色仅 `REVIEWER`/`ADMIN`；Token 默认 480 分钟；登录失败 60s/12 次会 429 | 用专用账号 + Token 存 Windows 凭据管理器，过期自动重登 | 中 | 2–3 天 |
| CR-03 | 若设置面板（WebView2）需要**直连**后端 | 免改 CORS | 把桌面端 origin 加入 `CORS_ORIGINS` | `main.py:54-61` 白名单制，`allow_credentials=False`，允许头限 `Authorization/Content-Type/X-Request-ID` | **已规避**：所有 ContractMind 请求由 Python 侧 httpx 发起，浏览器不直连，故不需要改 CORS | 低 | 0.5 天 |
| CR-04 | 规则库变大后同步变慢 | 增量拉取 | `GET /risk-rules`、`/standard-clauses` 增加 `updated_since` 游标参数 | 现支持 `q/category/enabled`，单次上限 1000 行，无时间游标 | 全量拉取 + 本地 `sha256` 比对（规则数量级在千条内，影响可接受） | 低 | 1 天 |
| CR-05 | 希望把"屏幕上发现的风险"直接写成远端风险记录 | 直接写入接口 | `POST /desktop/hits`（或允许 `POST /contracts/{id}/risks`） | 风险记录只由后端流水线产生，前端只有 `GET /contracts/{id}/risks` 与 `POST /risks/{id}/feedback` | 上传合同 → 远端自行审核 → 按 `risk_type` + 证据相似度匹配（≥0.68） | 中 | 2–3 天 |
| CR-06 | 一次会话产生多条修订，逐条走 chat 太慢 | 批量修订接口 | `POST /contracts/{id}/revisions/batch` | 修订建议目前只能经 `POST /chat/sessions/{sid}/messages`，一次一条；且有 409 `LLM_EVIDENCE_INVALID` 的证据校验 | 本地 LLM 侧批量生成，仅把最终采纳结果当反馈回传 | 中 | 2–3 天 |
| CR-07 | 想要"修订后合同全文"（把已接受修订合并回全文） | 生成整份修订稿 | 在 `report` 或新服务中新增"合并已接受修订 → 全文"生成器 | 全库**不存在**该生成器：报告只逐条输出 `suggested_clause`（`report/templates/review.html`），最接近的是 `ChatAnswer.revision`（单条） | **本项目自己实现**（`docs/02` §5.5：基于全文模型 + 已接受修订集合渲染 DOCX/PDF）；不阻塞 | 低 | （我方承担） |
| CR-08 | 需要区分"用户采纳了修订"与"模型判断正确" | 反馈语义扩展 | `feedback` 表加 `adopted` 字段 | `feedback.is_correct` 语义为"系统判断是否正确"，唯一约束 `(risk_id, user_id)` 为 upsert | 用 `is_correct + comment` 组合近似表达（映射规则见 `docs/04` §3.2） | 低 | 1 天 |
| CR-09 | 希望在 ContractMind 侧留档屏幕证据图 | 证据图存储与下载 | `core/config.py` 的 `prepare_dirs` 增加目录 + 下载路由沿用 `safe_resource` 鉴权 | 现有存储目录为 `contracts/pages/crops/reports/temp`，均有归属校验 | 证据图只留本地 `storage/`，默认不落盘 | 低 | 1.5 天 |
| CR-10 | 文档可信度（非功能） | 文档与代码一致 | 修正两处过期描述 | ① `docs/API.md:15` 把健康检查写成 `/health`，实际是 `/api/v1/health`；② `docs/RISK_SCORE.md:7-11` 描述 v1 公式（16/7/2 + confidence 系数 + cap 100），代码实际为 v2（高15/中8/低3、无 confidence 系数、总分 cap 95、`formula_version="v2-canonical-dedup"`） | 本项目以**代码**为准（已在 `docs/02` §5.2 记录差异） | 低 | 0.5 天 |

---

## 汇总

| 分类 | 条目 | 合计估工 |
|---|---|---|
| 影响同步深度（建议优先考虑） | CR-01、CR-05、CR-06 | 7–11 天 |
| 影响长期稳定性 | CR-02、CR-04 | 3–4 天 |
| 体验与语义完善 | CR-03、CR-08、CR-09、CR-10 | 3.5 天 |
| 我方自行承担（无需改 ContractMind） | CR-07 | — |

**结论**：当前**没有任何一条阻塞开发**。阶段一用零改动集成即可交付完整闭环；上述条目等你在任务结束后统一评估。
