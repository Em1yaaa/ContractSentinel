"""登录、图片监控、预筛和混合 DPI 回归；HTTP 用 Mock，存储用临时库。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from PySide6.QtCore import Qt, QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from sentinel.config import Settings
from sentinel.contractmind import ContractMindClient, ContractMindConfig, ContractMindError
from sentinel.contractmind_sync import ContractMindSync
from sentinel.docscan import DocumentScanner, FindingLibrary, STORE_FORMAT
from sentinel.overlay import OverlayWindow
from sentinel.panel import ControlPanel
from sentinel.rules import RuleSet, RuleSpec
from sentinel import gate, roi
from sentinel.dpi import DisplayManager
from types import SimpleNamespace
import threading
from sentinel.control import ControlCenter
from sentinel.docscan import DocFinding


class Fixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_image_viewers_opt_in(self):
        settings = Settings()
        for name in ("photolaunch.exe", "Photos.exe", "WPSPhoto.exe"):
            self.assertFalse(settings.is_monitored(name))
        settings.monitor.include_images = True
        for name in ("photolaunch.exe", "Photos.exe", "WPSPhoto.exe"):
            self.assertTrue(settings.is_monitored(name))
        self.assertFalse(settings.is_monitored("dllhost.exe"))

    def test_scan_image_heading_and_full_page(self):
        text = "合作协议\n甲方：示例甲学院\n乙方：示例乙医院\n双方就合作研究事项达成以下约定，按照约定履行各自义务。"
        self.assertTrue(gate.evaluate("a1.jpg WPS图片", text).is_contract)
        self.assertFalse(gate.evaluate("新闻", "某公司在合同中约定甲方和乙方合作，共同推进项目建设。" * 3).is_contract)
        self.assertFalse(gate.evaluate("规则管理", "合作协议\n甲方乙方\n规则库 添加规则 规则名称").is_contract)
        window = SimpleNamespace(client_origin=(0, 0), client_size=(2880, 1704))
        region = roi.image_roi(window, (0, 0, 2880, 1800))
        self.assertEqual(region.rect, (0, 80, 2880, 1544))
        self.assertEqual(region.reason, "image-page")

    def test_evidence_synonyms_and_negation(self):
        cases = [
            ("UNLIMITED_LIABILITY", "责任方对因本合同产生的一切损失承担无上限责任。", True),
            ("UNLIMITED_LIABILITY", "乙方不承担无上限责任。", False),
            ("UNILATERAL_TERMINATION", "委托方可任意终止本合同。", True),
            ("UNILATERAL_TERMINATION", "委托方不得任意终止本合同。", False),
            ("ASYMMETRIC_LIABILITY", "甲方不承担任何违约责任，乙方应赔偿甲方全部损失。", True),
            ("ASYMMETRIC_LIABILITY", "双方根据过错承担实际损失。", False),
            ("ASYMMETRIC_LIABILITY", "不得要求乙方赔偿甲方全部损失。", False),
        ]
        for kind, text, expected in cases:
            with self.subTest(kind=kind, text=text):
                rule = RuleSpec(code=kind, risk_type=kind)
                self.assertEqual(rule.match(text)[0], expected)
                if expected:
                    self.assertIn(rule.match(text)[1], text)
        self.assertFalse(RuleSpec(code="X", risk_type="UNLIMITED_LIABILITY", enabled=False).match(cases[0][1])[0])

    def test_scanner_preserves_evidence(self):
        kinds = ("UNLIMITED_LIABILITY", "UNILATERAL_TERMINATION", "ASYMMETRIC_LIABILITY")
        text = ("第一条 责任\n责任方对因本合同产生的一切损失承担无上限责任。\n"
                "第二条 解除\n委托方可任意终止本合同，乙方不得请求结算或补偿。\n"
                "第三条 赔偿\n甲方不承担任何违约责任，乙方应赔偿甲方全部损失。")
        rules = RuleSet([RuleSpec(code=k, risk_type=k) for k in kinds], "test", "test-v1")
        with tempfile.TemporaryDirectory() as folder:
            lib = FindingLibrary(Path(folder) / "test.db")
            scanner = DocumentScanner(rules, library=lib)
            findings = scanner.findings_for(text)
            self.assertEqual({f.risk_type for f in findings}, set(kinds))
            for finding in findings:
                self.assertIn(finding.evidence, text)
            lib.close()

    def test_cache_upgrade_keeps_archive_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            lib = FindingLibrary(Path(folder) / "test.db")
            with lib._session() as conn:
                conn.execute("INSERT INTO doc_library (fingerprint,rules_version,format,findings,scanned_at,archived_id,archived_at) VALUES (?,?,?,'[]',1,42,1)", ("fp", "v1", STORE_FORMAT - 1))
            self.assertIsNone(lib.get("fp", "v1"))
            self.assertEqual(lib.archived_id("fp", "v1"), 42)
            self.assertTrue(lib.put("fp", "v1", []))
            self.assertEqual(lib.docs()[0]["archived_id"], 42)
            lib.close()

    def test_remote_unavailable_is_not_empty_review(self):
        sync = ContractMindSync.__new__(ContractMindSync)
        sync.client = Mock()
        sync.logged_in = False
        self.assertIsNone(sync.findings_for_contract(42))
        sync.client.review_status.assert_not_called()
        sync.logged_in = True
        sync.client.review_status.return_value = {"contract_status": "ANALYZING", "task": {"status": "RUNNING"}}
        self.assertIsNone(sync.findings_for_contract(42))
        sync.client.contract_risks.assert_not_called()
        sync.client.review_status.return_value = {"contract_status": "COMPLETED", "task": {"status": "COMPLETED"}}
        sync.client.contract_risks.return_value = []
        self.assertEqual(sync.findings_for_contract(42), [])
        sync.client.contract_risks.side_effect = RuntimeError("offline")
        self.assertIsNone(sync.findings_for_contract(42))

    def test_login_error_and_exact_password(self):
        received = []
        def handler(request):
            import json
            received.append(json.loads(request.content))
            return httpx.Response(401, json={"message": "invalid"})
        client = ContractMindClient(ContractMindConfig(base_url="http://example.test/api/v1"))
        with patch("sentinel.contractmind.client_for", side_effect=lambda *a, **k: httpx.Client(transport=httpx.MockTransport(handler))):
            with self.assertRaisesRegex(ContractMindError, "账号或密码"):
                client.login(" user ", " pass ")
        self.assertEqual(received, [{"username": "user", "password": " pass "}])
        self.assertIsNone(client._token)

    def test_panel_layout_and_login_feedback(self):
        panel = ControlPanel({"base_url": "http://127.0.0.1:8001/api/v1"}, "F8", "F9")
        panel.fit_height(700)
        panel.show()
        self.app.processEvents()
        self.assertEqual([panel.tabs.tabText(i) for i in range(3)], ["连接", "当前合同", "标注设置"])
        self.assertLess(panel.footer.height(), 80)
        viewport = panel.scroll.viewport()
        for widget in (panel.ed_cm_user, panel.ed_cm_pwd, panel.btn_cm_login):
            rect = widget.rect().translated(widget.mapTo(viewport, widget.rect().topLeft()))
            self.assertTrue(viewport.rect().contains(rect), f"login field clipped: {rect}")
        panel.set_login_busy(True)
        self.assertFalse(panel.btn_cm_login.isEnabled())
        panel.set_login_result(False, "账号或密码不正确，请检查服务地址。")
        panel.set_contractmind_status("已连接（未登录）", "规则：19 条", "warn")
        self.assertIn("账号或密码", panel.lb_login_result.text())
        panel.ed_cm_pwd.setText("secret")
        panel.set_login_result(True, "已登录")
        self.assertEqual(panel.ed_cm_pwd.text(), "")
        panel._render_meta("服务端：风险 9 项 · 均分 95")
        self.assertEqual(panel.lb_score.property("tone"), "danger")
        out = ROOT / "storage" / "qa"
        out.mkdir(parents=True, exist_ok=True)
        for i, name in enumerate(("connection", "contract", "settings")):
            panel.tabs.setCurrentIndex(i)
            self.app.processEvents()
            panel.grab().save(str(out / f"panel-fixed-{name}.png"))
        panel.close()

    def test_mixed_dpi_coordinates_use_window_dpr(self):
        # 同一个 QPainter 的缩放不能跟随目标显示器变化；含负坐标屏幕。
        fake = Mock()
        fake.devicePixelRatioF.return_value = 2.0
        fake._scale_at = lambda x, y: OverlayWindow._scale_at(fake, x, y)
        fake._origin_physical.return_value = (-1920, 0)
        for rect in ((100, 200, 500, 240), (-1800, 300, -1400, 340)):
            x, y, w, h = OverlayWindow._to_logical_rect(fake, rect)
            self.assertEqual((round(x * 2 - 1920), round(y * 2), round(w * 2), round(h * 2)),
                             (rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]))

    def test_native_overlay_covers_virtual_desktop(self):
        import win32gui
        display = DisplayManager()
        window = OverlayWindow(display, exclude_from_capture=True)
        window.show()
        loop = QEventLoop()
        QTimer.singleShot(350, loop.quit)
        loop.exec()
        self.assertEqual(win32gui.GetWindowRect(int(window.winId())), display.virtual_bounds())
        window.close()

    def test_exact_archived_fingerprint_beats_similar_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            lib = FindingLibrary(Path(temp) / "docs.db")
            scanner = DocumentScanner(library=lib)
            text = "技术服务合同\n甲方：甲\n乙方：乙\n" + "服务内容双方共同确认。" * 45
            key = scanner._key(text)
            lib.mark_archived(key, scanner.version, 20)
            finding = DocFinding.from_remote_risk({"id": 3, "evidence": "服务内容双方共同确认。"}, 20)
            scanner.contract_matcher = Mock(return_value=(19, 99, "相似模板"))
            scanner.remote_resolver = Mock(return_value=[finding])
            self.assertEqual(scanner.findings_for(text), [finding])
            scanner.contract_matcher.assert_not_called()
            scanner.remote_resolver.assert_called_once_with(20)

    def test_completed_zero_overrides_local_risks(self):
        with tempfile.TemporaryDirectory() as temp:
            lib = FindingLibrary(Path(temp) / "docs.db")
            scanner = DocumentScanner(library=lib)
            text = "合同\n乙方承担无上限责任。\n" + "服务内容由双方共同确认。" * 5
            scanner.findings_for(text)
            lib.put_remote(scanner._key(text), 19, [])
            self.assertEqual(scanner.findings_for(text), [])
            self.assertEqual(scanner.last_source, "contractmind")
            self.assertEqual(scanner.last_remote_contract, 19)

    def test_remote_cache_is_bound_to_document_and_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            scanner = DocumentScanner(library=FindingLibrary(Path(temp) / "docs.db"))
            a = DocFinding.from_remote_risk({"id": 1, "evidence": "A"}, 10)
            b = DocFinding.from_remote_risk({"id": 2, "evidence": "B"}, 11)
            scanner.remote_resolver = Mock(side_effect=[[a], [b]])
            self.assertEqual(scanner.findings_for("甲合同" * 20, contract_id=10), [a])
            self.assertEqual(scanner.findings_for("乙合同" * 20, contract_id=11), [b])
            self.assertEqual(scanner.findings_for("甲合同" * 20, contract_id=10), [a])
            self.assertEqual(scanner.remote_resolver.call_count, 2)

    def test_pending_or_network_failure_does_not_store_empty_result(self):
        sync = ContractMindSync.__new__(ContractMindSync)
        sync.findings_for_contract = Mock(return_value=None)
        with patch("sentinel.docscan.FindingLibrary") as library:
            self.assertEqual(sync.fetch_and_store_risks(20, "fp"), -1)
            library.assert_not_called()

    @staticmethod
    def watch_center():
        center = ControlCenter.__new__(ControlCenter)
        center._current_fingerprint = "doc-A"
        center._cm_watchers, center._cm_review_synced = set(), set()
        center._cm_watch_retry = {}
        center._cm_watch_lock = threading.Lock()
        center._cm_watch_stop = Mock()
        center._cm_watch_stop.is_set.return_value = False
        center._cm_watch_stop.wait.return_value = False
        center.cm_sync = Mock(logged_in=True)
        center._cm_bridge = Mock()
        center._cm_archive_ui = Mock()
        center._cm_load_contracts = Mock()
        center._cm_apply_remote_risks = Mock(return_value=2)
        return center

    def test_watch_continues_past_old_six_poll_limit(self):
        center = self.watch_center()
        center.cm_sync.contract_summary.side_effect = ([{"status": "REVIEWING"}] * 7
                                                        + [{"status": "COMPLETED", "total": 2}])
        with patch("sentinel.control.threading.Thread") as thread:
            thread.side_effect = lambda *, target, **kwargs: SimpleNamespace(start=target)
            center._cm_watch_review(20, fingerprint="doc-A")
        self.assertEqual(center.cm_sync.contract_summary.call_count, 8)
        center._cm_apply_remote_risks.assert_called_once_with(20, "doc-A")
        self.assertIn((20, "doc-A"), center._cm_review_synced)
        # 已同步的合同不反复发起新线程。
        with patch("sentinel.control.threading.Thread") as thread:
            center._cm_watch_review(20, fingerprint="doc-A")
            thread.assert_not_called()

    def test_old_review_completion_does_not_attach_to_new_document(self):
        center = self.watch_center()
        center._current_fingerprint = "doc-B"
        center.cm_sync.contract_summary.return_value = {"task_status": "SUCCESS", "total": 2}
        with patch("sentinel.control.threading.Thread") as thread:
            thread.side_effect = lambda *, target, **kwargs: SimpleNamespace(start=target)
            center._cm_watch_review(20, fingerprint="doc-A")
        center._cm_apply_remote_risks.assert_called_once_with(20, "doc-A")
        center._cm_bridge.review.emit.assert_not_called()
        center._cm_archive_ui.assert_not_called()

    def test_old_document_sync_does_not_refresh_current_overlay(self):
        center = self.watch_center()
        del center._cm_apply_remote_risks
        center._current_fingerprint = "doc-B"
        center.cm_sync.fetch_and_store_risks.return_value = 2
        center.on_remote_ready = Mock()
        self.assertEqual(center._cm_apply_remote_risks(20, "doc-A"), 2)
        center.cm_sync.fetch_and_store_risks.assert_called_once_with(20, "doc-A")
        center.on_remote_ready.assert_not_called()

    def test_reopening_archived_contract_resumes_watch_without_upload(self):
        center = self.watch_center()
        center._rules_version = Mock(return_value="rules-v1")
        center._cm_note_once = Mock()
        center._cm_watch_review = Mock()
        with patch("sentinel.docscan.FindingLibrary") as library:
            library.return_value.archived_id.return_value = 20
            center.maybe_auto_archive("D:/contracts/SER-003.docx", "SER-003.docx", "doc-A")
        center._cm_watch_review.assert_called_once_with(20, fingerprint="doc-A", name="SER-003.docx")
        center.cm_sync.archive_contract.assert_not_called()

    def test_missing_clause_number_is_not_source_evidence(self):
        finding = DocFinding.from_remote_risk({"id": 1, "clause_number": "第3条"}, 20)
        self.assertEqual(finding.evidence, "")

    def test_expanded_card_has_original_and_reason_without_overlap(self):
        from sentinel.overlay import Hit
        window = OverlayWindow(DisplayManager())
        hit = Hit(hit_id="test", rect=(0, 0, 300, 60), level="HIGH", risk_type="TEST",
                  evidence="第3条\n甲方在验收通过后支付全部价款。", reason="明确付款条件与期限。",
                  expanded=True)
        rows = window.card_layout(hit, (20, 20, window.CARD_WIDTH, window._card_height(hit)))
        self.assertIn("original", rows)
        self.assertIn("reason", rows)
        self.assertLess(rows["original"][1] + rows["original"][3], rows["reason"][1])
        self.assertLess(rows["reason"][1] + rows["reason"][3], rows["potential"][1])
        window.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
