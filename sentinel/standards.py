"""ContractMind「标准条款库」的本地参考索引（只读快照，离线可用）。

对应对方的 `StandardClausesView` / `GET /api/v1/standard-clauses`：
那份库是"合同里应该怎么写"的权威文本。组件把它接进来做**修改建议的参考条文**，
这样提示卡上的建议就不是模型凭空写的，而是有对方标准条文背书。

数据来源（不联网也能用）：
  * `pull_rules()` 拉规则时，会把对方标准条款一起存进 `storage/rules_snapshot.json`
    的 `meta.standard_clauses`；
  * 本模块只读该快照，**不修改 ContractMind 任何文件**。

匹配口径（宁缺勿错）：
  1. 规则/风险类型的名称、证据关键词、条款类别与标准条款的 `keywords`/`clause_category`/`name`
     做字符级重合度打分（中文用 2-gram，避免"合/同"这种单字误命中）；
  2. 分数低于阈值就返回 None —— 没有把握时宁可不给参考，也不给错的。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import config, rules as rules_mod

MIN_SCORE = 0.36            # 综合分阈值
TIE_MARGIN = 0.02           # 分差在此之内，才用条款正文佐证来分高下
MIN_TERM_LEN = 2            # 锚点词最短长度（单字如「责」噪音太大）
CACHE_PATH = config.STORAGE_DIR / "contractmind_standards.json"


@dataclass
class StandardClause:
    code: str = ""
    name: str = ""
    contract_type: str = "ALL"
    clause_category: str = ""
    standard_text: str = ""
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    risk_level_if_missing: str = "MEDIUM"
    enabled: bool = True

    @classmethod
    def from_contractmind(cls, raw: dict) -> "StandardClause":
        """字段名以对方 `StandardClause` 模型为准（不自行发明字段）。"""
        return cls(
            code=str(raw.get("code") or ""),
            name=str(raw.get("name") or ""),
            contract_type=str(raw.get("contract_type") or "ALL"),
            clause_category=str(raw.get("clause_category") or ""),
            standard_text=str(raw.get("standard_text") or ""),
            description=str(raw.get("description") or ""),
            keywords=[str(k) for k in (raw.get("keywords") or []) if str(k).strip()],
            risk_level_if_missing=str(raw.get("risk_level_if_missing") or "MEDIUM"),
            enabled=bool(raw.get("enabled", True)),
        )


_cache: dict = {"key": None, "items": []}


def _grams(text: str, limit: int = 0) -> set[str]:
    s = "".join(ch for ch in (text or "") if not ch.isspace())
    if limit:
        s = s[:limit]
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _dice(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return 2.0 * inter / (len(a) + len(b))


def _from_export() -> list[dict]:
    """优先读只读导出文件（`sync_standards()` 生成），没有再看规则快照 meta。"""
    try:
        if CACHE_PATH.exists():
            payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            rows = payload.get("standard_clauses") or []
            if rows:
                return rows
    except Exception:
        pass
    return []


def load_index(force: bool = False) -> list[StandardClause]:
    """标准条款索引：只读导出文件 → 规则快照 meta（都换了才重读）。"""
    raw = _from_export()
    source = "export"
    version = ""
    if not raw:
        source = "snapshot"
        try:
            rule_set = rules_mod.load_rules()
            raw = (getattr(rule_set, "snapshot_meta", {}) or {}).get("standard_clauses") or []
            version = str(getattr(rule_set, "version", ""))
        except Exception:
            raw = []
    key = (source, version, len(raw))
    if not force and _cache["key"] == key:
        return _cache["items"]
    items = [StandardClause.from_contractmind(r) for r in raw if isinstance(r, dict)]
    items = [c for c in items if c.enabled and c.standard_text]
    _cache["key"], _cache["items"] = key, items
    return items


def count() -> int:
    return len(load_index())


def _anchors(item: StandardClause) -> list[tuple[str, float, bool]]:
    """标准条款的"锚点词" → (词, 权重, 是否只能用证据关键词命中)。

    关键词/名称可以用风险名或证据关键词命中；条款类别更泛，**只认证据关键词**
    （证据关键词是 ContractMind 自己给该风险类型的），否则「整体权利义务失衡」
    会仅凭名字里的"权利义务"就套到「合同变更」条文上。
    """
    out: list[tuple[str, float, bool]] = []
    for term in list(item.keywords or []):
        out.append((term, 1.0, False))
    if item.name:
        out.append((item.name, 1.0, False))
    if item.clause_category:
        out.append((item.clause_category, 0.8, True))
    seen: dict[str, tuple[float, bool]] = {}
    for term, weight, marks_only in out:
        if len(term) < MIN_TERM_LEN:
            continue
        prev = seen.get(term)
        if prev is None or weight > prev[0]:          # 关键词/名称优先于类别
            seen[term] = (weight, marks_only)
    return [(t, w, m) for t, (w, m) in seen.items()]


def _item_grams(item: StandardClause) -> set[str]:
    text = " ".join([item.name, item.clause_category, " ".join(item.keywords)])
    return _grams(text)


def references_for(risk_type: str = "", risk_name: str = "", marks: list[str] | None = None,
                   clause_text: str = "", contract_type: str = "",
                   signals: list[str] | None = None, limit: int = 3) -> list[tuple[str, str, str]]:
    """和 `reference_for` 同一套打分，但返回**前 limit 条**不同的参考条文（给方案列表用）。

    为什么要多条：用户要求"方案至少 2~3 个"。同一类风险在标准条款库里往往有多条可选
    （例如付款约定就有若干写法），全部返回比只给一条更有用；仍然是"宁缺勿错"，
    没有锚点命中的条文一律不给。
    """
    items = load_index()
    if not items or limit <= 0:
        return []
    terms = list(dict.fromkeys([*(marks or []), *(signals or [])]))
    blob = f"{risk_name or ''}{''.join(terms)}"
    marks_blob = "".join(terms)
    if not blob:
        return []
    query = _grams(" ".join([risk_name or "", " ".join(terms)]))
    clause_grams = _grams(clause_text, 600) if clause_text else set()
    scored: list[tuple[float, StandardClause]] = []
    for item in items:
        if contract_type and item.contract_type not in ("ALL", contract_type):
            continue
        term_score = 0.0
        for term, weight, marks_only in _anchors(item):
            haystack = marks_blob if marks_only else blob
            if term and term in haystack:
                term_score = max(term_score, weight * min(1.0, len(term) / 4.0))
        if term_score <= 0.0:
            continue
        scored.append((0.72 * term_score + 0.28 * _dice(query, _item_grams(item)), item))
    if not scored:
        return []
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if clause_grams:
        top = scored[0][0]
        near = [pair for pair in scored if pair[0] >= top - TIE_MARGIN]
        far = [pair for pair in scored if pair[0] < top - TIE_MARGIN]
        near.sort(key=lambda pair: _dice(clause_grams, _grams(pair[1].standard_text)), reverse=True)
        scored = near + far
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for score, item in scored:
        if score < MIN_SCORE:
            break
        key = (item.standard_text or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append((item.name, item.standard_text, item.code))
        if len(out) >= limit:
            break
    return out


def reference_for(risk_type: str = "", risk_name: str = "", marks: list[str] | None = None,
                  clause_text: str = "", contract_type: str = "",
                  signals: list[str] | None = None) -> tuple[str, str, str] | None:
    """给一条风险找一个"对方标准条款库"里的参考条文。

    打分 = 0.72 × 锚点词命中 + 0.28 × 2-gram 字面相似。

    `marks` 是**正文里真的出现**的证据关键词；`signals` 是该风险类型在 ContractMind
    里的**完整证据关键词**。匹配用两者的并集（换个说法：类型词汇与本文词汇一起看），
    这样同一类风险在不同合同里会指向同一条标准条款；就地标红仍然只用 `marks`。

    两条纪律，都是"宁缺勿错"：

    1. 锚点词必须出现在 **风险名或证据关键词** 里（不看 ASCII 的风险类型代码，
       也不看对方泛泛的类别词）——否则「整体权利义务失衡」会硬套到「合同变更」条文上；
    2. 两边的用词体系不同（对方说「责任上限」，我们说「无限责任」），所以锚点词命中
       占大头，字面相似只作辅助；分数不过阈值就返回 None，不给参考。

    返回 `(name, standard_text, code)`；没有把握时返回 None。
    """
    items = load_index()
    if not items:
        return None
    terms = list(dict.fromkeys([*(marks or []), *(signals or [])]))
    blob = f"{risk_name or ''}{''.join(terms)}"
    marks_blob = "".join(terms)
    if not blob:
        return None
    query = _grams(" ".join([risk_name or "", " ".join(terms)]))
    clause_grams = _grams(clause_text, 600) if clause_text else set()
    scored: list[tuple[float, StandardClause]] = []
    for item in items:
        if contract_type and item.contract_type not in ("ALL", contract_type):
            continue
        term_score = 0.0
        for term, weight, marks_only in _anchors(item):
            haystack = marks_blob if marks_only else blob
            if term and term in haystack:
                term_score = max(term_score, weight * min(1.0, len(term) / 4.0))
        if term_score <= 0.0:
            continue                                  # 没有锚点命中就不给参考
        scored.append((0.72 * term_score + 0.28 * _dice(query, _item_grams(item)), item))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    top = scored[0][0]
    # 条款正文只用来在"分数非常接近"的候选之间分高下（它是同一份合同里的上下文，
    # 不该压过风险类型与证据关键词给出的结论，否则同一类风险在不同合同里会指到不同条文）
    near = [pair for pair in scored if pair[0] >= top - TIE_MARGIN]
    if clause_grams and len(near) > 1:
        near.sort(key=lambda pair: _dice(clause_grams, _grams(pair[1].standard_text)), reverse=True)
    if top < MIN_SCORE:
        return None
    item = near[0][1]
    return item.name, item.standard_text, item.code


def status_text() -> str:
    n = count()
    if not n:
        return "标准条款库未同步（登录后点『拉取规则』会一并拉取）"
    return f"标准条款库 {n} 条（来自 ContractMind 快照）"
