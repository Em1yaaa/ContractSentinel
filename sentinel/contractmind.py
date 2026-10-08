"""ContractMind 只读客户端（阶段一：零改动集成）。

纪律（对应 D3 决策与你"不得修改 ContractMind 任何内容"的硬约束）：
  * 只调用其**公开 HTTP API**，不读它的数据库、不改它的文件、不启动它的服务；
  * 不打印、不落盘账号密码与 Token（Token 只存内存 / Windows 凭据管理器）；
  * `/auth/login` 会更新其数据库里的 `last_login_at`，这是它自身的正常行为；
    因此登录动作只在**你显式执行同步脚本或打开同步开关**时发生，不做后台自动登录。

接口事实来自只读调研：基址 `/api/v1`，除 `/health` 外均需 `Authorization: Bearer`。
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .net import client_for
from .rules import RuleSpec


class ContractMindError(RuntimeError):
    pass


@dataclass
class ContractMindConfig:
    base_url: str = "http://127.0.0.1:8000/api/v1"
    timeout_s: float = 15.0
    trust_env_proxy: bool | None = None   # None=本机地址自动不走代理

    def endpoint(self, path: str) -> str:
        return self.base_url.rstrip("/") + "/" + path.lstrip("/")


class ContractMindClient:
    def __init__(self, config: ContractMindConfig | None = None):
        self.config = config or ContractMindConfig()
        self._token: str | None = None

    # ------------------------------------------------------------------ 基础
    def _headers(self, auth: bool = True) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def health(self) -> dict:
        """无需认证的健康检查（注意：其 docs/API.md:15 写成 `/health`，实际是 `/api/v1/health`）。"""
        url = self.config.endpoint("health")
        try:
            with client_for(url, timeout=self.config.timeout_s, trust_env=self.config.trust_env_proxy) as client:
                resp = client.get(url)
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": resp.status_code == 200, "status_code": resp.status_code, "body": _safe_json(resp)}

    def login(self, username: str, password: str) -> str:
        username = username.strip()
        if not username or not password:
            raise ContractMindError("请填写账号和密码")
        url = self.config.endpoint("auth/login")
        with client_for(url, timeout=self.config.timeout_s, trust_env=self.config.trust_env_proxy) as client:
            resp = client.post(
                url,
                json={"username": username, "password": password},
                headers={"Accept": "application/json"},
            )
        if resp.status_code == 429:
            raise ContractMindError("登录被限流（60 秒内失败次数过多），请稍后重试")
        if resp.status_code == 401:
            raise ContractMindError("账号或密码不正确，或账号已停用。请使用当前服务的网页账号，检查大小写和空格。")
        if resp.status_code >= 400:
            body = _safe_json(resp)
            message = body.get("message", "") if isinstance(body, dict) else ""
            raise ContractMindError(f"登录失败：HTTP {resp.status_code}" + (f" · {message}" if message else ""))
        data = _safe_json(resp) or {}
        token = data.get("access_token")
        if not token:
            raise ContractMindError("登录响应里没有 access_token")
        self._token = token
        return token

    def get(self, path: str, params: dict | None = None) -> object:
        url = self.config.endpoint(path)
        with client_for(url, timeout=self.config.timeout_s, trust_env=self.config.trust_env_proxy) as client:
            resp = client.get(url, params=params, headers=self._headers())
        if resp.status_code == 401:
            raise ContractMindError("未认证或 Token 已失效（重新登录）")
        if resp.status_code >= 400:
            raise ContractMindError(f"GET {path} 失败：HTTP {resp.status_code}")
        return _safe_json(resp)

    def post(self, path: str, json_body: dict | None = None, files=None, data=None) -> object:
        """POST 封装：JSON 或 multipart（上传合同用）。路径以对方路由表为准。"""
        url = self.config.endpoint(path)
        with client_for(url, timeout=self.config.timeout_s, trust_env=self.config.trust_env_proxy) as client:
            resp = client.post(url, json=json_body, files=files, data=data, headers=self._headers())
        if resp.status_code == 401:
            raise ContractMindError("未认证或 Token 已失效（重新登录）")
        if resp.status_code >= 400:
            raise ContractMindError(f"POST {path} 失败：HTTP {resp.status_code} {_safe_json(resp)}")
        return _safe_json(resp)

    # ------------------------------------------------------------------ 业务
    def system_status(self) -> dict:
        return self.get("system/status") or {}

    def llm_status(self) -> dict:
        return self.get("llm/status") or {}

    def raw_risk_rules(self, limit: int = 1000) -> list[dict]:
        data = self.get("risk-rules", params={"enabled": "true"})
        if isinstance(data, dict):                       # 兼容 {items:[...]} / {data:[...]}
            data = data.get("items") or data.get("data") or []
        return list(data)[:limit]

    def raw_standard_clauses(self, limit: int = 1000) -> list[dict]:
        data = self.get("standard-clauses")
        if isinstance(data, dict):
            data = data.get("items") or data.get("data") or []
        return list(data)[:limit]

    def risk_rules(self) -> list[RuleSpec]:
        """把远端规则库转成本地 RuleSpec（字段对齐，可直接平替内置规则）。"""
        rules: list[RuleSpec] = []
        for raw in self.raw_risk_rules():
            spec = RuleSpec.from_contractmind(raw)
            if spec.code and spec.enabled:
                rules.append(spec)
        return rules

    # ------------------------------------------------------------------ 同步链路（对齐对方现有接口）
    # 路径全部实读对方源码确认：
    #   GET  /api/v1/contracts                               合同档案列表
    #   POST /api/v1/contracts/upload                        合同归档（multipart）
    #   POST /api/v1/contracts/{contract_id}/review          触发评审
    #   GET  /api/v1/contracts/{contract_id}/review-status   评审进度（contract_status + task）
    #   GET  /api/v1/contracts/{contract_id}/reviews         评审**任务历史**（ReviewTask）
    #   GET  /api/v1/contracts/{contract_id}/risks           风险清单（RiskFinding）★
    #   GET  /api/v1/contracts/{contract_id}/missing-clauses 缺失条款（MissingClause）★
    #   GET  /api/v1/contracts/{contract_id}/visual-findings 视觉发现（VisualFinding）★
    #   GET  /api/v1/contracts/{contract_id}/report/pdf      评审报告
    #   POST /api/v1/risks/{risk_id}/feedback                反馈回传（接受/拒绝）
    def contracts(self, limit: int = 50) -> list[dict]:
        data = self.get("contracts")
        if isinstance(data, dict):
            data = data.get("items") or data.get("data") or []
        return list(data)[:limit]

    def upload_contract(self, file_path: str, extra: dict | None = None) -> object:
        """合同归档：把本地文件传给 ContractMind（它自己解析/评审）。"""
        from pathlib import Path as _Path

        p = _Path(file_path)
        if not p.exists():
            raise ContractMindError(f"文件不存在：{file_path}")
        with p.open("rb") as fh:
            files = {"file": (p.name, fh.read(), "application/octet-stream")}
        return self.post("contracts/upload", files=files, data=extra or {})

    def trigger_review(self, contract_id: int | str) -> object:
        return self.post(f"contracts/{contract_id}/review")

    def review_status(self, contract_id: int | str) -> dict:
        return self.get(f"contracts/{contract_id}/review-status") or {}

    #   GET  /api/v1/contracts/{contract_id}/reviews          评审**任务历史**（ReviewTask，不是风险！）
    #   GET  /api/v1/contracts/{contract_id}/risks            风险清单（RiskFinding）
    #   GET  /api/v1/contracts/{contract_id}/missing-clauses  缺失条款（MissingClause）
    #   GET  /api/v1/contracts/{contract_id}/visual-findings  视觉发现（VisualFinding）
    def review_tasks(self, contract_id: int | str) -> list[dict]:
        """评审**任务历史**。

        注意：对方的 `/reviews` 返回的是 `ReviewTask` 行（status/stage/progress/…），
        **不是风险条目**。风险在 `/risks`。这里必须分开，否则会把任务当成风险解析
        （表现为：风险条数等于任务数、risk_type 全空、映射建不起来、反馈永远回传不出去）。
        """
        data = self.get(f"contracts/{contract_id}/reviews")
        if isinstance(data, dict):
            data = data.get("items") or data.get("data") or []
        return list(data)

    # 旧名保留：语义是"评审任务历史"，不要再拿它当风险清单用
    def reviews(self, contract_id: int | str) -> list[dict]:
        return self.review_tasks(contract_id)

    def contract_risks(self, contract_id: int | str) -> list[dict]:
        """风险清单（对方 `RiskFinding`，已由对方 serialize 归一为 canonical 类型）。"""
        return self._result_rows(f"contracts/{contract_id}/risks")

    def missing_clauses(self, contract_id: int | str) -> list[dict]:
        """缺失条款（对方 `MissingClause`）：name/category/risk_level/reason/recommended_clause。"""
        return self._result_rows(f"contracts/{contract_id}/missing-clauses")

    def visual_findings(self, contract_id: int | str) -> list[dict]:
        """视觉发现（对方 `VisualFinding`）：page_number/finding_type/status/confidence。"""
        return self._result_rows(f"contracts/{contract_id}/visual-findings")

    def contract_clauses(self, contract_id: int | str) -> list[dict]:
        """解析后的条款清单（对方「合同原文」那一栏用的就是它）。

        用于两件事：① 判断屏幕上这份合同对应后台哪一号合同（按条款文本比对）；
        ② 给定位器提供"这个合同里确实有哪些条款"。
        """
        return self._result_rows(f"contracts/{contract_id}/clauses")

    def contract_detail(self, contract_id: int | str) -> dict:
        data = self.get(f"contracts/{contract_id}")
        return data if isinstance(data, dict) else {}

    def _result_rows(self, path: str) -> list[dict]:
        data = self.get(path)
        if isinstance(data, dict):
            data = data.get("items") or data.get("data") or []
        return list(data)

    def post_feedback(self, risk_id: int | str, payload: dict) -> object:
        """反馈回传：把组件里"接受/拒绝"的结论写回 ContractMind 的对应风险条目。

        `payload` 字段以对方 `api/libraries.py` 的反馈模型为准（本项目只做透传，
        字段名不自行发明——这也是"以 ContractMind 为准"的一部分）。
        """
        return self.post(f"risks/{risk_id}/feedback", json_body=payload)

    def report_pdf_url(self, contract_id: int | str) -> str:
        return self.config.endpoint(f"contracts/{contract_id}/report/pdf")

    def report_html_url(self, contract_id: int | str) -> str:
        """HTML 版评审报告。对方两种格式都提供（`report/html` / `report/pdf`）：
        HTML 在浏览器里直接看，比下载 PDF 快，所以组件默认开 HTML、需要留档时给 PDF。"""
        return self.config.endpoint(f"contracts/{contract_id}/report/html")


def _safe_json(resp: httpx.Response):
    try:
        return resp.json()
    except Exception:
        return {"text": resp.text[:400]}
