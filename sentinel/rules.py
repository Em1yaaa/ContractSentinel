"""规则层：ContractMind 规则库（HTTP 只读） / 本地快照 / 内置兜底。

三种来源（按优先级）：
  1. `storage/rules_snapshot.json` —— 由 `scripts/sync_rules.py` 从 ContractMind 拉取后落盘；
  2. 内置兜底规则 —— 保证 ContractMind 未启动时组件依然可用（本机实测其后端当前未运行）；
  3. 以后可扩展为用户自定义规则（写在同一份快照里的 `custom` 段）。

匹配语义**刻意对齐 ContractMind 的 `risk_engine/rule_matcher.py`**：
  * 关键词用 `re.escape` 全文查找，并检查命中位置前 12 字符是否是否定短语（不得/不承担/禁止/…）；
  * 正则使用第三方 `regex` 包并设 `timeout=0.05s`（防灾难性回溯），超时/编译错误直接跳过；
  * 命中固定 `confidence=0.86`、`source="RULE"`。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import config
from .taxonomy import canonical_risk_type, normalize_level, risk_name_of

RULE_CONFIDENCE = 0.86
NEGATION_PREFIXES = ("不得", "不承担", "禁止", "不享有", "不适用", "取消", "无需", "不予")
NEGATION_WINDOW = 12
# 否定护栏要盯住的"动作动词"：否定词出现在这些动词之前，才说明该表述是被禁止/排除的
NEGATION_VERBS = ("解除", "终止", "变更", "修改", "免责", "索赔", "转让", "披露")
REGEX_TIMEOUT = 0.05

# 本地预筛的同义表达；沿用企业规则的等级与建议，只扩展明确的文字证据。
# 不启用已禁用的规则，也不把这些命中当作完整的大模型审核。
LOCAL_EVIDENCE_PATTERNS = {
    "UNLIMITED_LIABILITY": r"(?:责任|赔偿|损失)[^。；\n]{0,24}(?:无上限|上不封顶|没有上限)|(?:无上限|无限额|上不封顶)[^。；\n]{0,8}(?:责任|赔偿)",
    "UNILATERAL_TERMINATION": r"(?:甲方|乙方|委托方|采购方)[^。；\n]{0,20}(?:任意|随时|单方)(?:解除|终止|取消)",
    "ASYMMETRIC_LIABILITY": r"(?:甲方|乙方)[^。；\n]{0,6}(?:不承担任何(?:违约|赔偿|损害赔偿)责任|无需承担(?:违约|赔偿)责任)|(?:甲方|乙方)[^。；\n]{0,8}(?:赔偿|承担)[^。；\n]{0,8}全部损失",
}

SNAPSHOT_PATH = config.STORAGE_DIR / "rules_snapshot.json"

try:  # 与 ContractMind 一致地使用 regex（支持超时）
    import regex as _regex

    def _regex_search(pattern: str, text: str):
        return _regex.search(pattern, text, timeout=REGEX_TIMEOUT)
except Exception:  # pragma: no cover - 缺包时退化为标准库（无超时保护）
    def _regex_search(pattern: str, text: str):
        return re.search(pattern, text)


@dataclass
class RuleSpec:
    """与 ContractMind `risk_rules` 表字段对齐（子集 + 本地扩展）。"""

    code: str
    name: str = ""
    category: str = ""
    default_level: str = "MEDIUM"
    keywords: list[str] = field(default_factory=list)
    regex_pattern: str = ""
    condition_description: str = ""
    suggestion_template: str = ""
    applicable_contract_types: list[str] = field(default_factory=list)
    enabled: bool = True
    # 本地扩展：把规则映射到 canonical 风险类型（提示卡第二行显示它的中文名）
    risk_type: str = ""
    risk_name: str = ""
    applicable_processes: list[str] = field(default_factory=list)
    origin: str = "builtin"          # builtin | contractmind | custom

    def __post_init__(self) -> None:
        if not self.risk_type:
            self.risk_type = canonical_risk_type(self.name, self.name) or ""
        if self.risk_type and not self.risk_name:
            self.risk_name = risk_name_of(self.risk_type)
        # 归不到 canonical 类型的规则（对方的 AUTO_RENEWAL / UNFAIR_PAYMENT / MISSING_* 等）
        # 也得有名字：否则卡片标题是空的，用户只看到一个没头没脑的框。
        # 退一步用规则自己的中文名——那本来就是对方给的名字。
        if not self.risk_name:
            self.risk_name = self.name or self.code
        self.default_level = normalize_level(self.default_level)

    # ------------------------------------------------------------------ 匹配
    def match(self, text: str) -> tuple[bool, str]:
        """返回 (是否命中, 命中的关键词/正则片段)。"""
        if not self.enabled or not text:
            return False, ""
        for kw in self.keywords:
            if not kw:
                continue
            idx = text.find(kw)
            if idx < 0:
                continue
            head = text[max(0, idx - NEGATION_WINDOW) : idx]
            if any(neg in head for neg in NEGATION_PREFIXES):
                continue                      # 否定护栏：跳过"不得单方解除"这类反向表述
            return True, kw
        if self.regex_pattern:
            try:
                m = _regex_search(self.regex_pattern, text)
            except Exception:
                return False, ""
            if m:
                # 正则同样要过否定护栏：否则「乙方不得单方解除本合同」会被
                # `(甲方|乙方)[^。；]{0,20}解除` 这类模式误判为风险条款
                if _regex_negated(text, m.start(), m.group(0)):
                    return False, ""
                return True, m.group(0)[:40]
        pattern = LOCAL_EVIDENCE_PATTERNS.get(self.risk_type)
        if pattern:
            try:
                m = _regex_search(pattern, text)
            except Exception:
                m = None
            if m and not _regex_negated(text, m.start(), m.group(0)):
                head = text[max(0, m.start() - NEGATION_WINDOW):m.start()]
                if any(n in head for n in ("不得", "禁止", "不享有", "取消", "不适用", "不予")):
                    return False, ""
                if self.risk_type == "UNLIMITED_LIABILITY" and re.search(
                    r"(?:不承担|无需承担|不得)[^。；\n]{0,8}(?:无上限|无限额|上不封顶|没有上限)",
                    head + m.group(0),
                ):
                    return False, ""
                if self.risk_type != "ASYMMETRIC_LIABILITY" and any(n in head for n in NEGATION_PREFIXES):
                    return False, ""
                return True, m.group(0)
        return False, ""

    # ------------------------------------------------------------------ 序列化
    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "RuleSpec":
        allowed = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        for key in ("keywords", "applicable_contract_types", "applicable_processes"):
            if key in allowed and isinstance(allowed[key], str):
                allowed[key] = [s for s in allowed[key].split(",") if s]
        return cls(**allowed)

    @classmethod
    def from_contractmind(cls, raw: dict) -> "RuleSpec":
        """把 ContractMind `GET /risk-rules` 返回的一条记录转成本地规则。"""
        rule = cls(
            code=str(raw.get("code") or raw.get("id") or ""),
            name=str(raw.get("name") or ""),
            category=str(raw.get("category") or ""),
            default_level=str(raw.get("default_level") or "MEDIUM"),
            keywords=[str(k) for k in (raw.get("keywords") or []) if k],
            regex_pattern=str(raw.get("regex_pattern") or ""),
            condition_description=str(raw.get("condition_description") or ""),
            suggestion_template=str(raw.get("suggestion_template") or ""),
            applicable_contract_types=[str(k) for k in (raw.get("applicable_contract_types") or []) if k],
            enabled=bool(raw.get("enabled", True)),
            risk_type=canonical_risk_type(str(raw.get("risk_type") or ""), str(raw.get("name") or "")) or "",
            origin="contractmind",
        )
        return rule


def _regex_negated(text: str, match_start: int, matched_text: str) -> bool:
    """正则命中的否定护栏：否定词出现在动作动词之前 → 这是"限制性表述"而非风险本身。

    例：「乙方不得单方解除本合同」会被 `(甲方|乙方)…解除` 命中，但"不得"在"解除"之前，
    属于对解除权的**约束**，不应报为"单方解除权缺少合理边界"。
    """
    window = text[max(0, match_start - NEGATION_WINDOW) : match_start + len(matched_text)]
    for verb in NEGATION_VERBS:
        vi = window.find(verb)
        if vi < 0:
            continue
        head = window[max(0, vi - NEGATION_WINDOW) : vi]
        if any(neg in head for neg in NEGATION_PREFIXES):
            return True
    return False


@dataclass
class RuleSet:
    rules: list[RuleSpec]
    source: str                       # snapshot | builtin
    version: str
    fetched_at: float | None = None
    snapshot_meta: dict = field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.rules)

    def describe(self) -> dict:
        return {
            "source": self.source,
            "version": self.version,
            "rule_count": self.count,
            "fetched_at": self.fetched_at,
            "categories": sorted({r.category for r in self.rules if r.category}),
            "meta": self.snapshot_meta,
        }


# --------------------------------------------------------------------------- 内置兜底规则

def builtin_rules() -> list[RuleSpec]:
    """离线兜底：覆盖最常见的合同失衡条款。字段与 ContractMind 一致，便于日后平替。"""
    raw = [
        dict(
            code="BUILTIN_UNILATERAL_TERMINATION",
            name="单方解除权缺少合理边界",
            category="权利义务",
            default_level="HIGH",
            keywords=["单方解除", "随时解除", "有权解除", "无需承担任何责任", "无须承担任何责任", "不予赔偿"],
            regex_pattern=r"(甲方|乙方|任何一方)[^。；\n]{0,20}(随时|单方|任意)[^。；\n]{0,12}解除",
            risk_type="UNILATERAL_TERMINATION",
            suggestion_template="补充解除的前置条件、书面通知期与赔偿责任，例如「应提前30日书面通知，因解除方原因造成对方损失的应予赔偿」。",
        ),
        dict(
            code="BUILTIN_UNLIMITED_LIABILITY",
            name="无限责任",
            category="责任",
            default_level="HIGH",
            keywords=["无限责任", "承担全部赔偿责任", "承担一切责任", "任何损失", "全部损失"],
            regex_pattern=r"承担[^。；\n]{0,10}(全部|一切)[^。；\n]{0,8}(损失|责任)",
            risk_type="UNLIMITED_LIABILITY",
            suggestion_template="设置赔偿责任上限（如不超过合同总金额或已收款项），并排除间接损失与可得利益损失。",
        ),
        dict(
            code="BUILTIN_ASYMMETRIC_LIABILITY",
            name="双方赔偿责任不对等",
            category="责任",
            default_level="MEDIUM",
            keywords=["乙方承担全部", "甲方不承担", "乙方自行承担", "与甲方无关", "甲方无需承担"],
            risk_type="ASYMMETRIC_LIABILITY",
            suggestion_template="改为双方对等承担责任，或对等设置免责情形与责任上限。",
        ),
        dict(
            code="BUILTIN_EXCESSIVE_LIQUIDATED_DAMAGES",
            name="固定违约金比例过高",
            category="违约",
            default_level="MEDIUM",
            keywords=["违约金", "逾期交付的", "按日千分之", "按日万分之"],
            regex_pattern=r"违约金[^。；\n]{0,24}(\d{1,3}\s*%|千分之|万分之)|每逾期一日[^。；\n]{0,16}\d{1,3}\s*%",
            risk_type="EXCESSIVE_LIQUIDATED_DAMAGES",
            suggestion_template="将违约金比例降至合理区间（一般不超过实际损失的30%），并设置累计上限。",
        ),
        dict(
            code="BUILTIN_SUBJECTIVE_ACCEPTANCE",
            name="验收标准由甲方主观决定",
            category="验收",
            default_level="MEDIUM",
            keywords=["甲方满意", "以甲方满意为准", "甲方认可为准", "由甲方决定是否验收", "验收是否合格以甲方"],
            risk_type="SUBJECTIVE_ACCEPTANCE",
            suggestion_template="改为客观可验证的验收标准（明确指标、期限、验收流程与异议处理）。",
        ),
        dict(
            code="BUILTIN_LONG_PAYMENT_TERM",
            name="付款周期过长",
            category="付款",
            default_level="LOW",
            keywords=["付款周期", "结算周期", "账期"],
            regex_pattern=r"(验收合格后|付款|结算|账期)[^。；\n]{0,20}(60|90|120|180)\s*(个)?(日|天)",
            risk_type="LONG_PAYMENT_TERM",
            suggestion_template="将付款周期缩短至30日以内，并约定逾期付款利息。",
        ),
        dict(
            code="BUILTIN_MISSING_LIABILITY_CAP",
            name="缺少责任上限",
            category="责任",
            default_level="MEDIUM",
            keywords=["不设责任上限", "不受责任限制", "责任不受限额", "赔偿责任不受限制"],
            risk_type="MISSING_LIABILITY_CAP",
            suggestion_template="明确约定责任上限条款，覆盖双方全部赔偿责任。",
        ),
        dict(
            code="BUILTIN_OVERBROAD_CONFIDENTIALITY",
            name="保密范围期限与例外边界过宽",
            category="保密",
            default_level="LOW",
            keywords=["永久保密", "一切信息", "无任何例外", "永久保密义务"],
            risk_type="OVERBROAD_CONFIDENTIALITY",
            suggestion_template="限定保密信息的范围、期限（一般2–5年），并补充法定披露等例外情形。",
        ),
        dict(
            code="BUILTIN_OVERBROAD_IP_OWNERSHIP",
            name="知识产权归属范围过宽",
            category="知识产权",
            default_level="MEDIUM",
            keywords=["知识产权全部归甲方", "所有成果归甲方", "归甲方所有"],
            risk_type="OVERBROAD_IP_OWNERSHIP",
            suggestion_template="区分背景知识产权与项目成果，明确各自权属与许可范围。",
        ),
        dict(
            code="BUILTIN_UNILATERAL_MODIFICATION",
            name="单方修改权且相对方无异议权",
            category="权利义务",
            default_level="MEDIUM",
            keywords=["甲方有权单方修改", "有权随时变更", "最终解释权归甲方", "由甲方另行决定"],
            risk_type="UNILATERAL_MODIFICATION",
            suggestion_template="修改需双方书面协商一致，或约定变更流程与异议期。",
        ),
        dict(
            code="BUILTIN_MISSING_FORCE_MAJEURE",
            name="缺少不可抗力条款",
            category="不可抗力",
            default_level="MEDIUM",
            keywords=["本合同时不可抗力"],
            risk_type="MISSING_FORCE_MAJEURE",
            suggestion_template="补充不可抗力条款：定义、通知义务、证明、免责范围与合同处理方式。",
        ),
        dict(
            code="BUILTIN_MISSING_DISPUTE_RESOLUTION",
            name="缺少争议解决条款",
            category="争议解决",
            default_level="MEDIUM",
            keywords=["争议提交仲裁委员会"],
            risk_type="MISSING_DISPUTE_RESOLUTION",
            suggestion_template="明确争议解决方式（诉讼或仲裁）、管辖机构与适用法律。",
        ),
    ]
    return [RuleSpec(**item, origin="builtin") for item in raw]


# --------------------------------------------------------------------------- 载入

def rules_version(rules: list[RuleSpec]) -> str:
    payload = json.dumps([r.to_dict() for r in rules], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def save_snapshot(rules: list[RuleSpec], meta: dict | None = None, path: Path | None = None) -> Path:
    target = path or SNAPSHOT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": rules_version(rules),
        "fetched_at": time.time(),
        "meta": meta or {},
        "rules": [r.to_dict() for r in rules],
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_snapshot(path: Path | None = None) -> RuleSet | None:
    target = path or SNAPSHOT_PATH
    if not target.exists():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rules = [RuleSpec.from_dict(item) for item in payload.get("rules", [])]
    if not rules:
        return None
    return RuleSet(
        rules=rules,
        source="snapshot",
        version=str(payload.get("version") or rules_version(rules)),
        fetched_at=payload.get("fetched_at"),
        snapshot_meta=payload.get("meta") or {},
    )


def load_rules(prefer_snapshot: bool = True) -> RuleSet:
    """按"快照 → 内置兜底"的顺序装载规则。"""
    if prefer_snapshot:
        snapshot = load_snapshot()
        if snapshot is not None:
            return snapshot
    rules = builtin_rules()
    return RuleSet(rules=rules, source="builtin", version=rules_version(rules))
