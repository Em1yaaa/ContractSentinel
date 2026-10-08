"""ControlCenter × ContractMind 集成自检（不联网：用一个假同步对象顶替真客户端）。

覆盖真实代码路径：状态刷新 → 合同档案下拉 → 选中 → 评审摘要 → 悬浮球角标。
重点是**工作线程 → GUI 线程**的那一段（_CmBridge 信号），它是最容易出错、
又最不容易在单测里发现的地方（跨线程直接改控件会在真机上偶发崩溃/空白）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.control import ControlCenter  # noqa: E402


class FakeOverlay:
    """ControlCenter 只需要 window.set_enabled()。"""

    def __init__(self):
        self.enabled = True

    def set_enabled(self, value):
        self.enabled = bool(value)


class FakeStatus:
    reachable = True
    logged_in = True
    base_url = "http://127.0.0.1:8000/api/v1"
    rule_source = "contractmind"
    rule_count = 42
    rule_version = "8f3a2c19deadbeef"
    standard_clauses = 17
    taxonomy_source = "ContractMind 快照 contractmind_taxonomy.json"
    standards_count = 17
    pending_feedback = 5
    contracts = 7
    message = "服务可达"
    extra = {"server": "合同 12（完成 9）· 风险 34 项 · 均分 41.2　模型 qwen2.5-7b"}

    def to_dict(self):
        return dict(self.__dict__)


class FakeClient:
    def report_pdf_url(self, cid):
        return f"http://127.0.0.1:8000/api/v1/contracts/{cid}/report/pdf"

    def report_html_url(self, cid):
        return f"http://127.0.0.1:8000/api/v1/contracts/{cid}/report/html"


class FakeSync:
    """按真 ContractMindSync 的签名返回罐头数据。"""

    def __init__(self):
        self.client = FakeClient()
        self.calls: list[str] = []
        self.selected = 0
        self.logged_in = True            # 与真门面同形：状态刷新会读它
        self.username = "demo"

    def report_pdf_url(self, cid):
        return self.client.report_pdf_url(cid)

    def report_html_url(self, cid):
        return self.client.report_html_url(cid)

    def status(self, refresh=False, ttl_s=30.0):
        self.calls.append(f"status({refresh})")
        return FakeStatus()

    def sync_standards(self):
        self.calls.append("sync_standards")
        return True, "已同步标准条款库 17 条"

    def contracts_overview(self, limit=8):
        self.calls.append("contracts_overview")
        return [
            {"id": 12, "name": "示例合同-风险演示.docx", "status": "COMPLETED", "risk_count": 8},
            {"id": 11, "name": "采购合同.docx", "status": "ANALYZING", "risk_count": 0},
        ]

    def contract_summary(self, contract_id):
        self.calls.append(f"contract_summary({contract_id})")
        self.selected = contract_id
        return {"contract_id": contract_id, "status": "COMPLETED", "total": 8,
                "levels": {"HIGH": 2, "MEDIUM": 4, "LOW": 2}}

    def contract_risks(self, contract_id, limit=20):
        self.calls.append(f"contract_risks({contract_id})")
        return [
            {"id": 1, "kind": "risk", "risk_type": "ASYMMETRIC_LIABILITY",
             "canonical": "ASYMMETRIC_LIABILITY", "risk_name": "赔偿责任不对等",
             "risk_level": "HIGH", "clause_number": "第四条", "evidence": "", "reason": ""},
            {"id": 2, "kind": "risk", "risk_type": "LONG_PAYMENT_TERM",
             "canonical": "LONG_PAYMENT_TERM", "risk_name": "付款周期过长",
             "risk_level": "LOW", "clause_number": "", "evidence": "", "reason": ""},
        ]

    def missing_clauses(self, contract_id, limit=20):
        self.calls.append(f"missing_clauses({contract_id})")
        return [
            {"id": 9, "kind": "missing", "risk_type": "MISSING_LIABILITY_CAP",
             "canonical": "MISSING_LIABILITY_CAP", "risk_name": "责任上限",
             "risk_level": "MEDIUM", "clause_number": "", "evidence": "", "reason": ""},
        ]

    def reconcile(self, contract_id, local_findings=None):
        self.calls.append(f"reconcile({contract_id})")
        return {"remote_total": 3, "remote_risks": 2, "remote_missing": 1, "local_total": 1,
                "remote_types": ["ASYMMETRIC_LIABILITY", "LONG_PAYMENT_TERM", "MISSING_LIABILITY_CAP"],
                "local_types": ["ASYMMETRIC_LIABILITY"],
                "missing_local": ["LONG_PAYMENT_TERM", "MISSING_LIABILITY_CAP"], "extra_local": [],
                "matched": ["ASYMMETRIC_LIABILITY"]}

    def build_risk_map(self, contract_id):
        self.calls.append(f"build_risk_map({contract_id})")
        return {"h1": 1}


def pump(app, seconds: float = 1.5) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


def main() -> int:
    app = QApplication([])
    settings = type("S", (), {})()
    settings.appearance = type("A", (), {})()
    settings.monitor = type("M", (), {"include_images": False, "poll_interval_ms": 400})()
    # 与 config.Settings 同形：ControlCenter 会读 sync.archive_contracts（打开即自动归档开关）
    settings.sync = type("Y", (), {"archive_contracts": False, "enabled": False})()

    center = ControlCenter(FakeOverlay(), settings, ROOT / "storage" / "qa" / "_settings_test.json")
    center._cm_status_timer.stop()                 # 关掉 15 秒轮询，测试要确定性
    fake = FakeSync()
    center.cm_sync = fake
    center.panel.tabs.setCurrentIndex(1)
    center.panel.show()
    app.processEvents()

    checks: list[tuple[str, bool, str]] = []

    # 1. 状态刷新（后台线程）→ 面板文本 + 悬浮球角标 + 合同档案
    center._cm_refresh_status(force=True)
    pump(app, 2.0)
    checks.append(("后台状态刷到面板", center.panel.lb_cm_state.text() == "已连接",
                   center.panel.lb_cm_state.text()))
    checks.append(("明细行含标准条款库与服务端",
                   "标准条款库：17 条" in center.panel.lb_cm_detail.text()
                   and "qwen2.5" in center.panel.lb_cm_detail.text(),
                   center.panel.lb_cm_detail.text().replace("\n", " | ")[:80]))
    checks.append(("悬浮球角标同步", center.icon.sync_badge == 5 and center.icon.sync_state == "ok",
                   f"{center.icon.sync_badge}/{center.icon.sync_state}"))
    checks.append(("合同档案下拉已填充", center.panel.cb_cm_contract.count() == 2,
                   " | ".join(center.panel.cb_cm_contract.itemText(i)
                              for i in range(center.panel.cb_cm_contract.count()))))
    checks.append(("评审摘要已显示", "高 2" in center.panel.lb_cm_review.text(),
                   center.panel.lb_cm_review.text()))
    checks.append(("风险清单已取回并可展开",
                   center.panel.btn_cm_risks.isVisible() and "赔偿责任不对等" in center.panel.lb_cm_risks.text(),
                   center.panel.lb_cm_risks.text().replace("\n", " | ")[:70]))
    risk_text = center.panel.lb_cm_risks.text()
    checks.append(("对方有本地未框出的被标出",
                   "✓ 高　赔偿责任不对等" in risk_text          # 两边都有 → ✓
                   and "＋ 低　付款周期过长" in risk_text        # 对方有、本地没框出 → ＋
                   and "＋ 中　责任上限（缺失条款）" in risk_text  # 缺失条款也进清单
                   and "本地未框出 2 类：付款周期过长、责任上限" in risk_text,  # 对账行翻成中文名
                   "✓ / ＋ 标记 + 缺失条款 + 对账行"))

    # 2. 选中另一份合同 → 后台取评审摘要
    fake.calls.clear()
    center.panel.select_contract(11)
    pump(app, 1.5)
    checks.append(("选中切换触发评审查询", fake.selected == 11, f"selected={fake.selected}"))
    checks.append(("选中切换不改角标语义", center.icon.sync_badge == 5, str(center.icon.sync_badge)))

    # 3. 「查看报告」用下拉选中的合同，而不是上次归档记录
    center._cm_last_contract_id = lambda: 7          # 上次归档的是 7
    effective = center._cm_effective_contract_id()
    checks.append(("报告取本次选中优先", effective == 11 and center._cm_contract_id == 11,
                   f"effective={effective}（上次归档 7）"))

    # 3b. 报告两种格式：默认 HTML（浏览器直接看），另一颗走 PDF
    import webbrowser as _wb  # noqa: E402

    opened: list[str] = []
    real_open = _wb.open
    _wb.open = lambda url, *a, **k: (opened.append(url), True)[1]
    try:
        center._cm_action("report")
        pump(app, 0.8)
        center._cm_action("report_pdf")
        pump(app, 0.8)
    finally:
        _wb.open = real_open
    checks.append(("查看报告默认开 HTML", any(u.endswith("/report/html") for u in opened),
                   str(opened[:1])))
    checks.append(("报告存 PDF 走 PDF 地址", any(u.endswith("/report/pdf") for u in opened),
                   str(opened[-1:])))

    # 4. 归档后的评审追踪线程能给出摘要并落 risk 映射
    fake.calls.clear()
    center._cm_watch_review(12, tries=1, delay_s=0.01)
    end = time.time() + 3.0
    while time.time() < end and not any(c.startswith("contract_summary") for c in fake.calls):
        app.processEvents()
        time.sleep(0.02)
    checks.append(("归档后追踪评审", any(c.startswith("contract_summary(12)") for c in fake.calls),
                   str(fake.calls[-3:])))

    # 5. 面板摆放：内容变高也不能顶出屏幕（展开风险清单后高度会变）
    center.panel.btn_cm_risks.click()                 # 展开
    app.processEvents()
    center._place_panel()
    app.processEvents()
    from PySide6.QtGui import QGuiApplication  # noqa: E402

    screen = QGuiApplication.primaryScreen().availableGeometry()
    geo = center.panel.geometry()
    inside = (geo.left() >= screen.left() and geo.top() >= screen.top()
              and geo.right() <= screen.right() and geo.bottom() <= screen.bottom())
    checks.append(("展开后面板仍在屏幕内", inside,
                   f"面板 {geo.left()},{geo.top()} {geo.width()}x{geo.height()} / 屏幕 {screen.width()}x{screen.height()}"))
    checks.append(("展开后高度受控（清单已截断）",
                   geo.height() <= screen.height(),
                   f"{geo.height()}px ≤ {screen.height()}px"))
    center.panel.btn_cm_risks.click()                 # 收起
    app.processEvents()

    # 6. 不可达时不能崩，也要给出提示
    class DeadSync(FakeSync):
        def status(self, refresh=False, ttl_s=30.0):
            st = FakeStatus()
            st.reachable = False
            st.logged_in = False
            st.contracts = -1
            st.message = "服务不可达"
            return st

    center.cm_sync = DeadSync()
    center._cm_refresh_status(force=True)
    pump(app, 1.5)
    checks.append(("不可达时降级不崩", center.panel.lb_cm_state.text() == "未连接",
                   center.panel.lb_cm_state.text()))
    checks.append(("不可达时角标转灰", center.icon.sync_state == "off",
                   f"{center.icon.sync_badge}/{center.icon.sync_state}"))

    center.panel.close()
    center.icon.close()
    try:
        (ROOT / "storage" / "qa" / "_settings_test.json").unlink(missing_ok=True)
    except Exception:
        pass

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
