"""P2：视觉大模型客户端（OpenAI 兼容 /chat/completions，支持 image_url 数据 URL）。

默认复用 ContractMind 已配置的模型（D4 决策）；也允许用户在设置里自行添加 API：
任何兼容 `POST {base_url}/chat/completions` 且接受 OpenAI 多模态消息格式的服务都可以，
例如 Qwen-VL（DashScope 兼容模式）、自建 vLLM/Ollama 的视觉模型。

成本与隐私纪律（docs/02 §4.3）：
  * 调用方负责"是否值得调用"的预筛与缓存；本模块只负责一次可靠的结构化调用。
  * 默认只发送**裁图**（调用方裁剪），不发送整屏。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
from dataclasses import dataclass, field, asdict

import httpx

from ..capture import Frame
from ..net import client_for
from . import prompts


@dataclass(slots=True)
class VlmConfig:
    enabled: bool = False
    base_url: str = ""              # 例：https://dashscope.aliyuncs.com/compatible-mode/v1
    api_key: str = ""               # 存 Windows 凭据管理器，不落明文配置文件
    model: str = ""                 # 例：qwen-vl-max
    provider_label: str = "custom"  # contractmind-qwen / local / custom
    timeout_s: float = 60.0
    max_tokens: int = 2048
    temperature: float = 0.1
    max_retries: int = 2
    trust_env_proxy: bool | None = None   # None=按目标地址自动判断（本机地址不走代理）


@dataclass(slots=True)
class VlmRiskItem:
    risk_type: str
    risk_name: str
    risk_level: str
    evidence: str
    reason: str = ""
    potential_impact: str = ""
    suggestion: str = ""
    suggested_clause: str = ""
    confidence: float = 0.0
    bbox_2d: list[float] | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(slots=True)
class VlmResult:
    ok: bool
    is_contract: bool = False
    page_summary: str = ""
    risks: list[VlmRiskItem] = field(default_factory=list)
    model: str = ""
    elapsed_ms: float = 0.0
    error: str | None = None
    raw_text: str = ""

    def to_dict(self, with_raw: bool = False) -> dict:
        out = {
            "ok": self.ok,
            "is_contract": self.is_contract,
            "page_summary": self.page_summary,
            "model": self.model,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "error": self.error,
            "risk_count": len(self.risks),
            "risks": [r.to_dict() for r in self.risks],
        }
        if with_raw:
            out["raw_text"] = self.raw_text
        return out


# --------------------------------------------------------------------------- 图像编码

def frame_to_png(frame: Frame, crop: tuple[int, int, int, int] | None = None, max_width: int = 1600) -> bytes:
    """把 BGRA 帧编码成 PNG（可选裁剪 + 等比缩小以省 token）。crop 为帧内像素坐标。"""
    from PIL import Image

    img = Image.frombytes("RGB", (frame.width, frame.height), frame.data, "raw", "BGRX")
    if crop:
        x0, y0, x1, y1 = [int(v) for v in crop]
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(frame.width, x1), min(frame.height, y1)
        if x1 > x0 and y1 > y0:
            img = img.crop((x0, y0, x1, y1))
    if max_width and img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, max(1, int(img.height * ratio))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def image_hash(png_bytes: bytes) -> str:
    return hashlib.sha256(png_bytes).hexdigest()


# --------------------------------------------------------------------------- 客户端

class VlmClient:
    """一次可靠的结构化视觉调用（含重试与 JSON 容错解析）。"""

    def __init__(self, config: VlmConfig):
        self.config = config

    @property
    def ready(self) -> bool:
        c = self.config
        return bool(c.enabled and c.base_url and c.model)

    def _endpoint(self) -> str:
        return self.config.base_url.rstrip("/") + "/chat/completions"

    def analyze_frame(
        self,
        frame: Frame,
        ocr_numbered_text: str = "",
        crop: tuple[int, int, int, int] | None = None,
        window_title: str = "",
        app: str = "",
    ) -> VlmResult:
        if not self.ready:
            return VlmResult(ok=False, error="VLM 未配置（enable/base_url/model 缺一不可）")
        png = frame_to_png(frame, crop=crop)
        b64 = base64.b64encode(png).decode("ascii")
        payload = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "messages": [
                {"role": "system", "content": prompts.SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        {"type": "text", "text": prompts.build_user_prompt(ocr_numbered_text, window_title, app)},
                    ],
                },
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        start = time.perf_counter()
        last_error = "unknown"
        for attempt in range(self.config.max_retries + 1):
            try:
                with client_for(
                    self._endpoint(),
                    timeout=self.config.timeout_s,
                    trust_env=self.config.trust_env_proxy,
                ) as client:
                    resp = client.post(self._endpoint(), json=payload, headers=headers)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.config.max_retries:
                    time.sleep(min(4.0, 0.5 * (2**attempt)))
                    last_error = f"HTTP {resp.status_code}"
                    continue
                if resp.status_code >= 400:
                    return VlmResult(
                        ok=False,
                        model=self.config.model,
                        elapsed_ms=(time.perf_counter() - start) * 1000.0,
                        error=f"HTTP {resp.status_code}: {resp.text[:300]}",
                    )
                body = resp.json()
                content = _extract_content(body)
                result = parse_response(content)
                result.model = self.config.model
                result.elapsed_ms = (time.perf_counter() - start) * 1000.0
                return result
            except Exception as exc:  # 网络/超时/解析
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < self.config.max_retries:
                    time.sleep(min(4.0, 0.5 * (2**attempt)))
                    continue
        return VlmResult(ok=False, model=self.config.model, elapsed_ms=(time.perf_counter() - start) * 1000.0, error=last_error)


def _extract_content(body: dict) -> str:
    try:
        msg = body["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return ""
    content = msg.get("content", "")
    if isinstance(content, list):  # 某些服务把 content 拆成数组
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
        return "\n".join(parts)
    return content or ""


def parse_response(text: str) -> VlmResult:
    """容错解析模型输出：剥代码块、找第一个完整 JSON 对象、逐字段校验。"""
    raw = text or ""
    payload = _first_json_object(raw)
    if payload is None:
        return VlmResult(ok=False, error="模型未返回可解析的 JSON", raw_text=raw[:2000])
    risks: list[VlmRiskItem] = []
    for item in payload.get("risks", []) or []:
        if not isinstance(item, dict):
            continue
        rt = prompts.normalize_risk_type(str(item.get("risk_type", "")), str(item.get("risk_name", "")))
        evidence = str(item.get("evidence", "")).strip()
        if not rt or not evidence:
            continue      # 证据缺失或类型不在白名单 → 丢弃（不允许无证据判定）
        bbox = item.get("bbox_2d")
        if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
            bbox = None
        try:
            conf = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            conf = 0.0
        risks.append(
            VlmRiskItem(
                risk_type=rt,
                risk_name=str(item.get("risk_name") or prompts.RISK_TYPES.get(rt, rt)),
                risk_level=prompts.level_of(str(item.get("risk_level", ""))),
                evidence=evidence[:600],
                reason=str(item.get("reason", ""))[:500],
                potential_impact=str(item.get("potential_impact", ""))[:400],
                suggestion=str(item.get("suggestion", ""))[:500],
                suggested_clause=str(item.get("suggested_clause", ""))[:1200],
                confidence=max(0.0, min(1.0, conf)),
                bbox_2d=[float(v) for v in bbox] if bbox else None,
            )
        )
    return VlmResult(
        ok=True,
        is_contract=bool(payload.get("is_contract", bool(risks))),
        page_summary=str(payload.get("page_summary", ""))[:300],
        risks=risks,
        raw_text=raw[:4000],
    )


def _first_json_object(text: str) -> dict | None:
    decoder = json.JSONDecoder()
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```", 2)[1] if cleaned.count("```") >= 2 else cleaned.strip("`")
        if cleaned.lstrip().startswith("json"):
            cleaned = cleaned.lstrip()[4:]
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, _end = decoder.raw_decode(cleaned[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None
