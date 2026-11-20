"""二档半自主决策策略（docs/18 §4）。

路由规则（阈值全部可在 AgentSettings 里调）：
  conf ≥ auto_threshold（默认 0.85）且 动作∈{反馈, 标注} → auto
  ask_threshold（0.60）≤ conf < auto_threshold → 先问大脑二次意见：
      同意且调整后置信 ≥ auto_threshold → auto（升级）
      否则 → ask（附理由，进「回传决策」队列）
  conf < ask_threshold → 仅标注
  归档（写侧）：仅当 match 分 ≥ archive_match_min 且 auto_archive 开启且 conf 达标 → auto，
  否则一律 ask（写侧保守）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .brain import SharedBrain


@dataclass(slots=True)
class Finding:
    """一条风险发现（来自分析管线 / VLM / 规则）。"""

    risk_type: str = ""
    risk_name: str = ""
    evidence: str = ""
    reason: str = ""
    confidence: float = 0.0
    action: str = "feedback"      # feedback | annotate | archive
    match_score: float = 0.0      # archive 用：合同匹配分
    hit_id: str = ""             # 本地 hit id（risk_map 映射键）
    doc_hash: str = ""           # 文档指纹（决策留痕用）


@dataclass(slots=True)
class PolicyDecision:
    route: str                    # auto | ask | annotate
    confidence: float = 0.0
    reason: str = ""              # 说明（活动流 / 决策队列展示用）
    second_opinion: str = ""      # 大脑二次意见（用过才有）


_SO_SYSTEM = (
    "你是资深合同风险审查专家。用户的屏幕监控组件对一条合同风险做了判定，现在请你给出二次意见。"
    '必须只回答一个 JSON 对象：{"agree": true或false, "adjusted_confidence": 0.0到1.0的数, '
    '"comment": "一句话理由（中文，不超过50字）"}'
)


def _first_json(text: str) -> dict:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if t.count("```") >= 2 else t.strip("`")
        if t.lstrip().startswith("json"):
            t = t.lstrip()[4:]
    for i, ch in enumerate(t):
        if ch != "{":
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(t[i:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("无 JSON 对象")


class DecisionPolicy:
    """置信度分流 + 大脑二次意见。纯逻辑，可单测。"""

    def __init__(self, brain: SharedBrain, agent_settings=None):
        self.brain = brain
        self.s = agent_settings

    def _get(self, name, default):
        v = getattr(self.s, name, None) if self.s is not None else None
        return default if v is None else v

    def route(self, f: Finding) -> PolicyDecision:
        auto_th = float(self._get("auto_threshold", 0.85))
        ask_th = float(self._get("ask_threshold", 0.60))

        # 写侧：归档（保守）
        if f.action == "archive":
            match_min = float(self._get("archive_match_min", 0.80))
            auto_ok = bool(self._get("auto_archive", False))
            if auto_ok and f.match_score >= match_min and f.confidence >= auto_th:
                return PolicyDecision(
                    "auto", f.confidence,
                    f"自动归档：匹配 {f.match_score:.2f} ≥ {match_min}，置信 {f.confidence:.2f} ≥ {auto_th}",
                )
            why = f"匹配 {f.match_score:.2f}" + ("" if auto_ok else "（未开自动归档）")
            return PolicyDecision("ask", f.confidence, f"归档需确认：{why}")

        # 读侧 / 反馈
        if f.confidence >= auto_th:
            return PolicyDecision("auto", f.confidence, f"置信 {f.confidence:.2f} ≥ {auto_th}，自动")
        if f.confidence < ask_th:
            return PolicyDecision("annotate", f.confidence, f"置信 {f.confidence:.2f} < {ask_th}，仅标注")

        # 中档：二次意见
        if self._get("second_opinion", True):
            agree, adj, comment = self._second_opinion(f)
            if agree and adj >= auto_th:
                return PolicyDecision(
                    "auto", adj,
                    f"二次意见同意（调整后 {adj:.2f} ≥ {auto_th}）：{comment}",
                    second_opinion=comment,
                )
            return PolicyDecision(
                "ask", max(f.confidence, adj),
                f"二次意见{'同意但置信不足' if agree else '不同意'}：{comment}",
                second_opinion=comment,
            )
        return PolicyDecision("ask", f.confidence, f"置信 {f.confidence:.2f} 中档，进决策队列")

    def _second_opinion(self, f: Finding) -> tuple[bool, float, str]:
        user = (
            f"风险类型：{f.risk_type}（{f.risk_name}）\n"
            f"证据（原文）：{f.evidence[:600]}\n"
            f"组件判定理由：{f.reason[:500]}\n"
            f"组件置信度：{f.confidence:.2f}\n"
            "请给出二次意见。"
        )
        ok, text, err = self.brain.chat_text(_SO_SYSTEM, user, max_tokens=300)
        if not ok:
            return False, f.confidence, f"二次意见不可用（{err[:80]}）"
        try:
            payload = _first_json(text)
            agree = bool(payload.get("agree"))
            adj = max(0.0, min(1.0, float(payload.get("adjusted_confidence", f.confidence))))
            comment = str(payload.get("comment", ""))[:200]
            return agree, adj, comment
        except Exception:
            return False, f.confidence, "二次意见返回但不可解析"
