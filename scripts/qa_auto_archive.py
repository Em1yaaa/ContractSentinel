"""「打开即自动归档」开关自检。

这条开关会**写 ContractMind 的数据库、并把合同正文发过去**，所以它的行为必须钉死：
  1. 默认**关**：没开时一行都不该上传；
  2. 开关状态要能持久化到设置文件（重启还记得）；
  3. 开启后：同一份合同**只自动归档一次**（按文档指纹去重）；
  4. 未登录时只提示、不上传、不报错；
  5. 没有磁盘路径（未保存的新建文档）不上传；
  6. 上传走的是与手动「归档当前合同」**同一个函数**（不是另写一套）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from sentinel import config  # noqa: E402
from sentinel.control import ControlCenter  # noqa: E402
from sentinel.docscan import FindingLibrary, STORE_FORMAT  # noqa: E402


class FakeOverlay:
    def set_enabled(self, value):
        pass


class FakeStatus:
    reachable = True
    logged_in = True
    base_url = "http://127.0.0.1:8000/api/v1"
    rule_source = "contractmind"
    rule_count = 19
    rule_version = "75ea70fafcf9228d"
    taxonomy_source = "ContractMind 快照"
    standards_count = 17
    pending_feedback = 0
    contracts = 0
    message = "服务可达"
    extra = {}


class FakeSync:
    def __init__(self, logged_in=True):
        self.logged_in = logged_in
        self.archived: list[str] = []
        self.client = type("C", (), {"report_pdf_url": lambda _s, c: "u",
                                     "report_html_url": lambda _s, c: "u"})()

    def status(self, refresh=False, ttl_s=30.0):
        return FakeStatus()

    def archive_contract(self, path, review=True):
        self.archived.append(path)
        return True, "已归档（contract_id=77）", 77

    def contract_summary(self, contract_id):
        return {}

    def contract_risks(self, contract_id, limit=20):
        return []

    def missing_clauses(self, contract_id, limit=20):
        return []

    def reconcile(self, contract_id, local_findings=None):
        return {}

    def contracts_overview(self, limit=8):
        return []

    def build_risk_map(self, contract_id):
        return {}


def main() -> int:
    app = QApplication([])
    cfg = ROOT / "storage" / "qa" / "_settings_archive_test.json"
    cfg.unlink(missing_ok=True)
    lib_path = ROOT / "storage" / "qa" / "_lib_archive_test.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(lib_path) + suffix).unlink(missing_ok=True)

    settings = config.Settings()
    settings.appearance.icon_pos = None
    center = ControlCenter(FakeOverlay(), settings, cfg)
    center._cm_status_timer.stop()
    center._lib_timer.stop()
    # 测试绝不能写真实的 last_contract.json —— 之前就是这么把 contract_id=77 / F:/x/合同.docx
    # 写进了真实存储，面板的「查看报告」于是指向一个不存在的合同。
    center.last_contract_path = ROOT / "storage" / "qa" / "_last_contract_test.json"
    checks: list[tuple[str, bool, str]] = []

    # 1) 默认关，且面板上的勾也是没勾
    checks.append(("① 默认关", not center.auto_archive_on and not center.panel.sw_cm_archive.isChecked(),
                   f"settings.sync.archive_contracts={center.settings.sync.archive_contracts}"))
    fake = FakeSync()
    center.cm_sync = fake
    center.maybe_auto_archive("F:/x/合同.docx", "合同.docx", "FP-1")
    app.processEvents()
    checks.append(("①b 关着时一行都不上传", fake.archived == [], str(fake.archived)))

    # 2) 勾上 → 写入设置并持久化
    # TokenSwitch 的程序赋值用于初始化，不发出用户操作信号；用键盘操作验证开关。
    QTest.keyClick(center.panel.sw_cm_archive, Qt.Key_Space)
    app.processEvents()
    checks.append(("② 勾上后生效", center.auto_archive_on, "settings.sync.archive_contracts=True"))
    saved = config.Settings.load(cfg)
    checks.append(("②b 持久化到设置文件", saved.sync.archive_contracts,
                   f"重读={saved.sync.archive_contracts}"))

    # 3) 开启后归档一次；同一份指纹再来不重复
    import sentinel.docscan as docscan_mod

    real_lib = FindingLibrary(lib_path)
    orig_lib = docscan_mod.FindingLibrary
    docscan_mod.FindingLibrary = lambda *a, **k: real_lib      # 让钩子用测试库
    try:
        center.maybe_auto_archive("F:/x/合同.docx", "合同.docx", "FP-1")
        import time

        # 等"上传完成 + 归档号落库"两件事都发生。
        # 只等 fake.archived 是不够的：archive_contract() 一返回就 append 了，
        # 而 mark_archived() 在它之后执行——直接断言会撞上竞态。
        deadline = time.time() + 5.0
        while time.time() < deadline:
            app.processEvents()
            if fake.archived and real_lib.archived_id("FP-1", center._rules_version()):
                break
            time.sleep(0.05)
        checks.append(("③ 开启后自动归档一次", fake.archived == ["F:/x/合同.docx"],
                       str(fake.archived)))
        got_id = real_lib.archived_id("FP-1", center._rules_version())
        checks.append(("③b 归档号记进了合同库", got_id == 77,
                       f"archived_id={got_id}（规则版本 {center._rules_version()[:8]}）"))
        center.maybe_auto_archive("F:/x/合同.docx", "合同.docx", "FP-1")
        app.processEvents()
        time.sleep(0.4)
        app.processEvents()
        checks.append(("③c 同一份只归档一次", fake.archived == ["F:/x/合同.docx"],
                       f"上传次数={len(fake.archived)}"))

        # 4) 未登录 → 不上传
        center.cm_sync = FakeSync(logged_in=False)
        center.maybe_auto_archive("F:/x/另一份.docx", "另一份.docx", "FP-2")
        app.processEvents()
        checks.append(("④ 未登录时不上传", center.cm_sync.archived == [], str(center.cm_sync.archived)))

        # 5) 没有磁盘路径 → 不上传
        center.cm_sync = FakeSync()
        center.maybe_auto_archive("", "未保存的新建文档.docx", "FP-3")
        app.processEvents()
        checks.append(("⑤ 未保存文档不上传", center.cm_sync.archived == [], str(center.cm_sync.archived)))

        # 6) 用的是与手动归档同一个方法
        import inspect

        src = inspect.getsource(ControlCenter.maybe_auto_archive)
        checks.append(("⑥ 复用存档归档函数（不另写一套）",
                       "self.cm_sync.archive_contract(" in src and "client.upload" not in src,
                       "调用 cm_sync.archive_contract()"))

        # 7) 用户要求：**筛出 0 条问题的合同也要归档**（0 条只是"不用框选"，不是"不用记档"）
        clean = ROOT / "samples" / "示例合同-无风险模板.txt"
        clean.write_text(
            "技术服务合同（测试用模板）\n甲方：华信科技有限公司\n乙方：启明信息技术有限公司\n"
            "第一条 服务内容\n乙方向甲方提供系统开发与部署服务。\n"
            "第二条 价款与支付\n总价款人民币 1,200,000 元，签订后 7 日内支付 30%，"
            "初验后 10 日内支付 40%，终验后 30 日内支付 30%。\n"
            "第三条 验收\n验收按附件约定的功能与性能指标测试，不以甲方主观满意作为唯一判定标准。\n"
            "第四条 违约责任\n每逾期一日按合同总金额 0.05% 支付违约金，累计不超过合同总金额的 15%。\n"
            "第五条 解除\n任何一方不得无理由单方随意解除合同；根本违约经书面催告 15 日未纠正方可解除。\n"
            "第六条 保密\n保密期限为合同终止后 3 年；信息已公开或依法需披露时义务免除。\n"
            "第七条 其他\n争议提交甲方所在地人民法院诉讼解决。\n",
            encoding="utf-8")
        from sentinel import rules as R
        from sentinel.docscan import DocumentScanner

        rs = R.load_rules()
        zero = DocumentScanner(rule_set=rs).findings_for(
            clean.read_text(encoding="utf-8"), title=clean.name, path=str(clean))
        checks.append(("⑦ 这份干净合同确实筛出 0 条", len(zero) == 0,
                       f"{rs.source} {rs.count} 条规则 → {len(zero)} 条"))
        center.cm_sync = FakeSync()
        center.maybe_auto_archive(str(clean), clean.name, "FP-CLEAN")
        deadline = time.time() + 5.0
        while time.time() < deadline and not center.cm_sync.archived:
            app.processEvents()
            time.sleep(0.05)
        checks.append(("⑦b 0 条问题照样自动归档", center.cm_sync.archived == [str(clean)],
                       f"上传了 {len(center.cm_sync.archived)} 次"))
        clean.unlink(missing_ok=True)

        # 8) 归档必须在「合同闸门」之后：非合同文档不许上传
        import scripts.demo_overlay as app_mod

        cycle_src = inspect.getsource(app_mod.DemoEngine._cycle)
        gate_at = cycle_src.find("if not gate_result.is_contract:")
        hook_at = cycle_src.find("self.auto_archive_hook(")
        checks.append(("⑧ 归档在闸门之后（非合同不上传）",
                       gate_at >= 0 and hook_at > gate_at,
                       f"闸门@{gate_at} < 归档@{hook_at}"))
        checks.append(("⑧b 0 条时给出明确说明（不是静默）",
                       "[本地预筛]" in cycle_src and "_no_risk_reported" in cycle_src
                       and "不代表完整审核无风险" in cycle_src,
                       "说明本地零命中不等于完整审核无风险"))

        # 9) 面板必须把"检测到合同 / 归档进度"展示出来（用户明确要求的可见性）
        checks.append(("⑨ 面板有常驻归档状态行", hasattr(center.panel, "lb_cm_archive"),
                       "lb_cm_archive"))
        center.panel.set_archive_state("归档：检测到合同「测试.docx」· 待归档（自动归档开关未开）", "warn")
        # 不要 processEvents：后台归档线程的队列事件会立刻把这一行覆盖掉（那是正确行为，
        # 但会让断言变成看运气）。这里只验"面板接得住并显示得出来"。
        checks.append(("⑨b 能显示「检测到合同」", "检测到合同" in center.panel.lb_cm_archive.text(),
                       center.panel.lb_cm_archive.text()[:46]))
        center.panel.set_archive_state("归档：已归档 #3｜测试.docx　评审中 40%（ANALYZING）", "busy")
        checks.append(("⑨c 能显示归档号与评审进度",
                       "#3" in center.panel.lb_cm_archive.text()
                       and "40%" in center.panel.lb_cm_archive.text(),
                       center.panel.lb_cm_archive.text()[:46]))
        checks.append(("⑨d 关闭开关时明确说明原因",
                       "开关未开" in inspect.getsource(ControlCenter.maybe_auto_archive),
                       "「自动归档开关未开」分支"))
        checks.append(("⑨e 未登录时明确说明原因",
                       "无法归档（未登录）" in inspect.getsource(ControlCenter.maybe_auto_archive),
                       "「未登录」分支"))

        # 10) 磁盘兜底：WPS 多实例时 COM 看不到的文档，按文件名从磁盘读出正文
        from sentinel.document import DocumentResolver

        probe = ROOT / "samples" / "示例合同-风险演示.docx"
        text = DocumentResolver.read_file_text(probe)
        checks.append(("⑩ 能从磁盘直接读 .docx 正文", len(text) > 100,
                       f"{probe.name} → {len(text)} 字"))
        checks.append(("⑩b 解析器带磁盘兜底路径",
                       hasattr(DocumentResolver, "_from_disk")
                       and "source=\"disk\"" in inspect.getsource(DocumentResolver._from_disk),
                       "_from_disk 存在且标记 source=disk"))

        # 11) 钩子必须挂在**跑 _cycle 的那个对象**上。
        #     真事故：写成 `app.auto_archive_hook = ...`，而 `_cycle` 是 DemoEngine 的方法，
        #     于是自动归档从来没被调用过（用户开了开关却永远不归档）。
        import scripts.demo_overlay as overlay_mod

        main_src = inspect.getsource(overlay_mod.main)
        checks.append(("⑪ 钩子挂在 DemoEngine 上（不是 OverlayApp）",
                       "engine.auto_archive_hook = control.maybe_auto_archive" in main_src,
                       "engine.auto_archive_hook = …"))
        checks.append(("⑪b _cycle 读的也是同一个属性",
                       "self.auto_archive_hook" in cycle_src,
                       "self.auto_archive_hook（DemoEngine._cycle）"))
        checks.append(("⑪c 手动归档会写归档标记（避免重复上传）",
                       "def _cm_mark_archived" in inspect.getsource(ControlCenter)
                       and "_cm_mark_archived(path" in inspect.getsource(ControlCenter._cm_action),
                       "手动归档调用 _cm_mark_archived"))
    finally:
        docscan_mod.FindingLibrary = orig_lib

    center.panel.close()
    center.icon.close()
    real_lib.close()
    for p in (cfg, lib_path, center.last_contract_path):
        for suffix in ("", "-wal", "-shm", ".json"):
            Path(str(p) + suffix).unlink(missing_ok=True)

    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
