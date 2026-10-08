"""自检：合同**缺少条款**（没有原文可框选）时，悬浮球旁边的红色提示。

用户要求（2026-10-07）：
  * 缺条款/没内容 → 框不出来时，在**悬浮球左侧**弹一条红色提示；
    如果悬浮球不在屏幕右缘（右侧有地方），就弹在**右侧**；
  * **只有没打开设置面板时才显示**；打开了就不显示（这时先记下，关掉面板再弹）；
  * 同一份合同 + 同一批条款只提示一次；过一会儿自己消失；点它打开设置面板。

不联网：用假同步对象按真签名返回罐头数据，走的是真代码路径
（后台线程 → _CmBridge.missing 信号 → GUI 线程弹卡）。

用法：.venv\\Scripts\\python.exe scripts\\qa_missing_toast.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sentinel.control import ControlCenter, MissingToast  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f" {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail else ""))


def pump(app, seconds: float = 1.2) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


def near(got: tuple[int, int, int], want: str, tol: int = 14) -> bool:
    w = tuple(int(want[i:i + 2], 16) for i in (1, 3, 5))
    return all(abs(a - b) <= tol for a, b in zip(got, w))


class FakeOverlay:
    def set_enabled(self, value):
        self.enabled = bool(value)


class FakeSync:
    """按真 ContractMindSync 的签名返回罐头数据；missing 里放 5 条，用来验证折叠显示。"""

    def __init__(self, names: list[str] | None = None):
        self.logged_in = True
        self.username = "demo"
        self.client = type("C", (), {})()
        self._names = names or ["责任上限", "争议解决", "不可抗力", "合同变更", "通知送达"]

    def missing_clauses(self, contract_id, limit=20):
        return [{"id": i + 1, "kind": "missing", "risk_type": "MISSING",
                 "canonical": n, "risk_name": n, "risk_level": "MEDIUM",
                 "clause_number": "", "evidence": "", "reason": ""}
                for i, n in enumerate(self._names)]

    def contract_risks(self, contract_id, limit=20):
        return [{"id": 1, "kind": "risk", "risk_type": "LONG_PAYMENT_TERM",
                 "canonical": "LONG_PAYMENT_TERM", "risk_name": "付款周期过长",
                 "risk_level": "LOW", "clause_number": "", "evidence": "", "reason": ""}]

    def reconcile(self, contract_id, local_findings=None):
        return {"missing_local": ["LONG_PAYMENT_TERM"], "extra_local": []}


def main() -> int:
    app = QApplication(sys.argv[:1])
    settings = type("S", (), {})()
    settings.appearance = type("A", (), {})()
    settings.monitor = type("M", (), {"include_images": False, "poll_interval_ms": 400})()
    settings.sync = type("Y", (), {"archive_contracts": False, "enabled": False})()

    center = ControlCenter(FakeOverlay(), settings, ROOT / "storage" / "qa" / "_settings_test.json")
    center._cm_status_timer.stop()
    pump(app, 1.2)                              # 先让启动时那次 800ms 状态刷新空跑掉
    center.cm_sync = FakeSync()                 # 假同步对象（没有 status()，别让它被调到）
    center.icon.show()
    center._place_panel()                       # 先给悬浮球一个位置（默认贴屏幕右边）
    app.processEvents()
    screen = QGuiApplication.primaryScreen().availableGeometry()

    # ── ① 面板关着 → 缺条款应该弹出来 ────────────────────────────────────────
    center._cm_load_risks(8)
    pump(app, 1.6)
    toast = center.missing_toast
    check("① 缺条款时弹出了提示卡", isinstance(toast, MissingToast), type(toast).__name__)
    if not isinstance(toast, MissingToast):
        print("（后面几项依赖这张卡，直接结束）")
        return 1
    texts = [c.text() for c in toast.findChildren(type(toast.lb_hint))]
    joined = " | ".join(texts)
    check("① 标题写明『缺少条款』且带条数", "缺少条款 · 5 条" in joined, joined[:60])
    check("① 正文列出条款名并折叠（只列 4 个 + 等 N 条）",
          "责任上限、争议解决、不可抗力、合同变更" in joined and "等 5 条" in joined, joined[:90])
    check("① 说明为什么框不出来（找不到原文）", "找不到这些条款的原文，无法框选" in joined, "")
    check("① 是一次性提示（不抢焦点、不进任务栏）",
          toast.windowFlags() & Qt.Tool and toast.testAttribute(Qt.WA_ShowWithoutActivating), "")

    # ── ② 位置：贴着屏幕右边 → 弹在悬浮球**左侧**；挪到中间 → 弹在右侧 ────────
    gap = center.icon.x() - (toast.x() + toast.width())
    check("② 悬浮球靠右时弹在它左侧", 0 <= gap <= 40,
          f"球 x={center.icon.x()} 卡片右缘={toast.x() + toast.width()} 间隙={gap}")
    center._hide_missing_toast()
    center.icon.move(screen.left() + int(screen.width() * 0.45), center.icon.y())
    app.processEvents()
    center._show_missing_toast(["责任上限", "争议解决"], "合同 #9")
    pump(app, 0.3)
    t2 = center.missing_toast
    check("② 悬浮球不在右缘时弹在它右侧", t2 is not None and t2.x() >= center.icon.x() + center.icon.width(),
          f"球右缘={center.icon.x() + center.icon.width()} 卡片 x={t2.x() if t2 else '?'}")
    check("② 卡片不出屏", t2 is not None and t2.x() + t2.width() <= screen.right()
          and t2.y() + t2.height() <= screen.bottom(), "")

    # ── ③ 是"气泡"：圆角卡片 + 朝悬浮球的尖角，尖角在哪一侧要跟着摆位走 ────────
    def render(t) -> "object":
        pix = QPixmap(t.size())
        pix.fill(Qt.transparent)
        t.render(pix, t.rect().topLeft(), t.rect(),
                 type(t).DrawWindowBackground | type(t).DrawChildren)
        return pix.toImage()

    img = render(t2)
    card_px = img.pixelColor(img.width() - t2.TAIL_W - 12, img.height() // 2)   # 卡片内部
    check("③ 卡片底色 = 危险底 #FFF7F8",
          near((card_px.red(), card_px.green(), card_px.blue()), "#FFF7F8")
          and card_px.alpha() > 240,
          "#%02X%02X%02X a=%d" % (card_px.red(), card_px.green(), card_px.blue(), card_px.alpha()))
    inks = []
    for x in range(14, min(160, img.width())):
        for y in range(8, 24):
            p = img.pixelColor(x, y)
            if p.red() + p.green() + p.blue() < 640 and p.alpha() > 200:
                inks.append((p.red(), p.green(), p.blue()))
    got = min(inks, key=sum) if inks else (0, 0, 0)
    check("③ 标题字色 = 危险红 #B42332", near(got, "#B42332", 40), "#%02X%02X%02X" % got)
    check("③ 气泡外沿真透明（不是一张方卡片）", img.pixelColor(0, 0).alpha() == 0,
          f"左上角 alpha={img.pixelColor(0, 0).alpha()}")
    check("③ 尖角在朝悬浮球的那一侧（此处气泡在球右侧 → 尖角在左侧）", t2.side == "right",
          f"side={t2.side}")
    tip_edge = img.pixelColor(1, int(t2._tail_cy))
    tip_in = img.pixelColor(4, int(t2._tail_cy))
    check("③ 尖角真的伸到边缘（末端不透明）", tip_edge.alpha() > 200,
          f"alpha={tip_edge.alpha()}")
    check("③ 尖角内部是气泡色（不是描边色/空白）",
          tip_in.alpha() > 240 and near((tip_in.red(), tip_in.green(), tip_in.blue()), "#FFF7F8", 6),
          "#%02X%02X%02X a=%d" % (tip_in.red(), tip_in.green(), tip_in.blue(), tip_in.alpha()))
    check("③ 远离球的那一侧没有多余的尖角（上是透明的）",
          img.pixelColor(img.width() - 2, 2).alpha() == 0,
          f"右上角 alpha={img.pixelColor(img.width() - 2, 2).alpha()}")

    # ── ④ 设置面板开着 → 不弹；关掉面板再补上 ──────────────────────────────
    center._hide_missing_toast()
    center.toggle_panel()                       # 打开面板
    check("④ 打开面板时提示已收起", center.missing_toast is None, "")
    center.cm_sync = FakeSync(["保密期限", "不可抗力"])       # 换一批条款，避免被"已提示过"挡住
    center._cm_load_risks(12)
    pump(app, 1.6)
    check("④ 面板开着时不弹（用户要求）", center.missing_toast is None,
          f"toast={center.missing_toast}")
    check("④ 但记下来了（关掉面板再提示）", center._pending_missing is not None,
          str(center._pending_missing)[:60])
    center.toggle_panel()                       # 关掉面板
    pump(app, 0.4)
    check("④ 关掉面板后补上提示", isinstance(center.missing_toast, MissingToast), "")
    check("④ 补上的就是刚才那批",
          center.missing_toast is not None and center.missing_toast.names == ["保密期限", "不可抗力"],
          str(getattr(center.missing_toast, "names", None)))

    # ── ⑤ 同一份合同 + 同一批条款只提示一次 ────────────────────────────────
    center._hide_missing_toast()
    center._on_missing_clauses(["责任上限", "争议解决", "不可抗力", "合同变更", "通知送达"], "合同 #8")
    check("⑤ 同一批不再重复弹", center.missing_toast is None, "")
    center._on_missing_clauses(["全新条款名"], "合同 #8")
    check("⑤ 出现新条款时仍会提示", isinstance(center.missing_toast, MissingToast), "")

    # ── ⑥ 点一下就打开设置面板 ──────────────────────────────────────────────
    center._on_missing_toast_clicked()
    pump(app, 0.4)
    check("⑥ 点提示卡 → 打开设置面板并收起自己",
          center.panel.isVisible() and center.missing_toast is None, "")

    center.panel.hide()
    center.icon.hide()
    failed = [x for x in RESULTS if not x[1]]
    print("-" * 72)
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
