"""离屏自检：ContractMind 一节在设置面板里能建起来、状态能刷、按钮会发信号。

不起覆盖层、不联网：只用 QApplication + ControlPanel，把 ContractMind 的四个动作
接成打印，然后人为调用 set_contractmind_status 检查文本与颜色真的变了。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.control import ControlPanel  # noqa: E402

STATE = {
    "annotations_visible": True,
    "hover_cards": True,
    "border_alpha": 110,
    "border_width": 1.0,
    "hover_grace_ms": 550,
    "hover_pad_y": 14,
    "include_images": False,
    "poll_interval_ms": 400,
    "hotkey": "Ctrl+Alt+H",
}


def main() -> int:
    app = QApplication([])
    checks: list[tuple[str, bool, str]] = []

    panel = ControlPanel(STATE, STATE["hotkey"])
    panel.show()
    app.processEvents()

    # 1. 控件都在
    need = ["lb_cm_state", "lb_cm_detail", "ed_cm_user", "ed_cm_pwd", "btn_cm_login",
            "btn_cm_pull", "btn_cm_archive", "btn_cm_feedback", "btn_cm_report",
            "btn_cm_report_pdf", "cb_cm_contract", "btn_cm_risks", "lb_cm_risks"]
    missing = [n for n in need if not hasattr(panel, n)]
    checks.append(("ContractMind 控件齐备", not missing, f"缺少 {missing}" if missing else f"{len(need)}/{len(need)}"))

    # 2. 状态刷新真的改文本
    panel.set_contractmind_status("已连接", "规则：contractmind · 42 条 · abcd1234\n待回传：3 条", "ok")
    app.processEvents()
    ok = panel.lb_cm_state.text() == "已连接" and "42 条" in panel.lb_cm_detail.text()
    checks.append(("状态文本刷新", ok, f"{panel.lb_cm_state.text()} / {panel.lb_cm_detail.text()[:28]}"))

    # 3. 颜色随 state 变（语气改成动态属性，颜色回变量层，见审查项 8）
    panel.set_contractmind_status("未连接", "服务不可达", "off")
    app.processEvents()
    off_colour = panel.cm_badge.property("tone") == "off"
    panel.set_contractmind_status("登录取失败", "x", "warn")
    app.processEvents()
    warn_colour = panel.cm_badge.property("tone") == "warn"
    checks.append(("状态配色随档位变化", off_colour and warn_colour, f"off={off_colour} warn={warn_colour}"))

    # 4. 动作信号（含报告两种格式）
    seen: list[str] = []
    panel.cm_action.connect(seen.append)
    for btn in (panel.btn_cm_pull, panel.btn_cm_archive, panel.btn_cm_feedback,
                panel.btn_cm_report, panel.btn_cm_report_pdf):
        btn.click()
        app.processEvents()
    checks.append(("五个动作信号",
                   seen == ["pull_rules", "archive", "feedback", "report", "report_pdf"],
                   str(seen)))

    # 5. 登录信号 + 凭据读取
    logins: list[bool] = []
    panel.cm_login_clicked.connect(lambda: logins.append(True))
    panel.ed_cm_user.setText("  demo@x.com  ")
    panel.ed_cm_pwd.setText("secret")
    panel.btn_cm_login.click()
    app.processEvents()
    user, pwd = panel.contractmind_credentials()
    checks.append(("登录信号与凭据", bool(logins) and user == "demo@x.com" and pwd == "secret",
                   f"user={user!r} pwd_len={len(pwd)}"))

    # 6. 密码框不回显
    checks.append(("密码不回显", panel.ed_cm_pwd.echoMode().name == "Password", panel.ed_cm_pwd.echoMode().name))

    width_ok = panel.width() <= 420
    checks.append(("面板宽度合理", width_ok, f"{panel.width()}px"))

    # 7. 合同档案下拉：填充 / 标签 / 选中发信号 / 刷新不打断选中
    picked: list[int] = []
    panel.cm_contract_selected.connect(picked.append)
    items = [
        {"id": 12, "name": "示例合同-风险演示.docx", "status": "COMPLETED", "risk_count": 8},
        {"id": 11, "name": "很长的采购合同名称需要被省略掉不要撑破面板.docx", "status": "ANALYZING", "risk_count": None},
        {"id": 9, "name": "", "status": "FAILED", "risk_count": 0},
    ]
    panel.set_contract_list(items)
    app.processEvents()
    labels = [panel.cb_cm_contract.itemText(i) for i in range(panel.cb_cm_contract.count())]
    ok = (panel.cb_cm_contract.count() == 3 and "已完成" in labels[0] and "风险 8" in labels[0]
          and len(labels[1].split(" · ")[0]) <= 17 and "合同 9" in labels[2])
    checks.append(("合同档案下拉填充", ok, " | ".join(labels)))

    panel.select_contract(11)
    app.processEvents()
    checks.append(("选中合同发信号", picked[-1:] == [11] and panel.selected_contract_id() == 11,
                   f"picked={picked} current={panel.selected_contract_id()}"))

    panel.set_contract_list(items)                     # 同样的列表重复刷新
    app.processEvents()
    checks.append(("重复刷新不丢选中", panel.selected_contract_id() == 11 and picked.count(11) == 1,
                   f"picked={picked}"))

    panel.set_contract_list([*items, {"id": 13, "name": "新合同.docx", "status": "PENDING", "risk_count": 0}])
    app.processEvents()
    checks.append(("列表变化仍保留选中", panel.selected_contract_id() == 11,
                   f"选中 {panel.selected_contract_id()} / 共 {panel.cb_cm_contract.count()} 项"))

    # 8. 评审摘要行
    panel.tabs.setCurrentIndex(1)
    app.processEvents()
    panel.set_contract_review("评审：已完成　风险 8 条（高 2 / 中 4 / 低 2）", "ok")
    app.processEvents()
    ok = panel.lb_cm_review.isVisible() and "高 2" in panel.lb_cm_review.text() \
        and panel.risk_badge.property("tone") == "success"
    checks.append(("评审摘要行显示", ok, panel.lb_cm_review.text()))
    panel.set_contract_review("", "off")
    app.processEvents()
    checks.append(("空摘要自动隐藏", not panel.lb_cm_review.isVisible(), "隐藏"))

    # 9. 风险清单：折叠/展开、空清单自动收起
    panel.set_contract_risks([])
    app.processEvents()
    checks.append(("空风险清单不显示按钮", not panel.btn_cm_risks.isVisible(),
                   f"visible={panel.btn_cm_risks.isVisible()}"))

    lines = ["✓ 高　赔偿责任不对等（第四条）", "＋ 低　付款周期过长", "",
             "＋ 对方有、本地未框出 1 类：付款周期过长"]
    panel.set_contract_risks(lines)
    app.processEvents()
    checks.append(("有清单时出现按钮且默认收起",
                   panel.btn_cm_risks.isVisible() and not panel.risks_expanded(),
                   f"btn={panel.btn_cm_risks.isVisible()} expanded={panel.risks_expanded()}"))
    panel.btn_cm_risks.click()
    app.processEvents()
    checks.append(("点击后展开并显示内容",
                   panel.risks_expanded() and "付款周期过长" in panel.lb_cm_risks.text(),
                   panel.lb_cm_risks.text().replace("\n", " | ")[:60]))
    checks.append(("展开后按钮文字变收起", "收起" in panel.btn_cm_risks.text(),
                   panel.btn_cm_risks.text()))
    panel.btn_cm_risks.click()
    app.processEvents()
    checks.append(("再点收起", not panel.risks_expanded(), panel.btn_cm_risks.text()))
    panel.set_contract_risks([])
    app.processEvents()

    # 10. 本机合同库区块
    panel.set_library("空（打开一份合同就会自动识别并入库）", [], "off")
    app.processEvents()
    checks.append(("合同库为空时只显状态", not panel.btn_cm_lib.isVisible()
                   and "空" in panel.lb_lib_state.text(), panel.lb_lib_state.text()))

    lib_lines = ["10-04 16:47　示例合同-风险演示.docx　3 条　复用过 5 次",
                 "10-04 16:42　新建 DOCX 文档.docx　0 条"]
    panel.set_library("2 份", lib_lines, "ok")
    app.processEvents()
    checks.append(("合同库有记录时出按钮且默认收起",
                   panel.btn_cm_lib.isVisible() and not panel.library_expanded(),
                   f"btn={panel.btn_cm_lib.isVisible()} expanded={panel.library_expanded()}"))
    panel.btn_cm_lib.click()
    app.processEvents()
    checks.append(("展开合同库显示内容",
                   panel.library_expanded() and "示例合同-风险演示.docx" in panel.lb_cm_lib.text()
                   and "收起" in panel.btn_cm_lib.text(),
                   panel.lb_cm_lib.text().replace("\n", " | ")[:56]))
    panel.btn_cm_lib.click()
    app.processEvents()
    checks.append(("再点收起合同库", not panel.library_expanded(), panel.btn_cm_lib.text()))
    panel.set_library("空", [], "off")
    app.processEvents()

    # 11. 悬浮球同步角标：待回传数 + 悬停提示
    from sentinel.control import FloatingIcon  # noqa: E402

    icon = FloatingIcon(enabled=True, exclude_from_capture=False)
    icon.show()
    app.processEvents()
    icon.set_badge(3, "守护中")
    icon.set_sync_badge(5, "ok", "ContractMind 已连接 · 5 条决策待回传")
    app.processEvents()
    tip = icon.toolTip()
    checks.append(("悬浮球同步角标", icon.sync_badge == 5 and icon.sync_state == "ok", f"{icon.sync_badge}/{icon.sync_state}"))
    checks.append(("悬浮球提示含待回传", "5 条决策待回传" in tip and "命中 3 条" in tip, tip.replace("\n", " | ")))

    # 角标真的画出来了：左下角应有与底色不同的非透明像素
    img = icon.grab().toImage()
    def dark_pixel(x0, y0, x1, y1) -> bool:
        for y in range(y0, y1):
            for x in range(x0, x1):
                c = img.pixelColor(x, y)
                if c.alpha() > 200 and c.green() > 130 and c.red() < 120:
                    return True
        return False
    checks.append(("左下角同步点已绘制", dark_pixel(2, icon.SIZE - 20, 19, icon.SIZE - 2),
                   f"{icon.SIZE}px 图标"))

    # 未连接时不显示待回传数（只留灰点）
    icon.set_sync_badge(0, "off", "ContractMind 未连接")
    app.processEvents()
    checks.append(("无待回传时不显数字", icon.sync_badge == 0, icon.toolTip().splitlines()[-1]))
    icon.close()

    panel.close()
    failed = 0
    for name, ok, extra in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} — {extra}")
        failed += 0 if ok else 1
    print(f"\n通过 {len(checks) - failed}/{len(checks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
