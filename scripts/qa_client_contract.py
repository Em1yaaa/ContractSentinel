"""同步链路端到端（本地 mock 服务端，**不碰 ContractMind**）。

为什么要有这个：`qa_sync_live.py` 需要真后端，而启动 ContractMind 会写它自己的数据库，
违反"绝不修改对方任何文件"的纪律。所以我们起一个**本地 HTTP 服务**，按对方真实的路由表与
响应结构（**只读**对方源码抄下来）来回话，然后让 `ContractMindSync` 完整跑一遍：

    健康检查 → 登录 → 拉规则 → 同步 taxonomy → 归档合同（multipart）
    → 触发评审 → 轮询进度 → 取评审结论 → 建 hit→risk 映射 → 回传决策 → 报告地址

它验证的是"我们发出去的请求"和"我们能读回来的响应"两件事——这两件恰好是
假对象（fake）测不到的：假对象直接返回已经解析好的 dict，路径拼错、multipart 字段名写错、
响应结构读错键，它一概发现不了。**本脚本就是靠这个抓出了 `review-status` 读错键的 bug**：
对方返回的是 `{"contract_status":..., "task": {...}}`，我们原来读的是不存在的 `status`。

用法：
  .venv\\Scripts\\python.exe scripts\\qa_client_contract.py
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sentinel.contractmind import ContractMindClient, ContractMindConfig  # noqa: E402
from sentinel.contractmind_sync import ContractMindSync, feedback_payload  # noqa: E402

PREFIX = "/api/v1"
TOKEN = "test-token-abc"

# ---- 对方真实结构的罐头响应（字段名实读对方 models / api，不自行发明） ----
RULE_ROWS = [{
    "id": 1, "code": "UNLIMITED_LIABILITY", "name": "无限责任", "category": "责任",
    "risk_level": "HIGH", "keywords": ["无限责任", "不设上限"], "regex_pattern": "",
    "condition_description": "", "suggestion_template": "约定累计赔偿上限",
    "applicable_contract_types": [], "enabled": True,
}]
STANDARD_ROWS = [{
    "id": 1, "code": "STD_CAP", "name": "责任上限", "contract_type": "ALL",
    "clause_category": "责任", "standard_text": "累计赔偿责任不超过合同总金额。",
    "description": "", "keywords": ["责任上限"], "required": True,
    "risk_level_if_missing": "HIGH", "enabled": True,
}]
RISK_ROWS = [{
    "id": 501, "risk_type": "ASYMMETRIC_LIABILITY", "risk_name": "赔偿责任不对等",
    "category": "责任", "risk_level": "HIGH", "original_clause": "", "evidence": "承担全部损失",
    "page_number": 1, "bbox": None, "clause_number": "第四条", "reason": "不对等",
    "potential_impact": "", "matched_rule": None, "suggestion": "对等约定",
    "suggested_clause": "", "confidence": 0.9, "source": "RULE", "provider": "rule",
    "model": "", "prompt_version": "v1",
}]
# 注意：`/reviews` 返回的是**评审任务历史**（ReviewTask），不是风险条目
TASK_ROWS = [{
    "id": 7, "contract_id": 42, "review_version": 1, "status": "COMPLETED", "stage": "DONE",
    "progress": 100, "stage_description": "已完成", "provider": "rule", "model": "",
    "prompt_version": "v1", "error_code": None, "error_message": None,
    "started_at": "2026-10-01T10:00:00", "finished_at": "2026-10-01T10:00:05",
    "result_snapshot": {}, "created_at": "2026-10-01T10:00:00",
}]
MISSING_ROWS = [{
    "id": 601, "contract_id": 42, "review_version": 1, "name": "责任上限", "category": "责任",
    "risk_level": "HIGH", "reason": "关键必备条款缺失", "recommended_clause": "约定累计赔偿上限",
    "missing_type": "KEY_REQUIRED_MISSING", "missing_code": "MISSING_LIABILITY_CAP",
}]
CONTRACT_ROWS = [{
    "id": 42, "name": "示例合同-风险演示.docx", "status": "COMPLETED", "risk_score": 61,
    "risk_count": 1, "created_at": "2026-10-01T10:00:00", "contract_type": "PURCHASE",
}]


class Handler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    feedback_bodies: list[dict] = []
    upload_field: list[str] = []

    def log_message(self, *args):        # 静音
        pass

    # ---------------------------------------------------------------- 工具
    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, code: int, payload, raw: bytes | None = None, ctype="application/json"):
        data = raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self, method: str, body: bytes) -> None:
        path = self.path.split("?")[0]
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        Handler.requests.append({
            "method": method, "path": path, "query": query,
            "auth": self.headers.get("Authorization") or "",
            "content_type": self.headers.get("Content-Type") or "",
            "body": body.decode("utf-8", "replace")[:400],
        })

    # ---------------------------------------------------------------- 路由
    def do_GET(self):                                     # noqa: N802
        self._record("GET", b"")
        path = self.path.split("?")[0]
        if path == f"{PREFIX}/health":
            return self._send(200, {"status": "OK", "database": {"status": "CONNECTED", "engine": "sqlite"}})
        if not self.headers.get("Authorization", "").startswith("Bearer "):
            return self._send(401, {"detail": "not authenticated"})
        if path == f"{PREFIX}/risk-rules":                 # 裸数组（对方 serialize(row) 列表）
            return self._send(200, RULE_ROWS)
        if path == f"{PREFIX}/standard-clauses":
            return self._send(200, STANDARD_ROWS)
        if path == f"{PREFIX}/contracts":                  # {items,total,page,page_size}
            return self._send(200, {"items": CONTRACT_ROWS, "total": 1, "page": 1, "page_size": 20})
        if path == f"{PREFIX}/contracts/42/review-status":  # 真实结构：contract_status + task
            return self._send(200, {"contract_status": "COMPLETED", "warnings": [],
                                    "task": {"status": "COMPLETED", "stage": "DONE",
                                             "progress": 100, "stage_description": "已完成"}})
        if path == f"{PREFIX}/contracts/42/reviews":        # 评审**任务历史**（不是风险！）
            return self._send(200, TASK_ROWS)
        if path == f"{PREFIX}/contracts/42/risks":          # 风险清单
            return self._send(200, RISK_ROWS)
        if path == f"{PREFIX}/contracts/42/missing-clauses":  # 缺失条款
            return self._send(200, MISSING_ROWS)
        if path == f"{PREFIX}/contracts/42/visual-findings":
            return self._send(200, [])
        if path == f"{PREFIX}/system/status":
            return self._send(200, {"backend": {"status": "UP"},
                                    "database": {"status": "CONNECTED", "engine": "sqlite"},
                                    "llm": {"status": "CONNECTED", "provider": "qwen",
                                            "model": "qwen2.5-7b"}})
        if path == f"{PREFIX}/llm/status":                  # 真实形状：status/provider/model/detail
            return self._send(200, {"status": "NOT_CONFIGURED", "provider": "qwen", "model": "",
                                    "mock": False, "detail": "请在 .env 配置模型名称"})
        if path == f"{PREFIX}/dashboard/statistics":
            return self._send(200, {"total_contracts": 3, "completed": 2, "in_progress": 1,
                                    "high_risk_contracts": 1, "today_reviews": 1, "month_reviews": 2,
                                    "average_risk_score": 41.2, "total_risks": 7,
                                    "contract_types": {"PURCHASE": 3}, "risk_levels": {"HIGH": 2},
                                    "top_risks": {}, "trend": []})
        if path == f"{PREFIX}/contracts/42/report/html":
            return self._send(200, None, raw=b"<html>report</html>", ctype="text/html")
        if path == f"{PREFIX}/contracts/42/report/pdf":
            return self._send(200, None, raw=b"%PDF-1.4 fake", ctype="application/pdf")
        return self._send(404, {"detail": f"no route {path}"})

    def do_POST(self):                                     # noqa: N802
        body = self._body()
        self._record("POST", body)
        path = self.path.split("?")[0]
        if path == f"{PREFIX}/auth/login":
            return self._send(200, {"access_token": TOKEN, "token_type": "bearer",
                                    "user": {"id": 1, "username": "demo", "role": "ADMIN"}})
        if not self.headers.get("Authorization", "").startswith(f"Bearer {TOKEN}"):
            return self._send(401, {"detail": "not authenticated"})
        if path == f"{PREFIX}/contracts/upload":
            ctype = self.headers.get("Content-Type") or ""
            # multipart 字段名必须是 file（对方 upload 的形参名）
            found = re.findall(r'name="([^"]+)"', body.decode("utf-8", "replace"))
            Handler.upload_field = found
            if "file" not in found:
                return self._send(422, {"detail": "missing file field"})
            return self._send(201, dict(CONTRACT_ROWS[0]))
        if path == f"{PREFIX}/contracts/42/review":
            return self._send(202, {"task_id": 7, "status": "PENDING"})
        if path.startswith(f"{PREFIX}/risks/") and path.endswith("/feedback"):
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                return self._send(422, {"detail": "bad json"})
            # 按对方 FeedbackInput 校验：is_correct 必填；其余可选且受长度限制
            if not isinstance(payload.get("is_correct"), bool):
                return self._send(422, {"detail": "is_correct required bool"})
            if len(payload.get("comment", "")) > 2000:
                return self._send(422, {"detail": "comment too long"})
            if payload.get("corrected_risk_level") not in (None, "HIGH", "MEDIUM", "LOW"):
                return self._send(422, {"detail": "bad level"})
            Handler.feedback_bodies.append(payload)
            return self._send(200, {"id": 1, "is_correct": payload["is_correct"]})
        return self._send(404, {"detail": f"no route {path}"})


def serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}{PREFIX}"


def main() -> int:
    server, base = serve()
    checks: list[tuple[str, bool, str]] = []
    try:
        client = ContractMindClient(ContractMindConfig(base_url=base, timeout_s=10.0))

        health = client.health()
        checks.append(("① 健康检查（免认证）", bool(health.get("ok")),
                       f"HTTP {health.get('status_code')}"))

        token = client.login("demo", "secret")
        checks.append(("② 登录拿到 access_token", token == TOKEN, token[:12] + "…"))

        # 用同步门面走完整链路（跟面板/CLI 同一实现）。
        # 映射文件指到 qa 目录下的临时文件：这个脚本会真的建映射，
        # 写真实 storage/contractmind_risk_map.json 会把假 id 留在里面。
        sync = ContractMindSync(base_url=base,
                                risk_map_path=ROOT / "storage" / "qa" / "_mock_risk_map.json")
        sync.client._token = token
        sync.logged_in = True

        ok, msg = sync.pull_rules(snapshot_path=ROOT / "storage" / "qa" / "_mock_rules.json")
        checks.append(("③ 拉规则（裸数组响应可解析）", ok and "1 条" in msg, msg))
        ok_std, msg_std = sync.sync_standards()
        checks.append(("④ 同步标准条款（只读源码）", ok_std, msg_std))

        pdf = ROOT / "samples" / "示例合同-风险演示.docx"
        ok, msg, cid = sync.archive_contract(str(pdf), review=True)
        checks.append(("⑤ 归档合同（multipart 字段 file）", ok and cid == 42, f"{msg}；字段={Handler.upload_field}"))

        st = sync.review_status(cid)
        contract_state, task_state = sync.review_state(st)
        checks.append(("⑥ 评审进度按真实结构解析", (contract_state, task_state) == ("COMPLETED", "COMPLETED"),
                       f"contract_status={contract_state} task.status={task_state}"))
        # 这个脚本存在的意义之一：证明"读错键"会被抓出来
        checks.append(("⑥· 证明旧写法（读 status/state）确实读不到",
                       st.get("status") is None and st.get("state") is None,
                       f"响应键={sorted(st)}"))
        checks.append(("⑥b 评审完成判定正确", sync.review_done(st) and not sync.review_failed(st),
                       f"done={sync.review_done(st)}"))
        checks.append(("⑥c 进行中的评审不被误判完成",
                       not sync.review_done({"contract_status": "ANALYZING",
                                             "task": {"status": "RUNNING", "progress": 30}}),
                       "ANALYZING/RUNNING → 未完成"))

        summary = sync.contract_summary(cid)
        checks.append(("⑦ 评审摘要（状态+等级分布，含缺失条款）",
                       summary.get("status") == "COMPLETED" and summary.get("levels") == {"HIGH": 2}
                       and summary.get("total") == 1 and summary.get("missing_count") == 1,
                       f"status={summary.get('status')} total={summary.get('total')} "
                       f"missing={summary.get('missing_count')} levels={summary.get('levels')}"))

        tasks = sync.review_tasks(cid)
        checks.append(("⑦· /reviews 是任务历史，不能被当成风险",
                       len(tasks) == 1 and "risk_type" not in tasks[0] and tasks[0].get("status") == "COMPLETED",
                       f"任务 {len(tasks)} 条，键={sorted(tasks[0])[:5]}"))

        risks = sync.contract_risks(cid)
        checks.append(("⑧ 风险清单取自 /risks",
                       len(risks) == 1 and risks[0]["canonical"] == "ASYMMETRIC_LIABILITY"
                       and risks[0]["risk_level"] == "HIGH" and risks[0]["kind"] == "risk",
                       f"{risks[0]['canonical']} / {risks[0]['risk_level']}"))

        missing = sync.missing_clauses(cid)
        checks.append(("⑧· 缺失条款清单（/missing-clauses）",
                       len(missing) == 1 and missing[0]["kind"] == "missing"
                       and missing[0]["risk_name"] == "责任上限"
                       and missing[0]["risk_level"] == "HIGH",
                       f"{missing[0]['risk_name']} / {missing[0]['risk_level']}"))

        mapping = sync.build_risk_map(cid, local=[{"hit_id": "ASYMMETRIC_LIABILITY:7",
                                                  "risk_type": "ASYMMETRIC_LIABILITY"},
                                                 {"hit_id": "MISSING_LIABILITY_CAP:9",
                                                  "risk_type": "MISSING_LIABILITY_CAP"}])
        checks.append(("⑨ hit→risk 映射（风险 + 缺失条款都参与）",
                       mapping == {"ASYMMETRIC_LIABILITY:7": 501, "MISSING_LIABILITY_CAP:9": 601},
                       str(mapping)))

        # 真回传：直接喂决策给 payload 计划
        from sentinel.decisions import Decision

        decision = Decision(id="d1", hit_id="ASYMMETRIC_LIABILITY:7", action="reject",
                            risk_name="赔偿责任不对等", reason="单方承担全部损失")
        risk_id = mapping[decision.hit_id]
        sync.client.post_feedback(risk_id, feedback_payload(decision))
        checks.append(("⑩ 反馈回传被对方 schema 接受",
                       Handler.feedback_bodies and Handler.feedback_bodies[0]["is_correct"] is False,
                       str(Handler.feedback_bodies[:1])))

        checks.append(("⑪ 报告地址（HTML/PDF 两条）",
                       sync.report_html_url(cid).endswith("/report/html")
                       and sync.report_pdf_url(cid).endswith("/report/pdf"),
                       f"{sync.report_html_url(cid)}"))

        # 请求事实核对：路径前缀、认证头、查询参数
        paths = [r["path"] for r in Handler.requests]
        checks.append(("⑫ 所有请求都带 /api/v1 前缀",
                       all(p.startswith(PREFIX) for p in paths), f"{len(paths)} 个请求"))
        authed = [r for r in Handler.requests if r["path"] != f"{PREFIX}/auth/login"
                  and r["path"] != f"{PREFIX}/health"]
        checks.append(("⑬ 除登录/健康检查外都带 Bearer", all(r["auth"].startswith("Bearer ") for r in authed),
                       f"{len(authed)} 个需认证请求"))
        checks.append(("⑭ 规则拉取带 enabled=true 查询参数",
                       any(r["path"] == f"{PREFIX}/risk-rules" and "enabled=true" in r["query"]
                           for r in Handler.requests),
                       "?enabled=true"))
        listed = sync.client.contracts()
        checks.append(("⑮ 合同列表 {items:[...]} 可解析", len(listed) == 1,
                       str([c.get("name") for c in listed])))

        out = sync.server_overview()
        checks.append(("⑯ 服务端一行（统计+模型，含不可用提示）",
                       out == "合同 3（完成 2） · 风险 7 项 · 均分 41.2　模型 未配置（NOT_CONFIGURED）", out))
    finally:
        server.shutdown()
        for leftover in (ROOT / "storage" / "qa" / "_mock_rules.json",
                         ROOT / "storage" / "qa" / "_mock_risk_map.json"):
            try:
                leftover.unlink(missing_ok=True)
            except Exception:
                pass

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n共 {len(Handler.requests)} 个请求；通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
