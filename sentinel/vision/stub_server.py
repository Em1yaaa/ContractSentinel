"""VLM 桩服务：在本地起一个 OpenAI 兼容的 `/chat/completions`，用于**离线验证**真实客户端。

为什么需要它：`sentinel/vision/vlm.py` 是真实 HTTP 客户端；没有模型密钥时无法验证
"请求组装 → HTTP → JSON 容错解析 → 证据定位 → 融合评分"这条链路。这个桩服务让整条
链路可以在无密钥、无外网的情况下跑通并被断言。

它**只用于测试**：`scripts/selftest_m2.py` 会进程内启动它；生产路径始终走真实模型。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PAYLOAD: dict = {
    "is_contract": True,
    "page_summary": "技术服务合同，存在单方解除与无限责任条款",
    "risks": [
        {
            "risk_type": "UNILATERAL_TERMINATION",
            "risk_name": "单方解除权缺少合理边界",
            "risk_level": "HIGH",
            "evidence": "甲方有权随时单方解除本合同，无需提前通知乙方",
            "reason": "解除权无前置条件、无通知期、无赔偿责任，乙方前期投入无法收回。",
            "potential_impact": "乙方可能承担全部已发生成本而无补偿。",
            "suggestion": "补充解除情形、书面通知期与赔偿责任。",
            "suggested_clause": "甲方解除本合同应提前30日书面通知乙方；因甲方原因解除的，甲方应赔偿乙方已完成部分的费用。",
            "confidence": 0.88,
            "bbox_2d": [120, 640, 880, 700],
        },
        {
            "risk_type": "EXCESSIVE_LIQUIDATED_DAMAGES",
            "risk_name": "固定违约金比例过高",
            "risk_level": "MEDIUM",
            "evidence": "每逾期一日应按合同总金额的 3% 向甲方支付违约金",
            "reason": "日 3% 折年化远超实际损失，且上不封顶。",
            "potential_impact": "乙方可能承担远超合同金额的违约金。",
            "suggestion": "降至合理比例并设置累计上限。",
            "suggested_clause": "乙方逾期交付的，每逾期一日按合同总金额的 0.5‰ 支付违约金，累计不超过合同总金额的 10%。",
            "confidence": 0.83,
        },
        {
            "risk_type": "UNLIMITED_LIABILITY",
            "risk_name": "无限责任",
            "risk_level": "HIGH",
            "evidence": "乙方承担全部赔偿责任，包括但不限于直接损失",
            "reason": "赔偿责任无上限且覆盖间接损失与可得利益损失，风险敞口不可预估。",
            "potential_impact": "单次违约可能使乙方承担远超合同金额的赔偿。",
            "suggestion": "设置赔偿责任上限并排除间接损失。",
            "suggested_clause": "任何一方对本合同的累计赔偿责任不超过合同总金额的 100%，且不包括间接损失与可得利益损失。",
            "confidence": 0.9,
        },
    ],
}


class _Handler(BaseHTTPRequestHandler):
    payload: dict = DEFAULT_PAYLOAD
    requests: list[dict] = []

    def log_message(self, *_args) -> None:  # 静音
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {"_raw": raw[:200].decode("utf-8", "replace")}
        _Handler.requests.append(
            {
                "path": self.path,
                "model": body.get("model"),
                "has_authorization": bool(self.headers.get("Authorization")),
                "message_count": len(body.get("messages", [])),
                "image_parts": sum(
                    1
                    for m in body.get("messages", [])
                    for c in (m.get("content") or [])
                    if isinstance(c, dict) and c.get("type") == "image_url"
                ),
            }
        )
        content = json.dumps(_Handler.payload, ensure_ascii=False)
        response = {
            "id": "stub-1",
            "object": "chat.completion",
            "model": body.get("model", "stub-model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200},
        }
        data = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class VlmStubServer:
    """进程内 VLM 桩服务，用作上下文管理器。"""

    def __init__(self, payload: dict | None = None):
        _Handler.payload = payload or DEFAULT_PAYLOAD
        _Handler.requests = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.port = self._server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def requests(self) -> list[dict]:
        return _Handler.requests

    def start(self) -> "VlmStubServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "VlmStubServer":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()
