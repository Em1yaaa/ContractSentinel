"""ContractMind 同步服务层（组件内可直接调用；离线安全、绝不改对方任何文件）。

定位：ContractMind 是服务端主体，组件是它的桌面延伸。所以这里**不重造**对方已有的功能，
而是把它的能力接到组件里：状态、规则快照、taxonomy 快照、合同归档与评审、反馈回传。

设计约束：
  * 所有网络调用都会**优雅失败**（后端没起时只返回失败原因，不影响框选主功能）；
  * 凭据只作为参数传入、只存内存，不落盘、不打印；
  * 只调对方**公开 HTTP 接口**；`sync_taxonomy` 只读它的源码导出快照。
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, paths, rules as rules_mod, syspage, taxonomy
from .contractmind import ContractMindClient, ContractMindConfig, ContractMindError
from .decisions import DecisionStore

ROOT = Path(__file__).resolve().parent.parent
RISK_MAP_PATH = config.STORAGE_DIR / "contractmind_risk_map.json"

# 对方 `schemas/domain.py` 的 `Level = Literal["HIGH","MEDIUM","LOW"]`：
# `corrected_risk_level` 是枚举，本地等级（如 "高"/"中"）必须先规范化，否则会被 422 挡回来。
CM_LEVELS = ("HIGH", "MEDIUM", "LOW")
# 对方 `FeedbackInput` 的字段长度上限（超了会被 422 挡回来）
CM_COMMENT_MAX = 2000
CM_RISK_TYPE_MAX = 80
CM_SUGGESTION_MAX = 5000

# 对方 `Contract.status` 的终态（实读 `models/entities.py` 与 `api/contracts.py` 的赋值）
DONE_CONTRACT_STATES = ("COMPLETED", "FAILED")
# 对方 `ReviewTask.status` 的终态
DONE_TASK_STATES = ("COMPLETED", "FAILED", "SUCCESS", "DONE")


@dataclass
class SyncStatus:
    reachable: bool = False
    logged_in: bool = False
    base_url: str = ""
    rule_source: str = "builtin"
    rule_count: int = 0
    rule_version: str = ""
    standard_clauses: int = 0
    taxonomy_source: str = ""
    standards_count: int = 0
    pending_feedback: int = 0
    contracts: int = -1
    message: str = ""
    checked_at: float = 0.0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "reachable": self.reachable, "logged_in": self.logged_in, "base_url": self.base_url,
            "rule_source": self.rule_source, "rule_count": self.rule_count,
            "rule_version": self.rule_version, "standard_clauses": self.standard_clauses,
            "taxonomy_source": self.taxonomy_source, "standards_count": self.standards_count,
            "pending_feedback": self.pending_feedback,
            "contracts": self.contracts, "message": self.message, "checked_at": self.checked_at,
            "extra": self.extra,
        }


def _rule_snapshot_info() -> tuple[str, int, str]:
    try:
        rule_set = rules_mod.load_rules()
        return rule_set.source, rule_set.count, rule_set.version
    except Exception:
        return "builtin", 0, ""


def _canonical(value: str, name: str = "") -> str:
    """把两边给的 risk_type / risk_name 归一到 canonical key（含对方别名表）。

    必须归一：对方的评审结论里 `risk_type` 可能写成别名（`UNEQUAL_LIABILITY`、
    `MISSING_DISPUTE`、`UNCLEAR_IP`…），也可能只给了中文 `risk_name`
    （别名表里有整句话，如「整体权利义务严重失衡」），而本地清单用的是 canonical key；
    不归一就会出现"远端有这条风险、本地也有这条风险，但就是配不上"，
    结果是反馈被静默跳过。
    """
    raw = str(value or "").strip()
    key = taxonomy.canonical_risk_type(raw, str(name or ""))
    if key:
        return key
    return raw.upper()


def build_risk_map(local_findings: list[dict], remote_risks: list[dict]) -> dict[str, int]:
    """本地清单 + 远端风险条目 → hit_id → risk_id 映射（**唯一**实现）。

    只按 `risk_type` 对齐、不猜位置：同一类型出现多次时按出现顺序一一对应；
    数量不同则少的一方不被强行补全（宁缺勿错）。
    `scripts/archive_contract.py` 与 `ContractMindSync.build_risk_map` 都调它。
    """
    buckets: dict[str, list[int]] = {}
    for risk in remote_risks:
        if not isinstance(risk, dict):
            continue
        rid = risk.get("id") or risk.get("risk_id")
        rtype = _canonical(risk.get("risk_type") or risk.get("type") or "", risk.get("risk_name") or "")
        if rid is None or not rtype:
            continue
        try:
            buckets.setdefault(rtype, []).append(int(rid))
        except (TypeError, ValueError):
            continue
    out: dict[str, int] = {}
    for item in local_findings:
        if not isinstance(item, dict):
            continue
        rtype = _canonical(item.get("risk_type") or "", item.get("risk_name") or "")
        hit_id = str(item.get("hit_id") or "")
        queue = buckets.get(rtype) or []
        if hit_id and queue:
            out[hit_id] = queue.pop(0)
    return out


def _local_hits() -> list[dict]:
    """组件最近一轮的清单（用于建立映射）。"""
    try:
        data = json.loads((config.STORAGE_DIR / "qa" / "last_hits.json").read_text(encoding="utf-8"))
        return list(data.get("hits") or [])
    except Exception:
        return []


def _taxonomy_info() -> str:
    try:
        return taxonomy.cm_loaded_from()
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------- 反馈 payload
# 这里是**唯一**的 payload 构造函数：面板（ContractMindSync.push_feedback）与命令行
# （scripts/sync_feedback.py）都调它。两份实现曾经不一致——命令行那份还在读
# Decision 上根本不存在的 corrected_* 属性，于是永远发不出修正信息。字段名与长度上限
# 以对方 `schemas/domain.py::FeedbackInput` 为准，本地不发明字段。

def load_risk_map(path: Path | None = None) -> dict[str, int]:
    """读 hit_id → risk_id 映射（组件本地文件，不是对方的）。"""
    target = path or RISK_MAP_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    data = dict(data.get("map") or data) if isinstance(data, dict) else {}
    out: dict[str, int] = {}
    for key, value in data.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def feedback_payload(decision) -> dict:
    """一条本地决策 → 对方 `FeedbackInput`。

    接受 = `is_correct: true`，拒绝 = `false`；`comment` 带上风险名与判定理由，
    让对方侧知道"为什么这么判"。`corrected_*` 只在本地**真的有**修正信息时才发
    （`corrected_risk_level` 必须先规范化成对方枚举，否则宁可不发）。
    """
    action = str(getattr(decision, "action", "") or "").lower()
    risk_name = str(getattr(decision, "risk_name", "") or "").strip()
    reason = str(getattr(decision, "reason", "") or "").strip()
    body: dict = {"is_correct": action == "accept"}
    comment = f"{risk_name}｜{reason}".strip("｜") if risk_name else reason
    body["comment"] = comment[:CM_COMMENT_MAX]

    corrected_level = getattr(decision, "corrected_level", None) or getattr(decision, "corrected_risk_level", None)
    if corrected_level:
        # 严格解析：认不出来的等级**不发**，而不是当成 MEDIUM 发出去（宁缺勿错）
        level = taxonomy.parse_level(str(corrected_level))
        if level in CM_LEVELS:
            body["corrected_risk_level"] = level
    corrected_type = getattr(decision, "corrected_risk_type", None)
    if corrected_type:
        body["corrected_risk_type"] = str(corrected_type)[:CM_RISK_TYPE_MAX]
    corrected_suggestion = getattr(decision, "corrected_suggestion", None)
    if corrected_suggestion:
        body["corrected_suggestion"] = str(corrected_suggestion)[:CM_SUGGESTION_MAX]
    return body


def feedback_plan(decisions: list | None = None, path: Path | None = None) -> tuple[list[tuple[str, int, dict]], int]:
    """列出"要回传什么"：`([(hit_id, risk_id, payload)], 跳过条数)`。**不联网**。

    没有 risk_id 映射的条目跳过并计数——绝不猜 id 乱写（宁缺勿错）。
    """
    if decisions is None:
        decisions = DecisionStore().unsynced()
    mapping = load_risk_map(path)
    plan: list[tuple[str, int, dict]] = []
    skipped = 0
    for decision in decisions:
        hit_id = str(getattr(decision, "hit_id", "") or "")
        remote = mapping.get(hit_id)
        if remote is None:
            remote = mapping.get(hit_id.split(":")[0])
        if remote is None:
            skipped += 1
            continue
        plan.append((hit_id, int(remote), feedback_payload(decision)))
    return plan, skipped


class ContractMindSync:
    """组件与 ContractMind 之间的同步门面。"""

    def __init__(self, base_url: str | None = None, risk_map_path: Path | None = None):
        settings = config.Settings.load()
        self.base_url = base_url or settings.sync.contractmind_base_url
        self.client = ContractMindClient(ContractMindConfig(base_url=self.base_url))
        self.decisions = DecisionStore()
        # 映射文件路径可注入：测试必须写到临时路径，否则会把假数据写进真实存储
        # （真发生过：测试的 contract_id=77 / F:/x/合同.docx 污染了 last_contract.json）
        self.risk_map_path = Path(risk_map_path) if risk_map_path else RISK_MAP_PATH
        self.last_error = ""
        self.logged_in = False
        self.username = ""
        self.session_saved = False
        self._status_cache: SyncStatus | None = None
        self._status_ts = 0.0

    # ------------------------------------------------------------------ 状态
    def status(self, refresh: bool = False, ttl_s: float = 30.0) -> SyncStatus:
        """本地状态随时可得；联网部分带 TTL 缓存（面板轮询不会打爆对方接口）。"""
        now = time.time()
        if not refresh and self._status_cache and now - self._status_ts < ttl_s:
            return self._status_cache
        source, count, version = _rule_snapshot_info()
        try:
            from . import standards as standards_mod

            std_count = standards_mod.count()
        except Exception:
            std_count = 0
        st = SyncStatus(
            base_url=self.base_url,
            logged_in=self.logged_in,
            rule_source=source, rule_count=count, rule_version=version,
            taxonomy_source=_taxonomy_info(),
            standards_count=std_count,
            pending_feedback=len(self.decisions.unsynced()),
            checked_at=now,
        )
        health = self.client.health()
        st.reachable = bool(health.get("ok"))
        if st.reachable:
            body = health.get("body") or {}
            st.extra["health"] = body if isinstance(body, dict) else {}
            if self.logged_in:
                try:
                    st.contracts = len(self.client.contracts(limit=200))
                except ContractMindError as exc:
                    st.message = f"合同列表读取失败：{exc}"
                try:
                    server = self.server_overview()
                    if server:
                        st.extra["server"] = server
                except Exception:
                    pass
            st.message = st.message or "服务可达"
        else:
            st.message = f"服务不可达（{health.get('error', '未启动')}）——组件继续用本地快照，功能不受影响"
        self._status_cache, self._status_ts = st, now
        return st

    def login(self, username: str, password: str) -> tuple[bool, str]:
        try:
            token = self.client.login(username, password)
            self.logged_in = True
            self.username = username.strip()
            self._status_cache = None
            # 用 DPAPI 加密保存 token（**不保存密码**），这样重启组件不必重新登录——
            # 「打开合同即自动归档」要无人值守，重启就掉登录等于该功能不存在。
            try:
                from . import credential_store

                if credential_store.save_token(self.base_url, token, username):
                    self.session_saved = True
            except Exception:
                pass
            return True, ("登录成功（已记住登录，重启后自动恢复）" if self.session_saved
                          else "登录成功（仅本次会话；令牌未能保存）")
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def restore_session(self) -> bool:
        """启动时用本地加密 token 恢复登录；token 失效就干净地退回未登录。"""
        try:
            from . import credential_store

            token, username = credential_store.load_token(self.base_url)
        except Exception:
            return False
        if not token:
            return False
        self.client._token = token
        try:
            me = self.client.get("auth/me")
        except Exception:
            self.client._token = None
            self.logged_in = False
            return False
        if not isinstance(me, dict) or not me:
            self.client._token = None
            self.logged_in = False
            return False
        self.logged_in = True
        self.username = str(me.get("username") or username or "")
        self.session_saved = True
        self._status_cache = None
        return True

    def logout(self) -> None:
        try:
            self.client.post("auth/logout")
        except Exception:
            pass
        self.client._token = None
        self.logged_in = False
        self.session_saved = False
        self._status_cache = None
        try:
            from . import credential_store

            credential_store.clear()
        except Exception:
            pass

    # ------------------------------------------------------------------ 规则 / taxonomy 快照
    def pull_rules(self, username: str = "", password: str = "",
                   snapshot_path: Path | None = None) -> tuple[bool, str]:
        """拉取对方规则库 → 本地快照（对方不可达时保留旧快照，绝不覆盖为空）。

        这是**唯一**的规则拉取实现：命令行 `scripts/sync_rules.py` 也走这里，
        避免两套代码对"什么算可用规则"的判断慢慢跑偏。
        """
        if username:
            ok, msg = self.login(username, password)
            if not ok:
                return False, msg
        if not self.logged_in:
            return False, "未登录（需要 ContractMind 账号）"
        try:
            raw = self.client.raw_risk_rules()
            specs = [rules_mod.RuleSpec.from_contractmind(r) for r in raw]
            specs = [r for r in specs if r.code and r.enabled]
            if not specs:
                return False, "远端没有可用规则，保留原快照"
            try:
                standards = self.client.raw_standard_clauses()
            except Exception:
                standards = []
            try:
                system = self.client.system_status()
            except Exception:
                system = {}
            meta = {
                "source": "contractmind", "base_url": self.base_url,
                "rule_count": len(specs), "standard_clause_count": len(standards),
                "system_status": system if isinstance(system, dict) else {},
                "standard_clauses": standards,
            }
            path = rules_mod.save_snapshot(specs, meta=meta,
                                          path=snapshot_path or rules_mod.SNAPSHOT_PATH)
            self._status_cache = None
            std_ok, std_msg = (False, "")
            try:
                std_ok, std_msg = self.sync_standards()
            except Exception:
                pass
            tail = f"；{std_msg}" if std_ok else ""
            return True, f"已拉取 {len(specs)} 条规则（标准条款 {len(standards)} 条）→ {path.name}{tail}"
        except Exception as exc:
            return False, f"拉取失败：{type(exc).__name__}: {exc}"

    def sync_taxonomy(self) -> tuple[bool, str]:
        """只读导出对方 taxonomy 的 8 张表（理由/建议/证据信号以它为准）。"""
        cm_app = paths.app_dir()                  # 路径可配置/自动发现，不写死
        src = cm_app / "risk_engine" / "taxonomy.py"
        if not src.exists():
            return False, f"找不到对方 taxonomy：{src}（请运行 配置ContractMind路径.bat 或设 CONTRACTMIND_ROOT）"
        try:
            if str(cm_app) not in sys.path:
                sys.path.insert(0, str(cm_app))
            from risk_engine import taxonomy as cm_tax  # type: ignore

            names = ("CANONICAL_RISK_NAMES", "RISK_TYPE_ALIASES", "RISK_NAME_ALIASES",
                     "AGGREGATE_RISK_TYPES", "SYSTEMIC_IMBALANCE_TYPES", "RISK_EVIDENCE_SIGNALS",
                     "RISK_REASON_OVERRIDES", "RISK_SUGGESTION_OVERRIDES")
            tables = {}
            for name in names:
                value = getattr(cm_tax, name, None)
                if value is None:
                    continue
                tables[name] = _jsonable(value)
            import hashlib

            payload = {
                "source": str(src),
                "source_sha256_16": hashlib.sha256(src.read_bytes()).hexdigest()[:16],
                "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "note": "ContractMind 为准；只读导出，组件运行时读快照。",
                "tables": tables,
            }
            path = config.STORAGE_DIR / "contractmind_taxonomy.json"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            taxonomy._cm_cache["mtime"] = -1.0        # 让 taxonomy 立刻重读
            self._status_cache = None
            return True, f"已同步 taxonomy {len(tables)} 张表 → {path.name}"
        except Exception as exc:
            return False, f"同步失败：{type(exc).__name__}: {exc}"

    def sync_standards(self) -> tuple[bool, str]:
        """只读导出对方「标准条款库」种子数据 → 本地参考索引（离线也能给出参考条文）。

        对方把标准条款写在 `backend/app/scripts/seed_data.py::STANDARD_DATA` 里，
        字段顺序与它的 `StandardClause` 模型一致；这里**只读源码**，不碰它的数据库与文件。
        """
        cm_app = paths.app_dir()
        src = cm_app / "scripts" / "seed_data.py"
        if not src.exists():
            return False, f"找不到对方标准条款种子数据：{src}"
        try:
            if str(cm_app) not in sys.path:
                sys.path.insert(0, str(cm_app))
            from scripts import seed_data as cm_seed  # type: ignore

            rows = getattr(cm_seed, "STANDARD_DATA", None) or []
            items = []
            for row in rows:
                code, name, category, keywords, kind, required, level, content = row
                items.append({
                    "code": str(code), "name": str(name), "clause_category": str(category),
                    "keywords": [str(k) for k in (keywords or [])], "contract_type": str(kind or "ALL"),
                    "required": bool(required), "risk_level_if_missing": str(level or "MEDIUM"),
                    "standard_text": str(content), "enabled": True,
                })
            if not items:
                return False, "远端种子数据里没有标准条款，保留原索引"
            import hashlib

            payload = {
                "source": str(src),
                "source_sha256_16": hashlib.sha256(src.read_bytes()).hexdigest()[:16],
                "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "note": "ContractMind 标准条款库；只读导出，组件用它做修改建议的参考条文。",
                "standard_clauses": items,
            }
            from . import standards as standards_mod

            path = standards_mod.CACHE_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            standards_mod.load_index(force=True)
            return True, f"已同步标准条款库 {len(items)} 条 → {path.name}"
        except Exception as exc:
            return False, f"同步失败：{type(exc).__name__}: {exc}"

    def contract_summary(self, contract_id: int) -> dict:
        """某份合同的评审摘要：状态 + 风险等级分布（对齐对方 `ContractDetailView` 的结论区）。

        等级口径用对方 `reviews` 返回的 `risk_level` 原值，不做本地翻译，避免两套等级体系。
        """
        if not contract_id:
            return {}
        out: dict = {"contract_id": int(contract_id), "status": "", "task_status": "",
                     "progress": None, "stage": "", "total": 0, "levels": {}}
        try:
            st = self.review_status(contract_id)
            if isinstance(st, dict):
                contract_status, task_status = self.review_state(st)
                out["status"] = contract_status
                out["task_status"] = task_status
                task = st.get("task") if isinstance(st.get("task"), dict) else {}
                out["stage"] = str(task.get("stage_description") or task.get("stage") or "")
                if isinstance(task.get("progress"), int):
                    out["progress"] = task["progress"]
                if not contract_status and not task_status:
                    # 没有终态字段就把原始结构留着，便于排查（不猜）
                    out["raw"] = {k: st[k] for k in list(st)[:6]}
        except Exception:
            pass
        # 风险与缺失条款都算"对方筛出来的东西"，等级分布一起统计
        risks = self.contract_risks(contract_id, limit=500)
        missing = self.missing_clauses(contract_id)
        out["total"] = len(risks)
        out["missing_count"] = len(missing)
        levels: dict[str, int] = {}
        for row in [*risks, *missing]:
            level = str(row.get("risk_level") or "UNKNOWN").upper()
            levels[level] = levels.get(level, 0) + 1
        out["levels"] = levels
        return out

    def contract_risks(self, contract_id: int, limit: int = 20) -> list[dict]:
        """某份合同的风险清单（对齐对方 `ContractDetailView` 的风险条目区）。

        取自 `/contracts/{id}/risks`（对方 `RiskFinding`），**不是 `/reviews`**——
        后者返回的是评审任务历史。字段名用对方的：
        `risk_type` / `risk_name` / `risk_level` / `clause_number` / `evidence` / `reason`。
        本地不重排、不翻译等级。
        """
        if not contract_id:
            return []
        out: list[dict] = []
        for risk in self.client.contract_risks(contract_id)[: max(1, limit)]:
            if not isinstance(risk, dict):
                continue
            rtype = str(risk.get("risk_type") or "")
            conf = risk.get("confidence")
            try:
                conf_f = float(conf) if conf is not None else 0.0
            except (TypeError, ValueError):
                conf_f = 0.0
            out.append({
                "id": risk.get("id") or risk.get("risk_id"),
                "kind": "risk",
                "risk_type": rtype,
                "canonical": _canonical(rtype, str(risk.get("risk_name") or "")),
                "risk_name": str(risk.get("risk_name") or ""),
                "risk_level": str(risk.get("risk_level") or "").upper(),
                "clause_number": str(risk.get("clause_number") or ""),
                "evidence": str(risk.get("evidence") or ""),
                "reason": str(risk.get("reason") or ""),
                "suggestion": str(risk.get("suggestion") or ""),
                # 注意：`suggestion` 是**修改方向**（指路）；`suggested_clause` 才是可直接替换的条款
                # （规则评审时两者内容相同，模型评审时 suggested_clause 是完整条款）
                "suggested_clause": str(risk.get("suggested_clause") or ""),
                # ── 卡片上要显示的、对方"风险条目"里本来就有的信息 ──────────────
                "page_number": int(risk.get("page_number") or 0),
                "potential_impact": str(risk.get("potential_impact") or ""),
                "confidence": conf_f,
                "category": str(risk.get("category") or ""),
                "original_clause": str(risk.get("original_clause") or ""),
                "matched_rule": str(risk.get("matched_rule") or ""),
                "source": str(risk.get("source") or ""),
                "provider": str(risk.get("provider") or ""),
                "model": str(risk.get("model") or ""),
                "review_version": risk.get("review_version"),
                "contract_id": risk.get("contract_id") or contract_id,
            })
        return out

    def missing_clauses(self, contract_id: int, limit: int = 100) -> list[dict]:
        """缺失条款清单（对方 `MissingClause`）。也是"对方筛出来的东西"，要一样看待。

        字段：`name` / `category` / `risk_level` / `reason` / `recommended_clause`。
        对方没有 `risk_type`，所以用 `missing_type` 兜底，canonical 走名称匹配。
        """
        if not contract_id:
            return []
        out: list[dict] = []
        for row in self.client.missing_clauses(contract_id)[: max(1, limit)]:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "")
            raw_type = str(row.get("missing_type") or "")
            # 对方的 `missing_type` 常是通用码（KEY_REQUIRED_MISSING / STANDARD_ITEM_MISSING），
            # 直接拿它当归一键会把「合同变更」「通知送达」这些不同条款**塌成同一个桶**，
            # 对账行里还会显示一个用户看不懂的英文码。所以：
            #   能归一到 canonical 类型的（责任上限/争议解决/不可抗力）就用 canonical；
            #   归不了的就拿**具体名称**当键——名称本身就是人话，而且不会互相塌。
            key = taxonomy.canonical_risk_type(raw_type, name)
            if not key:
                key = name or raw_type
            out.append({
                "id": row.get("id") or row.get("missing_id"),
                "kind": "missing",
                "risk_type": raw_type,
                "canonical": key,
                "risk_name": name,
                "risk_level": str(row.get("risk_level") or "").upper(),
                "clause_number": "",
                "evidence": "",
                "reason": str(row.get("reason") or ""),
                "suggestion": str(row.get("recommended_clause") or ""),
            })
        return out

    def reconcile(self, contract_id: int, local_findings: list[dict] | None = None) -> dict:
        """把"对方的风险清单"与"组件本地清单"对上，指出**对方有而本地没框出来**的那些。

        这是组件作为桌面延伸最该说的一句话：不是重算对方已经算完的东西，
        而是告诉你"屏幕上你看到的清单，比对方评审出来的少了哪些"。
        只按 canonical 类型比较（跟 `build_risk_map` 同一口径），不做位置比对。
        """
        risks = self.contract_risks(contract_id, limit=200)
        missing = self.missing_clauses(contract_id, limit=200)
        remote = [*risks, *missing]
        local = _local_hits() if local_findings is None else local_findings

        def types(rows: list[dict]) -> set[str]:
            out: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                # 优先用上游算好的 `canonical`（缺失条款的键可能是具体名称，不是英文类型码）；
                # 这里若自己拿 risk_type 重算，就会把「合同变更」等又塌回 STANDARD_ITEM_MISSING
                key = str(row.get("canonical") or "") or _canonical(
                    row.get("risk_type") or "", row.get("risk_name") or "")
                if key:
                    out.add(key)
            return out

        remote_types = types(remote)
        local_types = types(local)
        return {
            "remote_total": len(remote),
            "remote_risks": len(risks),
            "remote_missing": len(missing),
            "local_total": len(local),
            "remote_types": sorted(remote_types),
            "local_types": sorted(local_types),
            "missing_local": sorted(remote_types - local_types),   # 对方有、本地没框出来
            "extra_local": sorted(local_types - remote_types),     # 本地有、对方没提
            "matched": sorted(remote_types & local_types),
        }

    def contracts_overview(self, limit: int = 8) -> list[dict]:
        """合同档案（对齐对方 `ContractsView` 的列表）：只取面板要显示的字段。"""
        if not self.logged_in:
            return []
        out: list[dict] = []
        for row in self.client.contracts(limit=limit):
            if not isinstance(row, dict):
                continue
            out.append({
                "id": int(row.get("id") or 0),
                "name": str(row.get("name") or row.get("filename") or ""),
                "status": str(row.get("status") or ""),
                "risk_score": row.get("risk_score"),
                "risk_count": row.get("risk_count"),
                "created_at": str(row.get("created_at") or ""),
            })
        return out

    def server_overview(self) -> str:
        """服务端一行摘要（对齐对方 `DashboardView` + `ComputeDashboardView`）。"""
        if not self.logged_in:
            return ""
        parts: list[str] = []
        try:
            stats = self.client.get("dashboard/statistics") or {}
            if isinstance(stats, dict) and stats:
                chunks = [f"合同 {stats.get('total_contracts', '?')}"
                          f"（完成 {stats.get('completed', '?')}）",
                          f"风险 {stats.get('total_risks', '?')} 项",
                          f"均分 {stats.get('average_risk_score', '?')}"]
                parts.append(" · ".join(chunks))
        except Exception:
            pass
        try:
            llm = self.client.llm_status() or {}
            if isinstance(llm, dict) and llm:
                # 对方 `/llm/status` 返回的是 `health_check()`：
                # {"status": "CONNECTED"|"NOT_CONFIGURED"|"ERROR", "provider", "model", "detail", ...}
                # 没有 available/ready/ok 这些键——读它们只会永远拿到 None，
                # 于是"模型不可用"这个提示永远不显示。
                model = str(llm.get("model") or llm.get("model_name") or "")
                status = str(llm.get("status") or "").upper()
                ok = status in ("", "CONNECTED")
                hint = "" if ok else f"（{status or '不可用'}）"
                parts.append(f"模型 {model or '未配置'}{hint}")
        except Exception:
            pass
        return "　".join(p for p in parts if p)

    # ------------------------------------------------------------------ 合同归档 / 评审
    def archive_contract(self, file_path: str, review: bool = True) -> tuple[bool, str, int]:
        if not self.logged_in:
            return False, "未登录（需要 ContractMind 账号）", 0
        try:
            data = self.client.upload_contract(file_path)
            cid = int((data or {}).get("id") or (data or {}).get("contract_id") or 0)
            if not cid:
                return False, f"上传成功但没拿到 contract_id：{str(data)[:160]}", 0
            if review:
                self.client.trigger_review(cid)
            self._status_cache = None
            return True, f"已归档（contract_id={cid}{'，已触发评审' if review else ''}）", cid
        except Exception as exc:
            return False, f"归档失败：{type(exc).__name__}: {exc}", 0

    def review_status(self, contract_id: int) -> dict:
        try:
            return self.client.review_status(contract_id)
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def review_state(status_body: dict) -> tuple[str, str]:
        """解析对方 `GET /contracts/{id}/review-status` 的**真实**结构。

        对方返回的是（实读 `api/contracts.py::review_status`）：

            {"contract_status": "...", "warnings": [...], "task": {...} | null}

        其中 `task.status` 是评审任务状态（`PENDING/RUNNING/COMPLETED/FAILED`），
        `contract_status` 是合同状态（`UPLOADED/PARSING/PARSED/ANALYZING/COMPLETED/FAILED`）。

        以前这里（以及 CLI 的轮询）读的是 `status` / `state` —— 这两个键**根本不存在**，
        于是"评审完成"永远认不出来：面板一直显示"未知"，CLI 的 `--wait` 每次都白等满整个超时。

        返回 `(合同状态, 任务状态)`，两者都可能为空串。
        """
        if not isinstance(status_body, dict):
            return "", ""
        contract_status = str(status_body.get("contract_status") or "").upper()
        task = status_body.get("task")
        task_status = str((task or {}).get("status") or "").upper() if isinstance(task, dict) else ""
        # 兼容少数口径：只有当对方确实给了 status/state 时才采纳（老接口或代理层）
        legacy = str(status_body.get("status") or status_body.get("state") or "").upper()
        if not contract_status and legacy:
            contract_status = legacy
        return contract_status, task_status

    @staticmethod
    def review_done(status_body: dict) -> bool:
        """评审是否已经结束（完成或失败）。"""
        contract_status, task_status = ContractMindSync.review_state(status_body)
        return (contract_status in DONE_CONTRACT_STATES) or (task_status in DONE_TASK_STATES)

    @staticmethod
    def review_failed(status_body: dict) -> bool:
        contract_status, task_status = ContractMindSync.review_state(status_body)
        return (contract_status == "FAILED") or (task_status == "FAILED")

    def contract_clauses(self, contract_id: int) -> list[dict]:
        """某份合同解析后的条款（对方「合同原文」栏的内容）。"""
        if not contract_id:
            return []
        try:
            return self.client.contract_clauses(int(contract_id))
        except Exception:
            return []

    def clause_corpus(self, refresh: bool = False, ttl_s: float = 600.0) -> dict[int, str]:
        """{合同号: 该合同所有条款文本}，用于"屏幕上这份是后台哪一号合同"的比对。

        按 TTL 缓存：清单变化不频繁，没必要每轮都拉。任何异常都退化成"用上次的缓存/空"，
        绝不让它影响框选主功能。
        """
        now = time.time()
        cached = getattr(self, "_corpus_cache", None)
        if (not refresh and cached is not None
                and now - cached.get("at", 0.0) <= ttl_s
                and cached.get("corpus")):
            return cached["corpus"]
        corpus: dict[int, str] = {}
        try:
            rows = self.contracts_overview()
            for row in rows:
                cid = row.get("id")
                if not cid:
                    continue
                texts = []
                for c in self.contract_clauses(int(cid)):
                    if not isinstance(c, dict):
                        continue
                    for key in ("text", "content", "clause_text", "original_text", "body"):
                        val = c.get(key)
                        if isinstance(val, str) and val.strip():
                            texts.append(val.strip())
                            break
                if texts:
                    corpus[int(cid)] = "\n".join(texts)
        except Exception:
            corpus = {}
        if corpus:
            self._corpus_cache = {"at": now, "corpus": corpus}
            return corpus
        return (cached or {}).get("corpus") or {}

    def match_contract_by_text(self, text: str, min_score: float = 0.45):
        """屏幕上这段原文对应后台哪一号合同？返回 (合同号|None, 分数, 说明)。"""
        try:
            # 后端不可达时别去发请求：宁可这一轮用本地结论，也不让挂死的后端拖住分析线程
            if not self.status().reachable:
                return None, 0.0, "ContractMind 后端不可达（本轮用本地结论）"
        except Exception:
            pass
        corpus = self.clause_corpus()
        if not corpus:
            return None, 0.0, "拿不到后台条款文本（未登录/后端不可达）"
        cid, score = syspage.match_contract(text, corpus, min_score=min_score)
        if cid is None:
            return None, score, f"与 {len(corpus)} 份合同都比过，最高相似度 {score:.2f}（未达阈值）"
        return cid, score, f"与合同 #{cid} 相似度 {score:.2f}"

    def findings_for_contract(self, contract_id: int, evidence_only: bool = True) -> list | None:
        """把某份合同的后台结论转成可直接框选的 DocFinding（不落库）。"""
        from .docscan import DocFinding

        # 不可用/尚未审核与“完成审核且无风险”必须区分。前者返回 None，
        # 让文档扫描继续使用本地结论，不能用一个空清单抹掉所有本地标注。
        if not self.logged_in:
            return None
        try:
            state = self.client.review_status(int(contract_id))
            contract_state, task_state = self.review_state(state)
            if contract_state != "COMPLETED" and task_state not in ("COMPLETED", "SUCCESS", "DONE"):
                return None
            risks = self.client.contract_risks(int(contract_id))
        except Exception:
            return None
        out = []
        for i, r in enumerate(risks):
            f = DocFinding.from_remote_risk(r, int(contract_id), i)
            if evidence_only and not (f.evidence or "").strip():
                continue
            out.append(f)
        return out

    # ------------------------------------------------ 卡片上的"正确/误报/修正"与"询问 AI"
    def send_risk_feedback(self, risk_id: int, is_correct: bool, *, risk_name: str = "",
                           reason: str = "", corrected_risk_level: str = "",
                           comment: str = "") -> tuple[bool, str]:
        """单条风险的反馈（组件卡片上的三个按钮走这里）。

        与 `push_feedback()` **共用同一份 payload 实现**（`feedback_payload`）：
        字段名、长度上限、等级规范化都只有一处，不会出现"卡片发的和面板发的不一样"。
        """
        if not risk_id:
            return False, "这条不是 ContractMind 的结论，无法回传"
        if not self.logged_in:
            return False, "未登录（需要 ContractMind 账号）"
        from types import SimpleNamespace

        pseudo = SimpleNamespace(
            action="accept" if is_correct else "reject",
            risk_name=risk_name,
            reason=reason,
            corrected_risk_level=corrected_risk_level or None,
        )
        body = feedback_payload(pseudo)
        if comment:
            body["comment"] = f"{comment}｜{body.get('comment', '')}"[:CM_COMMENT_MAX]
        try:
            self.client.post_feedback(int(risk_id), body)
            self._status_cache = None
            return True, ("已回传：判断正确" if is_correct else "已回传：误报")
        except Exception as exc:
            return False, f"回传失败：{type(exc).__name__}: {exc}"

    def chat_session_for(self, contract_id: int) -> int:
        """取该合同的 AI 助手会话（没有就建一个），按合同缓存。"""
        cached = getattr(self, "_chat_sessions", None)
        if cached is None:
            cached = self._chat_sessions = {}
        if contract_id in cached:
            return int(cached[contract_id])
        sessions = self.client.get(f"contracts/{contract_id}/chat/sessions")
        rows = sessions if isinstance(sessions, list) else ((sessions or {}).get("items") or [])
        sid = 0
        for row in rows:
            if isinstance(row, dict) and (row.get("id") or row.get("session_id")):
                sid = int(row.get("id") or row.get("session_id"))
                break
        if not sid:
            created = self.client.post(f"contracts/{contract_id}/chat/sessions")
            if isinstance(created, dict):
                sid = int(created.get("id") or created.get("session_id") or 0)
        if sid:
            cached[contract_id] = sid
        return sid

    def ask_for_clause(self, contract_id: int, risk_name: str, direction: str,
                       original_clause: str = "", evidence: str = "",
                       extra: str = "") -> tuple[bool, str, str]:
        """按 ContractMind 给的**修改方向**，请 AI 把原条款改写成可直接替换的条款正文。

        用户的明确要求："修改的内容按照 ContractMind 给的建议方向写"——所以这里把
        「修改方向 + 原条款」一起交给它，并要求**只输出条款正文**（不要解释、不要 Markdown）。
        返回 (ok, 回答全文, 建议条款)。
        """
        q = ("请按下面的【修改方向】，把【原条款】改写成一条可直接替换进合同的法律条款正文。\n\n"
             f"【修改方向】{direction or '（未给出，请按常见商业惯例稳妥改写）'}\n"
             f"【原条款】{original_clause or evidence or '（无）'}\n\n"
             "要求：只输出条款正文本身；不要解释、不要编号、不要 Markdown 标题；"
             "保持书面合同语体；长度与原条款相当；把修改方向里提到的每一点都落实进去。"
             + (f"\n补充要求：{extra}" if extra else ""))
        return self.ask_about_risk(contract_id, risk_name, evidence, question=q)

    def ask_about_risk(self, contract_id: int, risk_name: str, evidence: str = "",
                       question: str = "") -> tuple[bool, str, str]:
        """就某条风险问 ContractMind 的 AI 助手，返回 (ok, 回答, 建议条款)。

        对方的回答里除了 `content` 还带一个 `revision.suggested_clause`（可直接落进合同），
        那个就是组件卡片上的第 3 个「建议修改方案」。
        """
        if not contract_id:
            return False, "这条没有关联的合同，无法提问", ""
        if not self.logged_in:
            return False, "未登录（需要 ContractMind 账号）", ""
        try:
            sid = self.chat_session_for(int(contract_id))
            if not sid:
                return False, "没能建立 AI 助手会话", ""
            q = question or (f"这条风险「{risk_name}」为什么这样判定？依据是什么？"
                             f"原文：{evidence[:120]}。请给出可执行的修改建议。")
            data = self.client.post(f"chat/sessions/{sid}/messages", json_body={"content": q[:4000]})
            if isinstance(data, dict):
                content = str(data.get("content") or "")
                cites = data.get("citations") or []
                revision = data.get("revision") or {}
                clause = ""
                if isinstance(revision, dict):
                    clause = str(revision.get("suggested_clause") or "").strip()
                if content:
                    return (True,
                            content + (f"（引用：{'、'.join(map(str, cites))}）" if cites else ""),
                            clause)
            return False, "助手没有返回内容", ""
        except Exception as exc:
            return False, f"提问失败：{type(exc).__name__}: {exc}", ""

    def fetch_and_store_risks(self, contract_id: int, fingerprint: str, title: str = "") -> int:
        """把对方评审出来的风险清单按**文档指纹**存进合同库，供屏幕上按原文定位框选。

        这一步是"归档 → 后台评估 → 组件把评估结论框到原文上"的中间环节：
          * 风险名 / 理由 / 建议**全部取对方的**（那是"后台评估后的法律风险及其说明"）；
          * `evidence` 留着给屏幕定位用（`locate.find_evidence_regions`）；
          * 缺失条款没有原文可定位，不进框选列表（它们在面板风险清单里单独列出）。

        返回存入的条数；任何异常都不抛（拿不到就维持本地结论）。
        """
        if not contract_id or not fingerprint:
            return -1
        try:
            from .docscan import FindingLibrary

            findings = self.findings_for_contract(int(contract_id))
            if findings is None:
                return -1
            if not FindingLibrary().put_remote(fingerprint, int(contract_id), findings, title=title):
                return -1
            return len(findings)
        except Exception:
            return -1

    def review_tasks(self, contract_id: int) -> list[dict]:
        """评审任务历史（`/reviews`）。**不是风险清单**，别拿它建映射。"""
        try:
            return self.client.review_tasks(contract_id)
        except Exception:
            return []

    def reviews(self, contract_id: int) -> list[dict]:
        """兼容旧名：语义是评审任务历史。风险清单请用 `contract_risks()`。"""
        return self.review_tasks(contract_id)

    def build_risk_map(self, contract_id: int, local: list[dict] | None = None) -> dict[str, int]:
        """用"对方风险清单 + 本地最新清单"建立 hit_id → risk_id 映射（按类型对齐，宁缺勿错）。

        风险清单取自 `/contracts/{id}/risks`。**绝不能取 `/reviews`**——那是评审任务历史，
        里面没有 `risk_type`，映射会永远是空的，于是"回传决策"每次都报"跳过 N 条（缺映射）"，
        反馈一条也回不去。缺失条款（`/missing-clauses`）也一并参与：它们的 id 同样能收反馈。

        `local` 不给时读 `storage/qa/last_hits.json`（组件跑过一轮留下的清单）。
        这是**唯一**的映射构造实现：`scripts/archive_contract.py` 也走这里。
        """
        remote = [*self.contract_risks(contract_id, limit=500),
                  *self.missing_clauses(contract_id, limit=500)]
        if local is None:
            local = _local_hits()
        out = build_risk_map(local, remote)
        if out:
            self.risk_map_path.write_text(json.dumps({"map": out}, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        self._status_cache = None
        return out

    def report_pdf_url(self, contract_id: int | str) -> str:
        return self.client.report_pdf_url(contract_id)

    def report_html_url(self, contract_id: int | str) -> str:
        return self.client.report_html_url(contract_id)

    # ------------------------------------------------------------------ 反馈回传
    def feedback_plan(self) -> tuple[list[tuple[str, int, dict]], int]:
        """本组件要回传的条目（dry-run 与真回传共用同一份计划）。"""
        return feedback_plan(path=self.risk_map_path)

    def push_feedback(self) -> tuple[int, int, str]:
        """把本地"接受/拒绝"回传。payload 字段名以对方 `FeedbackInput` 为准。"""
        if not self.logged_in:
            return 0, 0, "未登录（需要 ContractMind 账号）"
        plan, skipped = self.feedback_plan()
        ok = fail = 0
        for hit_id, remote, body in plan:
            try:
                self.client.post_feedback(remote, body)
                self.decisions.mark_synced(hit_id)
                ok += 1
            except Exception:
                fail += 1
        self._status_cache = None
        msg = f"回传完成：成功 {ok}、失败 {fail}"
        if skipped:
            msg += f"、跳过 {skipped}（缺 risk_id 映射）"
        return ok, fail, msg


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    return value
