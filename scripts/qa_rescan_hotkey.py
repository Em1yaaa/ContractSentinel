"""自检：**「立即重新框选」快捷键**（默认 F9）+ 这一轮的提速参数。

用户要求（2026-10-07）：
  ① "缩短框选延迟，感觉要等半天" —— 扫描后的等待原来是"冷却 3s + 文档模式最小间隔 2.5s +
     画面稳定 0.6s"叠加，现在要压到 1 秒以内，同时保留 CPU 保护（别人忙就不扫）；
  ② "给一个刷新检测的快捷键（重新框选的快捷键）" —— 漏框/忘框时按一下立刻重扫，
     不受冷却/次数上限/稳定判定限制（机器极忙时例外，会在日志里说明）。

这个脚本不碰屏幕、不碰 Word：只验证常量、快捷键解析、面板与引擎的行为。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel import config  # noqa: E402
from sentinel import rules as rules_mod  # noqa: E402
from sentinel.control import (  # noqa: E402
    DEFAULT_RESCAN_HOTKEY,
    HotkeyManager,
    MOD_NOREPEAT,
    PRESET_HOTKEYS,
    ControlPanel,
    parse_hotkey,
)
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.overlay import Hit  # noqa: E402
from scripts.demo_overlay import DemoEngine  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f" {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    QApplication.instance() or QApplication(sys.argv[:1])

    # ── ① 快捷键本身 ──────────────────────────────────────────────────────────
    check("① F9 能解析成可注册的虚拟键", parse_hotkey("F9") == (MOD_NOREPEAT, 0x78),
          str(parse_hotkey("F9")))
    check("① 组合键也能解析（Ctrl+Alt+R）", parse_hotkey("Ctrl+Alt+R") is not None, "")
    check("① 默认就是 F9", DEFAULT_RESCAN_HOTKEY == "F9", DEFAULT_RESCAN_HOTKEY)
    check("① 预设里含 F9 和 F10（面板能选）",
          "F9" in PRESET_HOTKEYS and "F10" in PRESET_HOTKEYS, str(PRESET_HOTKEYS))
    check("① 设置里有 rescan_hotkey 字段且默认 F9",
          config.Settings().appearance.rescan_hotkey == "F9", "")

    # ── ② 面板：多了一行"立即重新框选的快捷键"，值会一起发出来 ──────────────
    state = {"annotations_visible": True, "hover_cards": True, "border_alpha": 110,
             "border_width": 1.0, "hover_grace_ms": 550, "hover_pad_y": 14, "hover_pad_x": 12,
             "include_images": False, "poll_interval_ms": 400, "hotkey": "F8",
             "rescan_hotkey": "F10", "auto_archive": False}
    panel = ControlPanel(state, state["hotkey"], state["rescan_hotkey"])
    check("② 面板显示当前重新框选快捷键", panel.cb_rescan.currentText() == "F10",
          panel.cb_rescan.currentText())
    got: list[dict] = []
    panel.settings_changed.connect(lambda v: got.append(v))
    panel.cb_rescan.setCurrentText("F9")
    check("② 改下拉框只是待应用（没点应用不落盘）", not got,
          f"已发出 {len(got)} 次")
    check("② 待应用时「应用」按钮被点亮", panel.btn_apply_rescan.isEnabled(), "")
    panel.btn_apply_rescan.click()
    check("② 点应用会带出 rescan_hotkey", bool(got) and got[-1].get("rescan_hotkey") == "F9",
          str(got[-1].get("rescan_hotkey") if got else None))
    check("② 应用后按钮回到未激活（已注册==待应用）", not panel.btn_apply_rescan.isEnabled(), "")
    panel.set_rescan_result("已注册：F9（按一下立刻重新框选）", ok=True)
    check("② 面板能显示注册结果", "已注册" in panel.lb_rescan.text(), panel.lb_rescan.text())
    panel.close()

    # ── ③ 快捷键管理器：三条快捷键各用各的 id（互不抢） ─────────────────────
    ids = []
    for i in (1, 2, 3):
        mgr = HotkeyManager(0, i)
        ids.append(mgr.hotkey_id)
        mgr.unregister()
    check("③ 隐藏/面板/重新框选各占一个注册号", ids == [1, 2, 3], str(ids))

    # ── ④ 引擎：手动刷新要真的清场、绕过节流，而且只生效一次 ────────────────
    settings = config.Settings.load()
    engine = DemoEngine(settings, DisplayManager(settings.dpi), rules_mod.load_rules(),
                        any_window=True, overlay_hwnd=0)
    engine._scan_times = [0.0, 0.0]                      # 假装"本分钟已经扫满"
    engine._next_scan_allowed = 1e9                      # 假装"还在冷却里"
    engine._set_hits([Hit(hit_id="h1", rect=(10, 10, 100, 30), level="HIGH",
                          risk_type="LONG_PAYMENT_TERM", risk_name="付款周期过长")])
    engine.anchors.remember_ui_state(engine._current_hits())

    msg = engine.force_rescan("测试刷新")
    check("④ force_rescan 立刻回话（界面马上有反馈）", "重新" in msg, msg)
    check("④ 只是置了请求（清场交给采集线程）", engine._manual_rescan == "测试刷新", "")
    did = engine._consume_manual_rescan()
    check("④ 消费请求返回 True", did is True, "")
    check("④ 旧框已丢弃", engine._current_hits() == [], "")
    check("④ 定位锚点已清空", not engine.anchors.anchors, "")
    check("④ 冷却被放行", engine._next_scan_allowed == 0.0, "")
    check("④ 本分钟次数上限被放行（手动刷新不该被节流拦住）", engine._scan_times == [], "")
    check("④ 这一轮强制真的扫（不再被'画面没变'跳过）", engine._force_next_analyze is True, "")
    check("④ 只生效一次（不会每轮都清场）",
          engine._consume_manual_rescan() is False and engine._manual_rescan == "", "")

    # ── ④b 刷新不能把好框弄丢：这一帧没定位到时，要把原来的框还回去 ──────────
    engine._set_hits([Hit(hit_id="k1", rect=(10, 10, 100, 30), level="HIGH",
                          risk_type="LONG_PAYMENT_TERM", risk_name="付款周期过长")])
    before_hits = engine._current_hits()
    engine.force_rescan("测试刷新")
    engine._consume_manual_rescan()
    check("④b 清场前先把原来的框记了一份", len(engine._rescan_prev_hits) == 1, "")

    class _Outcome:                     # 模拟"这一帧一条都没定位到"
        hits: list = []

    empty_outcome = _Outcome()
    kept = engine._rescan_fallback(empty_outcome)
    check("④b 没定位到 → 原来的框还回来了（不会变成清空）",
          kept is True and [h.hit_id for h in empty_outcome.hits] == ["k1"],
          str([h.hit_id for h in empty_outcome.hits]))
    check("④b 还回去之后允许尽快自动重试", engine.tracker._last_analyzed_signature is None, "")

    engine.force_rescan("测试刷新")
    engine._consume_manual_rescan()
    fresh = _Outcome()
    fresh.hits = [Hit(hit_id="n1", rect=(1, 1, 5, 5), level="LOW", risk_type="X")]
    check("④b 定位到了就用新的（不会被旧框顶掉）",
          engine._rescan_fallback(fresh) is False
          and [h.hit_id for h in fresh.hits] == ["n1"], str([h.hit_id for h in fresh.hits]))
    check("④b 没有待还的框时不做事", engine._rescan_fallback(fresh) is False, "")
    check("④b 之前的框确实记过一份（对照）", len(before_hits) == 1, "")

    # ── ⑤ 提速后的等待参数（用户要的是"按下去一两秒就出框"） ────────────────
    check("⑤ 扫完冷却 ≤ 1 秒（原 3 秒）", engine.scan_cooldown_s <= 1.0,
          f"{engine.scan_cooldown_s}s")
    check("⑤ 文档模式最小间隔 ≤ 1 秒（原 2.5 秒）", engine.doc_min_interval_ms <= 1000.0,
          f"{engine.doc_min_interval_ms}ms")
    check("⑤ 画面稳定判定 ≤ 0.3 秒（原 0.6 秒）", engine.tracker.stable_ms <= 300.0,
          f"{engine.tracker.stable_ms}ms")
    check("⑤ 两次分析最小间隔 ≤ 0.5 秒（原 0.8 秒）", engine.tracker.min_interval_ms <= 500.0,
          f"{engine.tracker.min_interval_ms}ms")
    check("⑤ 每分钟次数上限放宽到 ≥20（否则 0.8 秒冷却用不上）",
          engine.scan_budget_per_min >= 20, f"{engine.scan_budget_per_min}/min")
    check("⑤ CPU 保护仍在：别人极忙就不扫（≥95%，连续 3 次）",
          engine.max_cpu_load >= 0.9 and engine.busy_streak_required >= 3,
          f"max={engine.max_cpu_load} streak={engine.busy_streak_required}")

    failed = [x for x in RESULTS if not x[1]]
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
