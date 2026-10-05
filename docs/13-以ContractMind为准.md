# 13 · 以 ContractMind 为准（对齐原则）

> **原则**：ContractMind 是唯一事实来源。本项目的风险类型、评分口径、规则库、
> 字段命名、接口契约一律**向 ContractMind 对齐**；本项目只是它的一个组件。
> 本地内置的规则/类型定义仅作离线兜底，一旦与对方冲突，以对方为准。

## 对齐核对工具

```powershell
.venv\Scripts\python.exe scripts\check_contractmind_fit.py          # 类型 / 评分常量 / 端点
.venv\Scripts\python.exe scripts\qa_scoring_parity.py               # 评分口径差分（对跑对方打分器）
.venv\Scripts\python.exe scripts\qa_taxonomy_alignment.py           # 理由 / 建议 / 证据关键词 / 别名
.venv\Scripts\python.exe scripts\qa_levels.py                       # 等级解析（高/中/低）
```

`check_contractmind_fit.py` 只读对方的 `backend/app/risk_engine/*`，不改动对方任何文件，核对三项：
① 14 类 canonical 风险类型（含中文名）；② 评分权重与封顶；③ 同步端点是否存在。

### 评分：不止比常量，直接对跑对方的打分器

`scripts/qa_scoring_parity.py` 只读 import 对方的 `risk_engine/scoring.py::RiskScoreService`
（纯函数，不碰数据库、不写文件），把同一批用例同时喂给对方和我们的 `fuse.score_findings`，
逐字段比对 `score` / `grade` / 各项明细。这是"评分口径一致"能拿到的最硬证据——
比抄常量名强得多，因为**公式里的分支它也能测**。

它抓出过三处不一致：

| 细节 | 对方 | 我们（改前） | 后果 |
|---|---|---|---|
| 聚合类风险（权利义务失衡等） | **仅当存在非聚合风险时**才剔除 | 无条件剔除 | 整份合同只有聚合类风险时，我们算 0 分，对方算 16 |
| 去重键 | `(canonical 类型, 去空白的条款号或证据)` | `(原始 risk_type, 截断 40 字的证据)` | 别名类型/空白差异漏去重，分数偏高 |
| 未编号条款的桶 | 每个未编号条款各自成桶 `未编号条款-{页}-{序}` | 拿证据前 40 字当桶 | 两条不同条款共用一个桶，封顶 20 算错 |

另外 `base_score` 在对方那里是**封顶前的风险原始分**，我们原来把它写成了 `raw_total`（明细含义错了）。

12 个差分用例覆盖：同条款超封顶、未编号条款分桶、别名去重、只有聚合类、聚合+非聚合、
缺失条款去空白去重、视觉项三态、总分封顶 95。

## 本轮已对齐

| 类型 | ContractMind（为准） | 本项目（修改前） |
|---|---|---|
| MISSING_DISPUTE_RESOLUTION | 争议解决条款缺失 | 缺少争议解决条款 |
| MISSING_FORCE_MAJEURE | 不可抗力条款缺失 | 缺少不可抗力条款 |
| MISSING_LIABILITY_CAP | 责任上限条款缺失 | 缺少责任上限 |
| OVERBROAD_CONFIDENTIALITY | 保密范围、期限与例外边界过宽 | 保密范围期限与例外边界过宽 |

对方常量名为 `CANONICAL_RISK_NAMES`（不是 `RISK_TYPES`）、别名在 `RISK_TYPE_ALIASES` /
`RISK_NAME_ALIASES`、聚合类 `AGGREGATE_RISK_TYPES`、系统性失衡 `SYSTEMIC_IMBALANCE_TYPES`。
评分在 `risk_engine/scoring.py`（单条封顶 20 与总分封顶 95 均已核对一致）。

## 八张表各自管什么（组件侧怎么用）

| 对方表 | 组件侧取值函数 | 用在哪 |
|---|---|---|
| `CANONICAL_RISK_NAMES` | `risk_name_of()` | 卡片第二行的风险类型名 |
| `RISK_TYPE_ALIASES` | `canonical_risk_type()` | 对方返回别名类型时归一 |
| `RISK_NAME_ALIASES` | `canonical_risk_type()` | 对方只给中文名（甚至整句话）时归一 |
| `AGGREGATE_RISK_TYPES` | `is_aggregate()` | 聚合类风险的判定 |
| `SYSTEMIC_IMBALANCE_TYPES` | `systemic_assessment()` | ≥3 类系统性失衡时的整体提示 |
| `RISK_EVIDENCE_SIGNALS` | `evidence_signals_for()` | 就地标红的关键词、标准条款匹配词汇 |
| `RISK_REASON_OVERRIDES` | `reason_for()` | 卡片「不合理点」文字（**逐字节取对方**） |
| `RISK_SUGGESTION_OVERRIDES` | `suggestion_for()` | 卡片「修改建议」文字（**逐字节取对方**） |

## 本轮修掉的两处不对齐

### 一、别名表只用了不到一半

对方 `RISK_TYPE_ALIASES` 16 条 + `RISK_NAME_ALIASES` 17 条，而本地只有一份 17 条的
`RISK_TYPE_ALIASES` 兜底字典、**完全没有中文名别名表**。实测 33 条别名里有 10 条英文别名
（`UNCLEAR_ACCEPTANCE` / `UNEQUAL_LIABILITY` / `UNILATERAL_CHANGE` / `MISSING_DISPUTE` /
`UNCLEAR_IP` / `UNFAIR_OBLIGATIONS` …）与全部 17 条中文名别名解析为空。

后果不只是"少认几个类型"：`build_risk_map` 是按 `risk_type` 把**组件本地清单**与
**对方评审结论**配对，配不上就跳过 → 反馈被静默丢掉（`push_feedback` 会报"跳过 N 条"）。
对方评审时若用了别名类型，这条反馈就永远回不去。

修法：`canonical_risk_type` 改为按「canonical key → 对方英文别名 → 对方中文名别名 → 本地兜底 → 中文包含匹配」
的顺序查表，并把别名表按快照 mtime 记忆化（它在逐条匹配里是高频调用）。
同时 `build_risk_map` 两侧都先过一遍归一，远端只有 `risk_name` 时也能配上。

### 二、等级「高」被静默降成「中」

见 `docs/14`「二·再补」：`normalize_level` 只认「高风险」不认「高」。现在拆成
`parse_level`（严格，认不出返回 None，给对外发的地方用）与 `normalize_level`（宽松，给内部用），
裸单字只认完全相等。

## 快照陈旧也会被抓出来

`qa_taxonomy_alignment.py` 会把对方 `risk_engine/taxonomy.py` 的 SHA-256 与快照里记录的
`source_sha256_16` 对比：对方改了而我们还用旧快照时直接判失败，并提示重跑
`scripts/sync_taxonomy.py`——"以对方为准"不能停留在一次性对齐上。
