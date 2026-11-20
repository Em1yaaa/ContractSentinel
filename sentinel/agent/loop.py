"""Agent 主循环：worker 线程 + 目标状态机 + 活动流（docs/18 §5）。

扫描流程（demo 监视器 / 生产监视器）每轮分析后调 feed_findings()；
本线程做策略分流、自动执行（反馈 / 归档）、状态迁移，并输出活动流
（agent_log.json 持久化 + on_event 回调，UI 层把它接到 Qt 信号）。

状态机：IDLE → MONITORING → ANALYZING → DECIDING → SYNCING → REPORTING → MONITORING
"""

from __future__ import annotations

import dataclasses
import json
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .. import config
from .brain import SharedBrain
from .policy import DecisionPolicy, Finding
from .sync import SyncCoordinator

IDLE = "IDLE"
MONITORING = "MONITORING"
ANALYZING = "ANALYZING"
DECIDING = "DECIDING"
SYNCING = "SYNCING"
REPORTING = "REPORTING"


@dataclass(slots=True)
class Activity:
    ts: float
    state: str
    action: str
    detail: str
    auto: bool


_TIMEOUT = object()   # 队列“超时”哨兵：区别于 stop() 的 None 停止信号


class AgentLoop:
    """worker 线程的 agent 主循环。线程安全入口：feed_findings()。"""

    def __init__(
        self,
        brain: SharedBrain,
        cm_sync=None,
        sync: SyncCoordinator | None = None,
        settings: config.Settings | None = None,
        log_path: Path | None = None,
        on_event=None,
    ):
        self.brain = brain
        self.cm_sync = cm_sync
        self.sync = sync
        self.settings = settings or config.Settings.load()
        self.policy = DecisionPolicy(self.brain, self.settings.agent)
        self.log_path = log_path or (config.STORAGE_DIR / "agent_log.json")
        self.on_event = on_event
        self.state = IDLE
        self.activities: list[Activity] = []
        self._queue: "queue.Queue[Finding | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # 最近一轮 feed 携带的上下文：回传前用它刷新 hit→risk 映射（见 _execute）
        self._last_cid: int | None = None
        self._last_local: list[dict] | None = None
        self._last_fp: str = ""

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="agent-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._queue.put(None)

    # ------------------------------------------------------------------ 输入
    def feed_findings(self, findings: list[Finding], doc_hash: str = "", window_title: str = "",
                      contract_id: int | None = None, local: list[dict] | None = None) -> None:
        """扫描流程的出口：每轮分析出的 findings 喂进来（线程安全）。

        `contract_id`/`local` 是可选上下文：当前文档对应的 ContractMind 合同号，
        以及本地清单（hit_id/risk_type/risk_name）——回传前用来刷新 hit→risk 映射。"""
        if not findings:
            self._set_state(MONITORING if doc_hash else IDLE)
            return
        self._last_cid = contract_id
        self._last_local = local
        self._last_fp = doc_hash
        self._set_state(ANALYZING)
        for f in findings:
            self._queue.put(f)

    # ------------------------------------------------------------------ 主循环
    def _run(self) -> None:
        last_tick = time.time()
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                item = _TIMEOUT      # 超时 ≠ 停止：继续等（2026-11-10 修：之前超时即 break，线程 0.5s 自杀）
            now = time.time()
            if self.sync is not None and now - last_tick >= 15.0:
                last_tick = now
                try:
                    resynced, msg = self.sync.tick()
                    if resynced:
                        self._log(SYNCING, "resync", msg, False)
                except Exception:
                    pass
            if item is _TIMEOUT:
                continue
            if item is None:
                break
            try:
                self._handle(item)
            except Exception as exc:  # 单条失败不杀循环
                try:
                    self._log(DECIDING, "error", f"{type(exc).__name__}: {exc}", False)
                except Exception:
                    pass

    def _handle(self, f: Finding) -> None:
        self._set_state(DECIDING)
        d = self.policy.route(f)
        if d.route == "annotate":
            self._log(DECIDING, "annotate", f"{f.risk_name}：{d.reason}", False)
            self._set_state(MONITORING)
            return
        if d.route == "ask":
            self._log(DECIDING, "ask", f"{f.risk_name}：{d.reason}", False)
            self._set_state(MONITORING)
            return
        # auto
        self._set_state(SYNCING)
        ok, detail = self._execute(f, d)
        self._log(REPORTING, f"auto:{f.action}", detail, True)
        self._set_state(MONITORING)

    def _execute(self, f: Finding, d) -> tuple[bool, str]:
        if f.action == "feedback":
            if self.sync is not None:
                reason = f"agent 自动回传：{d.reason[:180]}"
                self.sync.record_agent_decision(f, "accept", reason)
                if self.sync.cm_up():
                    # 回传前先刷新 hit→risk 映射：本地 hit_id 每轮可能变，映射必须跟着
                    # 当前清单走，否则 push_feedback 会全部"跳过（缺 risk_id 映射）"（2026-11-11 修）
                    if self._last_cid and self.cm_sync is not None:
                        try:
                            mapping = self.cm_sync.build_risk_map(int(self._last_cid), local=self._last_local)
                            if not mapping:
                                # 主合同没有活风险（或类型对不上）→ 同一文档可能归档过多次，
                                # 活风险可能挂在别的合同号上（2026-11-11：#8 是 normal 合成合同 0 风险，
                                # 同一文档的 #9 才有 10 条活风险）
                                for cid in self._sibling_cids():
                                    if cid == self._last_cid:
                                        continue
                                    mapping = self.cm_sync.build_risk_map(int(cid), local=self._last_local)
                                    if mapping:
                                        break
                        except Exception:
                            pass
                    _ok, _fail, msg = self.sync.resync()   # resync 返回 (ok, fail, msg) 三元组
                    return True, f"已同步到 CM：{msg}"
                return True, "已记录，CM 恢复后自动补同步"
            if self.cm_sync is not None:
                try:
                    ok, msg = self.cm_sync.send_risk_feedback(
                        0, True, risk_name=f.risk_name, comment=reason,
                    )
                    return bool(ok), msg
                except Exception as exc:
                    return False, f"回传失败：{exc}"
            return True, "自动（feedback）[无同步，仅记活动流]"
        if f.action == "archive":
            if self.cm_sync is not None:
                try:
                    ok, msg, cid = self.cm_sync.archive_contract(f.evidence[:200], review=True)
                    if ok and cid:
                        try:
                            self.cm_sync.build_risk_map(int(cid))
                        except Exception:
                            pass
                    return bool(ok), msg
                except Exception as exc:
                    return False, f"归档失败：{exc}"
            return True, "自动（archive）[CM 未连接，仅记活动流]"
        return True, f"自动（{f.action}）"

    def _sibling_cids(self) -> list[int]:
        """同一文档的其他归档合同号（doc_remote 按指纹存，同一文档有多个指纹/多个归档号）。"""
        if not self._last_fp:
            return []
        try:
            from ..docscan import FindingLibrary

            lib = FindingLibrary()
            with lib._session() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT contract_id FROM doc_remote WHERE contract_id > 0 AND title IN "
                    "(SELECT DISTINCT title FROM doc_remote WHERE fingerprint=?)",
                    (self._last_fp,),
                ).fetchall()
            return [int(r[0]) for r in rows]
        except Exception:
            return []


    # ------------------------------------------------------------------ 状态与活动流
    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            if self.on_event:
                try:
                    self.on_event(Activity(time.time(), state, "state", state, False))
                except Exception:
                    pass

    def _log(self, state: str, action: str, detail: str, auto: bool) -> None:
        act = Activity(time.time(), state, action, detail, auto)
        self.activities.append(act)
        if len(self.activities) > 200:
            self.activities = self.activities[-200:]
        self._persist()
        if self.on_event:
            try:
                self.on_event(act)
            except Exception:
                pass

    def _persist(self) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text(
                json.dumps([dataclasses.asdict(a) for a in self.activities[-200:]], ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except Exception:
            pass

    def recent(self, n: int = 20) -> list[Activity]:
        return self.activities[-n:]
