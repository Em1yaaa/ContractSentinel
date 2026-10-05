"""P2：视觉大模型（VLM）提示词与输出契约。

风险类型与等级口径统一来自 `sentinel.taxonomy`（= ContractMind 的 canonical 定义），
输出字段与其 `RiskItem` 对齐（`backend/app/schemas/domain.py:40-56`），
使"屏幕判定"与"文件审核"两条链路的结论可直接比对、合并、互相同步。
"""

from __future__ import annotations

from ..taxonomy import (
    LEVELS,
    RISK_TYPES,
    canonical_risk_type,
    normalize_level,
)

PROMPT_VERSION = "sentinel-screen-v1"

# 等级的"中文说法"有两套：界面/口语的裸单字「高/中/低」与完整词「高风险/中风险/低风险」。
# 两套都归 `taxonomy.parse_level` / `normalize_level` 管——这里**不再自己维护一份字典**，
# 否则模型返回「高」时会按另一套口径被认错（曾经就是这样被静默降成 MEDIUM 的）。

_SCHEMA_HINT = """{
  "is_contract": true|false,
  "page_summary": "一句话概括当前屏幕内容",
  "risks": [
    {
      "risk_type": "下列白名单之一的英文 key",
      "risk_name": "对应中文名",
      "risk_level": "HIGH|MEDIUM|LOW",
      "evidence": "图中逐字原文的最短片段（不得改写、不得拼接不相邻文字）",
      "reason": "哪里不合理、对谁不利（<=200字）",
      "potential_impact": "可能后果（<=150字）",
      "suggestion": "修改方向（<=150字）",
      "suggested_clause": "可直接替换的条款全文",
      "confidence": 0.0~1.0,
      "bbox_2d": [x1, y1, x2, y2]    // 可选：evidence 在【本图】中的归一化坐标，0~1000，左上为原点
    }
  ]
}"""

SYSTEM_PROMPT = f"""你是企业合同风险审查助手，正在分析用户屏幕上**当前可见**的合同内容截图。

判定要求：
1. 只依据图中真实可见的文字判定，**不得推测图中没有的内容**，不得用外部知识补充条款。
2. `evidence` 必须是图中逐字出现的**最短连续原文**；找不到可逐字引用的原文就不要输出该条风险。
3. `risk_type` 只能从下列白名单中选择（输出英文 key，`risk_name` 写对应中文）：
{chr(10).join(f"   - {k}：{v}" for k, v in RISK_TYPES.items())}
4. `risk_level` 判定口径：
   - HIGH：可能导致重大金额损失、无限责任或权利严重不对等（如无限责任、单方任意解除、放弃主要权利）。
   - MEDIUM：明显不利但可控（如付款周期偏长、验收标准主观、违约金略高）。
   - LOW：表述瑕疵或缺失但通常可接受（如通知条款不完整、术语不一致）。
5. 同一处问题只输出一次；不要输出"整体失衡"这类概括性结论（由程序另行计算）。
6. `suggested_clause` 中出现的数字必须有图中依据，不得凭空编造金额或期限。
7. 若当前屏幕内容不是合同（如邮件、聊天、代码、网页导航），令 `is_contract=false` 且 `risks=[]`。

只输出 JSON，不要输出任何解释性文字或 Markdown 代码块标记。输出结构：
{_SCHEMA_HINT}"""


def build_user_prompt(ocr_numbered_text: str, window_title: str = "", app: str = "") -> str:
    """组装 user 消息：把 OCR 的带行号文本给模型，便于它引用原文与行号。"""
    parts = ["以下是同一张截图的 OCR 识别结果（格式为 `[行号] 文本`），可用于精确引用原文："]
    if app or window_title:
        parts.append(f"来源窗口：{app} {window_title}".strip())
    parts.append("---OCR BEGIN---")
    parts.append(ocr_numbered_text or "（OCR 无结果，请完全依赖图像判定）")
    parts.append("---OCR END---")
    parts.append("请结合图像与上述文本，按系统提示的 JSON 结构输出本次屏幕内容的风险判定。")
    return "\n".join(parts)


def normalize_risk_type(risk_type: str, risk_name: str = "") -> str:
    """把模型自由输出的类型归一化到 canonical 白名单（含别名与中文名匹配）。"""
    return canonical_risk_type(risk_type, risk_name)


def level_of(value: str) -> str:
    """把模型输出的等级归一化为 HIGH/MEDIUM/LOW。"""
    return normalize_level(value)
