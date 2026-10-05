"""风险类型（taxonomy）：与 ContractMind 的 canonical 定义保持一一对应。

来源（只读调研）：`backend/app/risk_engine/taxonomy.py:3-18` 定义 14 类 canonical 类型；
`:20-37` 为类型别名，`:39-57` 为中文名别名，`:59` 为聚合类，`:61-70` 为系统性失衡判定集。

本项目把它作为**单一事实来源**：提示卡第二行的"风险类型"、VLM 提示词白名单、
同步到 ContractMind 时的类型归一化，全部走这里。
"""

from __future__ import annotations

# canonical 风险类型：英文 key -> 中文名（顺序与 ContractMind 一致）
RISK_TYPES: dict[str, str] = {
    "LONG_PAYMENT_TERM": "付款周期过长",
    "SUBJECTIVE_ACCEPTANCE": "验收标准由甲方主观决定",
    "EXCESSIVE_LIQUIDATED_DAMAGES": "固定违约金比例过高",
    "UNLIMITED_LIABILITY": "无限责任",
    "ASYMMETRIC_LIABILITY": "双方赔偿责任不对等",
    "UNILATERAL_TERMINATION": "单方解除权缺少合理边界",
    "UNILATERAL_MODIFICATION": "单方修改权且相对方无异议权",
    "OVERBROAD_IP_OWNERSHIP": "知识产权归属范围过宽",
    "OVERBROAD_CONFIDENTIALITY": "保密范围、期限与例外边界过宽",
    "MISSING_DISPUTE_RESOLUTION": "争议解决条款缺失",
    "MISSING_LIABILITY_CAP": "责任上限条款缺失",
    "MISSING_FORCE_MAJEURE": "不可抗力条款缺失",
    "RIGHTS_OBLIGATIONS_IMBALANCE": "整体权利义务失衡",
    "OVERALL_IMBALANCE": "合同整体失衡",
}

# 类型别名（模型或规则库里的变体写法 → canonical）
RISK_TYPE_ALIASES: dict[str, str] = {
    "PAYMENT_TERM_TOO_LONG": "LONG_PAYMENT_TERM",
    "LONG_PAYMENT": "LONG_PAYMENT_TERM",
    "SUBJECTIVE_ACCEPTANCE_CRITERIA": "SUBJECTIVE_ACCEPTANCE",
    "EXCESSIVE_PENALTY": "EXCESSIVE_LIQUIDATED_DAMAGES",
    "HIGH_LIQUIDATED_DAMAGES": "EXCESSIVE_LIQUIDATED_DAMAGES",
    "UNLIMITED_LIABILITIES": "UNLIMITED_LIABILITY",
    "NO_LIABILITY_CAP": "MISSING_LIABILITY_CAP",
    "MISSING_CAP": "MISSING_LIABILITY_CAP",
    "ONE_SIDED_TERMINATION": "UNILATERAL_TERMINATION",
    "UNILATERAL_TERMINATION_RIGHT": "UNILATERAL_TERMINATION",
    "ONE_SIDED_MODIFICATION": "UNILATERAL_MODIFICATION",
    "IP_OWNERSHIP_TOO_BROAD": "OVERBROAD_IP_OWNERSHIP",
    "CONFIDENTIALITY_TOO_BROAD": "OVERBROAD_CONFIDENTIALITY",
    "NO_DISPUTE_RESOLUTION": "MISSING_DISPUTE_RESOLUTION",
    "NO_FORCE_MAJEURE": "MISSING_FORCE_MAJEURE",
    "IMBALANCE": "RIGHTS_OBLIGATIONS_IMBALANCE",
    "OVERALL_UNBALANCED": "OVERALL_IMBALANCE",
}

# 聚合/概括类（ContractMind 在评分时会剔除，避免重复计数）
AGGREGATE_RISK_TYPES: frozenset[str] = frozenset({"RIGHTS_OBLIGATIONS_IMBALANCE", "OVERALL_IMBALANCE"})

# 系统性失衡判定集（≥3 个具体失衡类型才提示"整体失衡"）
SYSTEMIC_IMBALANCE_TYPES: frozenset[str] = frozenset(
    {
        "UNLIMITED_LIABILITY",
        "ASYMMETRIC_LIABILITY",
        "UNILATERAL_TERMINATION",
        "UNILATERAL_MODIFICATION",
        "EXCESSIVE_LIQUIDATED_DAMAGES",
        "SUBJECTIVE_ACCEPTANCE",
        "OVERBROAD_IP_OWNERSHIP",
        "OVERBROAD_CONFIDENTIALITY",
    }
)

LEVELS = ("HIGH", "MEDIUM", "LOW")
LEVEL_CN = {"HIGH": "高风险", "MEDIUM": "中风险", "LOW": "低风险"}
LEVEL_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
# 裸单字等级：界面与用户口语说的就是「高 / 中 / 低」（低=白、中=黄、高=红），
# 而 LEVEL_CN 里是「高风险 / 中风险 / 低风险」——只认后者的话，传进来的「高」会被
# 悄悄当成默认值 MEDIUM。两条口径都要认。
LEVEL_SHORT = (("HIGH", "高"), ("MEDIUM", "中"), ("LOW", "低"))

# 评分口径（与 ContractMind `risk_engine/scoring.py` 的 v2 公式一致）
SCORE_WEIGHTS = {"HIGH": 15, "MEDIUM": 8, "LOW": 3}
MISSING_WEIGHTS = {"HIGH": 7, "MEDIUM": 4, "LOW": 2}
CLAUSE_CAP = 20
TOTAL_CAP = 95


_alias_cache: dict = {"mtime": None, "type": {}, "name": {}}


def _alias_tables() -> tuple[dict[str, str], dict[str, str]]:
    """别名表按快照 mtime 记忆化——`canonical_risk_type` 在逐条匹配里被高频调用，
    每次重建字典会白白拖慢文档级筛选。"""
    mtime = _cm_cache.get("mtime")
    if _alias_cache["mtime"] != mtime:
        values = cm_tables().get("RISK_TYPE_ALIASES")
        merged = dict(RISK_TYPE_ALIASES if values else {})
        if values:
            merged.update({str(k).upper(): str(v).upper() for k, v in values.items()})
        names = {str(k): str(v).upper() for k, v in (cm_tables().get("RISK_NAME_ALIASES") or {}).items()}
        _alias_cache.update({"mtime": mtime, "type": merged, "name": names})
    return _alias_cache["type"], _alias_cache["name"]


def cm_type_aliases() -> dict[str, str]:
    """对方的英文类型别名表（`RISK_TYPE_ALIASES`）并上本地兜底。"""
    return _alias_tables()[0]


def cm_name_aliases() -> dict[str, str]:
    """对方的**中文名**别名表（`RISK_NAME_ALIASES`）。本地没有兜底，缺失即空。"""
    return _alias_tables()[1]


def canonical_risk_type(risk_type: str, risk_name: str = "") -> str:
    """把任意写法归一化到 canonical key；无法识别返回空串。

    查表顺序（**以 ContractMind 为准**）：
      1. 本身就是 canonical key；
      2. 对方的英文别名表 `RISK_TYPE_ALIASES`（再并上本地兜底别名，离线也有得用）；
      3. 对方的**中文名**别名表 `RISK_NAME_ALIASES`——对方的评审结论里
         `risk_type` 可能是别名、`risk_name` 可能是别名表里的整句话，
         漏了这张表就会导致"远端风险条目对不上本地清单"（反馈被静默跳过）；
      4. 最后才按中文名做包含匹配。
    """
    rt = (risk_type or "").strip().upper().replace(" ", "_").replace("-", "_")
    if rt in RISK_TYPES:
        return rt
    alias = cm_type_aliases().get(rt)
    if alias:
        return alias
    name = (risk_name or risk_type or "").strip()
    by_name = cm_name_aliases().get(name)
    if by_name:
        return by_name
    for key, cn in RISK_TYPES.items():
        if cn and (cn in name or name in cn):
            return key
    return ""


def risk_name_of(risk_type: str) -> str:
    return RISK_TYPES.get(risk_type, risk_type)


def parse_level(value: str) -> str | None:
    """严格解析等级：认不出来返回 None（**不给默认值**）。

    给"要往外发"的地方用（例如回传 ContractMind 的 `corrected_risk_level` 是枚举，
    发错值会被 422 挡回来）。要默认值请用 `normalize_level`。
    """
    v = (value or "").strip().upper()
    if not v:
        return None
    if v in LEVELS:
        return v
    # 完整中文词：保持原有"包含即命中"的宽松口径，兼容「不构成低风险」这类表述
    for key, cn in LEVEL_CN.items():
        if cn == v or cn in v:
            return key
    # 裸单字 / 简写：只认**完全相等**。「中」这种字开头前缀太容易误伤
    # （「中性」「中等风险待定」都会被认成 MEDIUM），宁可认不出也不要认错。
    for key, short in LEVEL_SHORT:
        if v == short:
            return key
    return None


def normalize_level(value: str, default: str = "MEDIUM") -> str:
    """宽松归一化：认不出来就用 default（用于内部比较、排序、显示）。"""
    return parse_level(value) or default


def is_aggregate(risk_type: str) -> bool:
    return canonical_risk_type(risk_type) in cm_aggregate_types()


def higher_level(a: str, b: str) -> str:
    """取更高等级（与 ContractMind 的合并策略一致：等级取高）。"""
    return a if LEVEL_ORDER.get(a, 9) <= LEVEL_ORDER.get(b, 9) else b


def systemic_assessment(risk_types: list[str]) -> str:
    """≥3 个系统性失衡类型时给出整体失衡提示（对应 ContractMind `systemic_assessment`）。"""
    hits = {t for t in (canonical_risk_type(t) for t in risk_types)
            if t in cm_systemic_types()}
    if len(hits) >= 3:
        names = "、".join(risk_name_of(t) for t in sorted(hits))
        return f"本合同存在 {len(hits)} 类系统性失衡（{names}），建议整体重新谈判。"
    return ""


# --------------------------------------------------------------------------- ContractMind 快照
# 原则：**ContractMind 为准**。同步脚本 `scripts/sync_taxonomy.py` 把对方的 8 张表只读导出到
# storage/contractmind_taxonomy.json；这里读快照并对外提供取值函数，缺失时退回本地内置定义
# （本地定义只是离线兜底，语义仍以对方为准）。
SNAPSHOT_PATH = STORAGE_DIR / "contractmind_taxonomy.json" if "STORAGE_DIR" in globals() else None

_cm_cache: dict = {"mtime": -1.0, "tables": {}}


def _snapshot_path():
    global SNAPSHOT_PATH
    if SNAPSHOT_PATH is None:
        try:
            from .config import STORAGE_DIR as _dir  # 延迟导入，避免循环
            SNAPSHOT_PATH = _dir / "contractmind_taxonomy.json"
        except Exception:
            return None
    return SNAPSHOT_PATH


def cm_tables() -> dict:
    """读对方的 taxonomy 快照（按 mtime 缓存）；没有快照就返回空，全部走本地兜底。"""
    import json
    path = _snapshot_path()
    if path is None or not path.exists():
        return {}
    try:
        mtime = path.stat().st_mtime
        if mtime != _cm_cache["mtime"]:
            data = json.loads(path.read_text(encoding="utf-8"))
            _cm_cache["tables"] = dict(data.get("tables") or {})
            _cm_cache["mtime"] = mtime
        return _cm_cache["tables"]
    except Exception:
        return {}


def cm_loaded_from() -> str:
    path = _snapshot_path()
    if path is not None and path.exists() and cm_tables():
        return f"ContractMind 快照 {path.name}"
    return "本地内置定义（未找到 ContractMind 快照）"


def cm_aggregate_types() -> frozenset[str]:
    tables = cm_tables()
    values = tables.get("AGGREGATE_RISK_TYPES")
    return frozenset(values) if values else AGGREGATE_RISK_TYPES


def cm_systemic_types() -> frozenset[str]:
    tables = cm_tables()
    values = tables.get("SYSTEMIC_IMBALANCE_TYPES")
    return frozenset(values) if values else SYSTEMIC_IMBALANCE_TYPES


def evidence_signals_for(risk_type: str) -> tuple[str, ...]:
    """对方给的"证据关键词"（用于在条款原文里定位/标记关键词）。"""
    signals = cm_tables().get("RISK_EVIDENCE_SIGNALS") or {}
    key = canonical_risk_type(risk_type) or risk_type
    return tuple(signals.get(key) or ())


def reason_for(risk_type: str, fallback: str = "") -> str:
    """理由文字：**优先用 ContractMind 的 overrides**，没有该类型才用我们自己的生成文案。"""
    overrides = cm_tables().get("RISK_REASON_OVERRIDES") or {}
    key = canonical_risk_type(risk_type) or risk_type
    return str(overrides.get(key) or fallback or "")


def suggestion_for(risk_type: str, fallback: str = "") -> str:
    """修改建议：同上，对方给了就用对方的。"""
    overrides = cm_tables().get("RISK_SUGGESTION_OVERRIDES") or {}
    key = canonical_risk_type(risk_type) or risk_type
    return str(overrides.get(key) or fallback or "")
