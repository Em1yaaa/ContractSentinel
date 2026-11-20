"""双端同步（docs/18 §3）：agent 自动动作 → CM；CM 停服 → 降级；CM 恢复 → 补同步。

- Sentinel→CM：agent 自动接受 → 记决策（method="agent"）→ push_feedback
  （复用既有 risk_map 映射与 FeedbackInput payload，与用户手动回传同一通道）
- CM 停服：决策照常本地记录（synced=0），不自动写 CM，活动流显示「待补同步」
- CM 恢复：agent 循环周期探测 status，down→up 时 resync() 把未同步决策推过去
"""

from __future__ import annotations

from ..decisions import Decision, DecisionStore
from .policy import Finding


class SyncCoordinator:
    """agent 与 ContractMind 之间的同步协调（worker 线程内使用）。"""

    def __init__(self, cm_sync, decisions: DecisionStore):
        self.cm = cm_sync
        self.decisions = decisions
        self._was_up: bool | None = None

    # ------------------------------------------------------------------ 状态
    def cm_up(self) -> bool:
        if self.cm is None:
            return False
        try:
            st = self.cm.status()
            return bool(getattr(st, "reachable", False))
        except Exception:
            return False

    def tick(self) -> tuple[bool, str]:
        """agent 循环周期调用：探测 CM 状态；down→up 时补同步。返回 (是否补同步, 说明)。"""
        up = self.cm_up()
        if self._was_up is False and up:
            _ok, _fail, msg = self.resync()
            return True, msg
        self._was_up = up
        return False, ""

    # ------------------------------------------------------------------ 补同步
    def resync(self) -> tuple[int, int, str]:
        """把本地未同步决策推到 CM（复用 push_feedback；无映射的条目自动跳过）。"""
        if self.cm is None:
            return 0, 0, "同步未初始化"
        if not self.decisions.unsynced(200):
            return 0, 0, "无未同步决策"
        return self.cm.push_feedback()

    # ------------------------------------------------------------------ 决策留痕
    def record_agent_decision(self, f: Finding, action: str, reason: str) -> Decision:
        """agent 自动动作记一条决策（进「回传决策」队列，可撤销、可补同步）。"""
        return self.decisions.record(
            hit_id=f.hit_id or "agent",
            action=action,
            doc_hash=f.doc_hash,
            risk_type=f.risk_type,
            risk_name=f.risk_name,
            reason=reason[:500],
            method="agent",
        )
