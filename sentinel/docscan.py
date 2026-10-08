"""文档级筛选：**整份合同只做一次**风险筛选，之后屏幕上只负责"把已有结论显示出来"。

为什么这么改（用户 2026-10 要求）：
  1. 框选必须与"第一次筛出来的清单"一致——翻页/缩放/滚动只是**显示**，
     不能变成"就当前可见内容重新找一遍"，否则同一份合同每次看到的框都不一样；
  2. 风险等级、理由、修改建议应当**在阅读到对应条款之前就算好**（内容对齐 ContractMind），
     右键展开只是把那份结果显示出来，而不是现场再生成。

做法：
  * 用文档全文（WPS/Word COM 取到的完整文本）分段 → 逐条跑规则 → 得到**固定的结论清单**；
  * 每条结论带一段"可定位原文"（evidence），屏幕侧只用它在当前画面里找位置
    （见 `demo_overlay._locate_findings`）；
  * 按文档文本指纹缓存，文档没改就不会重算。

VLM/ContractMind 侧的语义结论可作为同一份清单的补充（`extra` 参数），
但同样只做一次、进入缓存，不在滚动时反复生成。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from . import context
from . import standards
from . import taxonomy
from .rules import RuleSet, load_rules
from .taxonomy import LEVEL_ORDER, canonical_risk_type, risk_name_of

MAX_EVIDENCE = 60          # 用于屏幕定位的原文长度（太长反而不好匹配）
MIN_SEGMENT_CHARS = 8
# 合同库格式版本：改了正文抽取/结论字段的含义就要 +1，旧记录会被当作过期重扫。
# v2：`read_file_text` 早先把段落换行丢了（整篇粘成一行 → 每条 evidence 都退化成文档开头），
#     修好后证据按行取、结论与 v1 不同，且指纹是按去空白全文算的**认不出这个变化**，
#     所以必须靠版本号让 v1 的记录失效。
STORE_FORMAT = 3  # 同义表述匹配更新，旧的零命中缓存须重新筛选


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


@dataclass
class DocFinding:
    """一条"文档级"风险结论（与屏幕无关，先算好）。"""

    finding_id: str
    clause_index: int
    clause_number: str
    clause_text: str
    evidence: str                 # 用于在屏幕上定位的原文片段
    level: str
    risk_type: str
    risk_name: str
    reason: str
    suggestion: str
    suggested_clause: str = ""                        # 可直接替换的条款（对方的 suggested_clause）
    rule_code: str = ""
    source: str = "RULE"
    marks: list[str] = field(default_factory=list)   # 需要就地标红的关键词
    reference_name: str = ""                          # ContractMind 标准条款库里的参考条文
    reference_text: str = ""
    reference_code: str = ""
    # ── 卡片上要显示的、ContractMind 风险条目里带的信息（本地规则没有时为空/0）──
    page_number: int = 0
    category: str = ""
    potential_impact: str = ""
    confidence: float = 0.0
    source_label: str = ""                            # 展示用来源：企业规则 / 模型
    risk_id: int = 0                                  # 对方的 RiskFinding.id（回传反馈要用）
    contract_id: int = 0

    def to_dict(self) -> dict:
        return {
            "finding_id": self.finding_id,
            "clause_index": self.clause_index,
            "clause_number": self.clause_number,
            "clause_text": self.clause_text[:200],
            "evidence": self.evidence,
            "level": self.level,
            "risk_type": self.risk_type,
            "risk_name": self.risk_name,
            "reason": self.reason[:200],
            "suggestion": self.suggestion[:200],
            "suggested_clause": self.suggested_clause[:400],
            "rule_code": self.rule_code,
            "source": self.source,
            "reference_name": self.reference_name,
            "reference_code": self.reference_code,
        }

    # ---- 入库用：字段**不截断**（卡片要显示完整理由/建议，定位要用完整证据） ----
    def to_store(self) -> dict:
        return {
            "finding_id": self.finding_id,
            "clause_index": self.clause_index,
            "clause_number": self.clause_number,
            "clause_text": self.clause_text[:1200],
            "evidence": self.evidence,
            "level": self.level,
            "risk_type": self.risk_type,
            "risk_name": self.risk_name,
            "reason": self.reason,
            "suggestion": self.suggestion,
            "suggested_clause": self.suggested_clause,
            "rule_code": self.rule_code,
            "source": self.source,
            "marks": list(self.marks),
            "reference_name": self.reference_name,
            "reference_text": self.reference_text,
            "reference_code": self.reference_code,
            "page_number": self.page_number,
            "category": self.category,
            "potential_impact": self.potential_impact,
            "confidence": self.confidence,
            "source_label": self.source_label,
            "risk_id": self.risk_id,
            "contract_id": self.contract_id,
        }

    @classmethod
    def from_store(cls, row: dict) -> "DocFinding":
        return cls(
            finding_id=str(row.get("finding_id") or ""),
            clause_index=int(row.get("clause_index") or 0),
            clause_number=str(row.get("clause_number") or ""),
            clause_text=str(row.get("clause_text") or ""),
            evidence=str(row.get("evidence") or ""),
            level=str(row.get("level") or "MEDIUM"),
            risk_type=str(row.get("risk_type") or ""),
            risk_name=str(row.get("risk_name") or ""),
            reason=str(row.get("reason") or ""),
            suggestion=str(row.get("suggestion") or ""),
            suggested_clause=str(row.get("suggested_clause") or ""),
            rule_code=str(row.get("rule_code") or ""),
            source=str(row.get("source") or "RULE"),
            marks=[str(m) for m in (row.get("marks") or [])],
            reference_name=str(row.get("reference_name") or ""),
            reference_text=str(row.get("reference_text") or ""),
            reference_code=str(row.get("reference_code") or ""),
            # 卡片要显示的字段必须一起存取，否则"从合同库里取出来的那条"会丢信息
            page_number=int(row.get("page_number") or 0),
            category=str(row.get("category") or ""),
            potential_impact=str(row.get("potential_impact") or ""),
            confidence=float(row.get("confidence") or 0.0),
            source_label=str(row.get("source_label") or ""),
            risk_id=int(row.get("risk_id") or 0),
            contract_id=int(row.get("contract_id") or 0),
        )

    @classmethod
    def from_remote_risk(cls, risk: dict, contract_id: int = 0, index: int = 0) -> "DocFinding":
        """把 ContractMind 评审出来的一条风险转成组件侧的结论。

        **文字全部取对方的**（风险名 / 理由 / 建议就是"它评估后的说明"），
        只用 `evidence` 去屏幕上找原文位置——这正是用户要的
        "后台评估后的法律风险及其说明，组件框选出对应原文并展开说明"。
        """
        rtype = str(risk.get("risk_type") or "")
        name = str(risk.get("risk_name") or "") or rtype
        evidence = str(risk.get("evidence") or "")
        clause = str(risk.get("clause_number") or "")
        provider = str(risk.get("provider") or "")
        raw_source = str(risk.get("source") or "")
        # 展示用来源：对方的 provider=rule 就是"企业规则"（面板上是这么写的），
        # 其余按对方给的 provider/source 原样显示，编不出来就不显示。
        if provider == "rule" or raw_source.upper() == "RULE":
            source_label = "企业规则"
        else:
            source_label = provider or raw_source
        try:
            confidence = float(risk.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        return cls(
            finding_id=f"CM{contract_id}:{risk.get('id') or index}",
            clause_index=index,
            clause_number=clause,
            clause_text=str(risk.get("original_clause") or evidence),
            evidence=evidence or str(risk.get("original_clause") or ""),
            level=str(risk.get("risk_level") or "MEDIUM").upper(),
            risk_type=rtype,
            risk_name=name,
            reason=str(risk.get("reason") or ""),
            suggestion=str(risk.get("suggestion") or ""),        # 修改方向（指路）
            suggested_clause=str(risk.get("suggested_clause") or ""),   # 可直接替换的条款
            rule_code=str(risk.get("matched_rule") or ""),
            source="CONTRACTMIND",
            page_number=int(risk.get("page_number") or 0),
            category=str(risk.get("category") or ""),
            potential_impact=str(risk.get("potential_impact") or ""),
            confidence=confidence,
            source_label=source_label,
            risk_id=int(risk.get("id") or 0),
            contract_id=int(risk.get("contract_id") or contract_id or 0),
        )


# --------------------------------------------------------------------------- 合同库

STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS doc_library (
    fingerprint TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    format INTEGER NOT NULL,
    title TEXT DEFAULT '',
    path TEXT DEFAULT '',
    hits INTEGER DEFAULT 0,
    findings TEXT NOT NULL,
    scanned_at REAL NOT NULL,
    reused INTEGER DEFAULT 0,
    archived_id INTEGER DEFAULT 0,
    archived_at REAL DEFAULT 0,
    PRIMARY KEY (fingerprint, rules_version, format)
);
CREATE INDEX IF NOT EXISTS ix_lib_scanned ON doc_library(scanned_at DESC);

CREATE TABLE IF NOT EXISTS doc_remote (
    fingerprint TEXT PRIMARY KEY,
    contract_id INTEGER DEFAULT 0,
    title TEXT DEFAULT '',
    hits INTEGER DEFAULT 0,
    findings TEXT NOT NULL,
    fetched_at REAL NOT NULL
);
"""


class FindingLibrary:
    """按"文档指纹 + 规则版本"持久保存文档级结论——这就是用户说的「合同库」。

    行为：
      * 打开**没识别过**的合同 → 扫一遍，然后把结论**入库**；
      * 打开**识别过**的合同（同一份文本、规则没变）→ 直接从库里取，不再重扫；
      * 规则版本变了（同步了 ContractMind 新规则库）→ 旧记录不再命中，自动重扫并覆盖。

    为什么要"规则版本"这一维：结论是"这份文本 × 这套规则"的产物，规则换了结论就过期了。
    离线/异常一律**不抛**：库不可用时退化成"每次都扫"，不影响主功能。
    """

    def __init__(self, path: Path | None = None):
        self.path = path or (config.STORAGE_DIR / "doc_library.db")
        self.ok = False
        self.hits = 0
        self.writes = 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._session() as conn:
                conn.executescript(STORE_SCHEMA)
                self._migrate(conn)
            self.ok = True
        except Exception:
            self.ok = False

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """老库补列：`CREATE TABLE IF NOT EXISTS` 不会给已存在的表加字段。"""
        have = {row[1] for row in conn.execute("PRAGMA table_info(doc_library)")}
        for column, ddl in (("archived_id", "ALTER TABLE doc_library ADD COLUMN archived_id INTEGER DEFAULT 0"),
                            ("archived_at", "ALTER TABLE doc_library ADD COLUMN archived_at REAL DEFAULT 0")):
            if column not in have:
                conn.execute(ddl)

    # ------------------------------------------------------------------ 后台评审结论
    # ContractMind 评审出来的风险清单按**文档指纹**存在这里：
    # 归档 → 后台评审 → 把结论按指纹存下来 → 屏幕上就按这些结论去框原文。
    # 存下来还带来一个好处：明天再打开同一份合同，不用等后台重跑也能直接显示。
    def put_remote(self, fingerprint: str, contract_id: int, findings: list[DocFinding],
                   title: str = "") -> bool:
        if not self.ok or not fingerprint:
            return False
        try:
            payload = json.dumps([f.to_store() for f in findings], ensure_ascii=False)
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO doc_remote (fingerprint, contract_id, title, hits, findings, fetched_at) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(fingerprint) DO UPDATE SET "
                    "contract_id=excluded.contract_id, title=excluded.title, hits=excluded.hits, "
                    "findings=excluded.findings, fetched_at=excluded.fetched_at",
                    (fingerprint, int(contract_id), title, len(findings), payload, time.time()),
                )
            return True
        except Exception:
            return False

    def get_remote(self, fingerprint: str) -> list[DocFinding]:
        """取某份文档的**后台评审结论**（没有就返回空）。"""
        if not self.ok or not fingerprint:
            return []
        try:
            with self._session() as conn:
                row = conn.execute("SELECT findings FROM doc_remote WHERE fingerprint=?",
                                   (fingerprint,)).fetchone()
        except Exception:
            return []
        if row is None:
            return []
        try:
            rows = json.loads(row[0])
        except Exception:
            return []
        return [DocFinding.from_store(r) for r in rows if isinstance(r, dict)]

    def remote_info(self, fingerprint: str) -> dict:
        if not self.ok or not fingerprint:
            return {}
        try:
            with self._session() as conn:
                row = conn.execute(
                    "SELECT contract_id, hits, fetched_at FROM doc_remote WHERE fingerprint=?",
                    (fingerprint,)).fetchone()
        except Exception:
            return {}
        if row is None:
            return {}
        return {"contract_id": int(row[0] or 0), "hits": int(row[1] or 0),
                "fetched_at": float(row[2] or 0)}

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def _session(self):
        """`with sqlite3.connect(...)` 只提交事务、**不关连接**——每次都漏一个句柄，
        库文件还会一直被锁住。这里显式关。"""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def get(self, fingerprint: str, rules_version: str) -> list[DocFinding] | None:
        if not self.ok or not fingerprint:
            return None
        try:
            with self._session() as conn:
                row = conn.execute(
                    "SELECT findings FROM doc_library "
                    "WHERE fingerprint=? AND rules_version=? AND format=?",
                    (fingerprint, rules_version, STORE_FORMAT),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "UPDATE doc_library SET reused = reused + 1 "
                    "WHERE fingerprint=? AND rules_version=? AND format=?",
                    (fingerprint, rules_version, STORE_FORMAT),
                )
        except Exception:
            return None
        try:
            rows = json.loads(row[0])
        except Exception:
            return None
        self.hits += 1
        return [DocFinding.from_store(r) for r in rows if isinstance(r, dict)]

    def put(self, fingerprint: str, rules_version: str, findings: list[DocFinding],
            title: str = "", path: str = "") -> bool:
        if not self.ok or not fingerprint:
            return False
        try:
            payload = json.dumps([f.to_store() for f in findings], ensure_ascii=False)
            with self._session() as conn:
                archived = conn.execute(
                    "SELECT archived_id, archived_at FROM doc_library "
                    "WHERE fingerprint=? AND archived_id>0 ORDER BY archived_at DESC LIMIT 1",
                    (fingerprint,),
                ).fetchone() or (0, 0)
                conn.execute(
                    "INSERT INTO doc_library "
                    "(fingerprint, rules_version, format, title, path, hits, findings, scanned_at, reused, archived_id, archived_at) "
                    "VALUES (?,?,?,?,?,?,?,?,0,?,?) "
                    "ON CONFLICT(fingerprint, rules_version, format) DO UPDATE SET "
                    "title=excluded.title, path=excluded.path, hits=excluded.hits, "
                    "findings=excluded.findings, scanned_at=excluded.scanned_at",
                    (fingerprint, rules_version, STORE_FORMAT, title, path,
                     len(findings), payload, time.time(), archived[0], archived[1]),
                )
            self.writes += 1
            return True
        except Exception:
            return False

    def docs(self, limit: int = 8) -> list[dict]:
        """最近入库的合同（给面板显示"合同库"用）。"""
        if not self.ok:
            return []
        try:
            with self._session() as conn:
                rows = conn.execute(
                    "SELECT fingerprint, title, path, hits, rules_version, scanned_at, reused, archived_id "
                    "FROM doc_library ORDER BY scanned_at DESC LIMIT ?", (max(1, limit),),
                ).fetchall()
        except Exception:
            return []
        return [{"fingerprint": r[0] or "", "title": r[1] or "", "path": r[2] or "",
                 "hits": int(r[3] or 0), "rules_version": r[4] or "",
                 "scanned_at": float(r[5] or 0), "reused": int(r[6] or 0),
                 "archived_id": int(r[7] or 0)} for r in rows]

    def count(self) -> int:
        if not self.ok:
            return 0
        try:
            with self._session() as conn:
                return int(conn.execute("SELECT COUNT(*) FROM doc_library").fetchone()[0])
        except Exception:
            return 0

    # ------------------------------------------------------------------ 归档记录
    # "打开即自动归档"必须**同一份只上传一次**：指纹 → 对方 contract_id 记在这里，
    # 之后每轮扫描都只是查一下，不会再上传。
    def archived_id(self, fingerprint: str, rules_version: str) -> int:
        if not self.ok or not fingerprint:
            return 0
        try:
            with self._session() as conn:
                row = conn.execute(
                    "SELECT archived_id FROM doc_library "
                    "WHERE fingerprint=? AND archived_id>0 ORDER BY archived_at DESC LIMIT 1",
                    (fingerprint,),
                ).fetchone()
                return int(row[0] or 0) if row else 0
        except Exception:
            return 0

    def mark_archived(self, fingerprint: str, rules_version: str, contract_id: int,
                      title: str = "", path: str = "") -> bool:
        """记下"这份已经归档到 ContractMind 了"。没有匹配行时补一条占位行。"""
        if not self.ok or not fingerprint:
            return False
        try:
            with self._session() as conn:
                cur = conn.execute(
                    "UPDATE doc_library SET archived_id=?, archived_at=? "
                    "WHERE fingerprint=? AND rules_version=? AND format=?",
                    (int(contract_id), time.time(), fingerprint, rules_version, STORE_FORMAT),
                )
                if cur.rowcount == 0:
                    conn.execute(
                        "INSERT INTO doc_library "
                        "(fingerprint, rules_version, format, title, path, hits, findings, "
                        " scanned_at, reused, archived_id, archived_at) "
                        "VALUES (?,?,?,?,?,0,'[]',?,0,?,?)",
                        (fingerprint, rules_version, STORE_FORMAT, title, path,
                         time.time(), int(contract_id), time.time()),
                    )
            return True
        except Exception:
            return False

    def close(self) -> None:
        """让测试/退出时能删掉库文件（WAL 下连接不关会锁住文件）。"""
        self.ok = False


class DocumentScanner:
    """把"整份文档 → 风险清单"这件事做成一次性、可缓存的步骤。"""

    def __init__(self, rule_set: RuleSet | None = None, max_findings: int = 40,
                 library: FindingLibrary | None = None):
        self.rule_set = rule_set or load_rules()
        self.max_findings = max_findings
        self.library = library if library is not None else FindingLibrary()
        self._cache_key: str = ""
        self._cache: list[DocFinding] = []
        self.scans = 0
        # 上一次结论是从哪儿来的：library（合同库里已有）/ scan（本轮新识别）/ contractmind（后台评审结论）
        self.last_source = ""
        self.last_fingerprint = ""
        # 已经换成"后台结论"的那份文档指纹（避免每轮重复替换）
        self.last_remote_id = ""
        # 屏幕上是 ContractMind 自己的合同页时，上层会告诉我们"这页是哪一号合同"，
        # 这里就通过这个回调直接取该合同的后台结论（见 findings_for(contract_id=...)）
        self.remote_resolver = None
        self._remote_contract: dict[str, int] = {}
        self._remote_cache: dict[tuple[str, int], tuple[float, list[DocFinding] | None]] = {}
        # "按正文认领合同"：库里没有后台结论时，拿正文去后台比对（WPS 里打开的合同
        # 可能是在网页上传的，指纹对不上，但正文是同一份）。回调签名 (text) -> (cid, score, note)
        self.contract_matcher = None
        self._match_tried: dict[str, float] = {}
        self.last_match_note = ""
        self.last_remote_contract = 0

    # ------------------------------------------------------------------ 对外
    @property
    def version(self) -> str:
        return getattr(self.rule_set, "version", "")

    def findings_for(self, text: str, extra: list[DocFinding] | None = None,
                     title: str = "", path: str = "", persist: bool = True,
                     contract_id: int | None = None) -> list[DocFinding]:
        """按文档文本取结论清单。

        顺序（这就是用户要的"合同库"行为）：
          0. **指定了合同号**（屏幕上就是 ContractMind 的合同页面）→ 直接采用该合同的后台结论，
             这是"组件就着系统来"的最强形式：系统说几条就是几条，本地不再自己猜；
          1. 本进程内同一份文本 → 直接返回（最快）；
          2. **合同库**里有「同一指纹 + 同一规则版本」的记录 → 取出来直接用（不重扫）；
          3. 都没有 → 扫一遍，然后**入库**，下次打开同一份就不必再扫。
        规则版本变了会让第 2 步失效（结论过期就重算），这是有意的。

        `persist=False` 时跳过入库：**只有拿到真实正文才入库**。屏幕累积文本是逐帧长出来的
        （网页/PDF 还没滚完时一直变），拿它当键会给同一份文件堆出一串重复记录，
        而且空文档时累积到的其实是窗口界面文字，入库毫无意义。
        """
        key = self._key(text)
        self.last_remote_contract = 0
        # 本地归档的精确指纹优先于正文相似度，避免相似模板认领到其他合同。
        remote_info = self.library.remote_info(key) if key else {}
        exact_id = (self.library.archived_id(key, str(self.version or ""))
                    or int(remote_info.get("contract_id") or 0)) if key else 0
        contract_id = contract_id or exact_id
        if exact_id:
            self.last_match_note = f"精确归档指纹对应合同 #{exact_id}"
        if contract_id:
            remote = self._remote_for_contract(int(contract_id), key, title)
            if remote is not None:
                self._cache_key, self._cache = key, remote
                self.last_remote_id = key
                self.last_fingerprint = key
                self.last_remote_contract = int(contract_id)
                self.last_source = "contractmind"
                return remote
        # 「按正文认领合同」：库里没有后台结论时，先问系统"这份是不是我已经归档过的某一份"。
        # 典型场景：合同是在 ContractMind 网页里上传的，之后在 WPS 里打开同一份文件——
        # 文件指纹对不上（网页解析的正文 vs COM 读到的正文），但正文内容是一致的。
        # 匹配到就直接采用它的后台结论，而不是自己按规则再猜一遍（用户要求"就着系统来"）。
        matched = self._match_contract(text, key) if key and not contract_id and not remote_info else 0
        if matched:
            remote = self._remote_for_contract(matched, key, title)
            if remote is not None:
                self._cache_key, self._cache = key, remote
                self.last_remote_id = key
                self.last_fingerprint = key
                self.last_remote_contract = int(matched)
                self.last_source = "contractmind"
                return remote
        # 空列表也是已完成审核的有效结果。元信息区分“零风险”和“没有结果”。
        if remote_info:
            remote = self.library.get_remote(key)
            self._cache_key, self._cache = key, remote
            self.last_remote_id = self.last_fingerprint = key
            self.last_remote_contract = int(remote_info.get("contract_id") or 0)
            self.last_source = "contractmind"
            return remote
        if key and key == self._cache_key:
            self.last_source = "memory"
            # 后台结论可能在缓存之后才到（归档完才有），所以每轮都查一下库；
            # 库里有了就用对方的，并且让上层知道"这轮换成了后台结论"。
            remote = self.library.get_remote(key)
            if remote and self.last_remote_id != key:
                self.last_remote_id = key
                self._cache = remote
                self.last_source = "contractmind"
                return remote
            return self._cache

        rules_version = str(self.version or "")
        if key:
            stored = self.library.get(key, rules_version)
            if stored is not None:
                # 这份文档归档过、后台已有结论 → 直接用对方的结论来框原文
                remote = self.library.get_remote(key)
                if remote:
                    self._cache_key, self._cache = key, remote
                    self.last_remote_id = key
                    self.last_source = "contractmind"
                    self.last_fingerprint = key
                    self.scans += 1
                    return remote
                self._cache_key, self._cache = key, stored
                self.last_source = "library"
                self.last_fingerprint = key
                self.scans += 1
                return stored

        result = self._scan(text)
        if extra:
            result.extend(extra)
            result.sort(key=lambda f: (LEVEL_ORDER.get(f.level, 9), f.clause_index))
            result = result[: self.max_findings]
        self._cache_key = key
        self._cache = result
        self.last_source = "scan"
        self.last_fingerprint = key
        self.scans += 1
        if key and persist:
            self.library.put(key, rules_version, result, title=title, path=path)
        return result

    def cached(self) -> list[DocFinding]:
        return self._cache

    # ------------------------------------------------- 按合同号取后台结论（就着系统来）
    def _match_contract(self, text: str, key: str) -> int:
        """拿正文去后台认领合同，返回合同号（认不出返回 0）。

        代价控制：
          * 只对**够长**的正文尝试（碎片文本没意义，还会误判）；
          * 同一个指纹失败了 5 分钟内不重试（屏幕累积文本会一直变，不控住会不停发请求）；
          * 任何异常都安静返回 0，退回本地规则，绝不影响框选主功能。
        """
        if self.contract_matcher is None or not key:
            return 0
        if key in self._remote_contract:
            return self._remote_contract[key]
        if len(_norm(text)) < 300:                 # 太短不比：网页碎片、半屏截图都可能比出奇怪结果
            return 0
        import time as _time

        last = self._match_tried.get(key, 0.0)
        if last and _time.time() - last < 300.0:
            return 0
        self._match_tried[key] = _time.time()
        if len(self._match_tried) > 500:           # 别无限长
            for k in list(self._match_tried)[:250]:
                self._match_tried.pop(k, None)
        try:
            cid, _score, note = self.contract_matcher(text)
        except Exception:
            return 0
        self.last_match_note = note or ""
        if not cid:
            return 0
        self.last_match_note = f"{self.last_match_note}（按正文认领，采用其后台结论）"
        return int(cid)

    def _remote_for_contract(self, contract_id: int, key: str, title: str) -> list[DocFinding] | None:
        """指定合同号时，直接拿该合同的后台结论（并记住指纹→合同号，避免重复拉取）。"""
        if self.remote_resolver is None:
            return None
        cache_id = (key, int(contract_id))
        cached = self._remote_cache.get(cache_id)
        ttl = 30.0 if cached and cached[1] is not None else 5.0
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]
        try:
            findings = self.remote_resolver(contract_id)
        except Exception:
            return None
        self._remote_cache[cache_id] = (time.monotonic(), findings)
        if findings is None:
            return None
        findings = list(findings)
        self.last_remote_contract = int(contract_id)
        if key:
            self._remote_contract[key] = contract_id
            try:
                self.library.put_remote(key, contract_id, findings, title=title)
            except Exception:
                pass
        if len(self._remote_cache) > 200:
            self._remote_cache.pop(next(iter(self._remote_cache)))
        return findings

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _key(text: str) -> str:
        norm = _norm(text)
        if len(norm) < 40:
            return ""
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

    def _scan(self, text: str) -> list[DocFinding]:
        segments = context.segment_document(text)
        out: list[DocFinding] = []
        rules = [r for r in self.rule_set.rules if r.enabled]
        for seg in segments:
            body = (seg.text or "").strip()
            if len(_norm(body)) < MIN_SEGMENT_CHARS:
                continue
            per_type: dict[str, DocFinding] = {}
            for rule in rules:
                if rule.applicable_processes:
                    continue                      # 文档级筛选不做进程限定（屏幕上再判断）
                ok, token = rule.match(body)
                if not ok:
                    continue
                risk_type = rule.risk_type or canonical_risk_type(rule.name, rule.name)
                # 理由与建议：**ContractMind 的覆盖文字优先**，它没给该类型才用我们自己的文案；
                # 关键词标记优先用对方给的"证据关键词"（取原文里真的出现的那些）。
                our_reason = (f"命中规则 {rule.code}：关键词「{token}」出现在本条款"
                              + (f"（{rule.condition_description}）" if rule.condition_description else ""))
                signals = [s for s in taxonomy.evidence_signals_for(risk_type) if s and s in body]
                marks = signals or ([token] if token else [])
                # 标准条款匹配只认 ContractMind 的词汇：用它的证据关键词（含类型级的完整清单），
                # 不用"我们规则里的关键词"兜底——那是我们的话术，会把参考条文带偏
                # （例：无限责任条款里的规则关键词「承担全部赔偿责任」会把人引到「违约责任」，
                #  而该风险真正该参考的是对方「责任上限」条文）。
                ref = standards.reference_for(
                    risk_type=risk_type,
                    risk_name=rule.risk_name or risk_name_of(risk_type),
                    marks=signals,
                    clause_text=body,
                    signals=list(taxonomy.evidence_signals_for(risk_type)),
                )
                finding = DocFinding(
                    finding_id=f"{rule.code}:{seg.index}",
                    clause_index=seg.index,
                    clause_number=seg.clause_number or seg.title or "",
                    clause_text=body,
                    evidence=self._evidence(body, token),
                    level=rule.default_level,
                    risk_type=risk_type,
                    risk_name=rule.risk_name or risk_name_of(risk_type),
                    reason=taxonomy.reason_for(risk_type, our_reason),
                    suggestion=taxonomy.suggestion_for(risk_type, rule.suggestion_template or ""),
                    rule_code=rule.code,
                    marks=marks,
                    reference_name=ref[0] if ref else "",
                    reference_text=ref[1] if ref else "",
                    reference_code=ref[2] if ref else "",
                )
                old = per_type.get(risk_type)
                if old is None or LEVEL_ORDER.get(finding.level, 9) < LEVEL_ORDER.get(old.level, 9):
                    per_type[risk_type] = finding
            out.extend(per_type.values())

        out.sort(key=lambda f: (LEVEL_ORDER.get(f.level, 9), f.clause_index))
        return out[: self.max_findings]

    @staticmethod
    def _evidence(clause: str, token: str) -> str:
        """挑一段适合在屏幕上定位的原文。

        优先"关键词所在的那一行"（屏幕上一行就是一段可见文本，最好匹配）；
        关键词找不到就退回条款开头。
        """
        text = (clause or "").strip()
        if not text:
            return ""
        lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
        if token:
            for line in lines:
                if token in line:
                    return _clip(line, MAX_EVIDENCE)
        for line in lines:
            if len(_norm(line)) >= 10:
                return _clip(line, MAX_EVIDENCE)
        return _clip(text, MAX_EVIDENCE)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit]
