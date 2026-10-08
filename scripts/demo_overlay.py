"""M1 演示：对当前前台窗口做「阅读区采集 → 图像识别 → 规则库命中 → 屏幕上框选」。

与 M0 版的区别：
  * 规则来自 `sentinel.rules`（ContractMind 快照 → 内置兜底），不再是硬编码演示规则；
  * 只采**阅读区**（跟随光标，最大 1300×900），并按"画面变化 + 停止滚动"节流；
  * 一条跨行条款**合并成一个框**（不再是每行一个框）。

用法（项目根目录）：
  .venv\\Scripts\\python.exe scripts\\demo_overlay.py                 # 只分析白名单应用
  .venv\\Scripts\\python.exe scripts\\demo_overlay.py --any           # 任意前台窗口（调试）
  .venv\\Scripts\\python.exe scripts\\demo_overlay.py --once
  .venv\\Scripts\\python.exe scripts\\demo_overlay.py --seconds 120
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from PySide6.QtCore import QTimer  # noqa: E402

from sentinel import (  # noqa: E402
    anchor as anchor_mod,
    capture,
    config,
    control as control_mod,
    decisions as decisions_mod,
    docscan as docscan_mod,
    document as doc_mod,
    gate as gate_mod,
    pipeline as pipeline_mod,
    rewrite as rewrite_mod,
    roi as roi_mod,
    rules as rules_mod,
    syspage,
    taxonomy as taxonomy_mod,
    winapi,
)
from sentinel import analyze as analyze_mod  # noqa: E402
from sentinel import browser as browser_mod  # noqa: E402
from sentinel.analyze import analyze  # noqa: E402
from sentinel.analyze import _resolve_overlaps  # noqa: E402
from sentinel.analyze import _to_hit  # noqa: E402,F401  （保持既有导入面）
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.overlay import Hit, OverlayApp  # noqa: E402
from sentinel.taxonomy import LEVEL_ORDER, systemic_assessment  # noqa: E402
from sentinel.vision import locate as locate_mod  # noqa: E402
from sentinel.vision import ocr as ocr_vision  # noqa: E402
from sentinel.viewport import ViewportGuard, PageOcrCache, thumbnail_signature  # noqa: E402
from sentinel.vision.vlm import VlmClient, VlmConfig  # noqa: E402

QA_DIR = config.STORAGE_DIR / "qa"


def _norm_line(text: str) -> str:
    return "".join((text or "").split()).lower()


class _Tee:
    """把 print 的输出同时写到原流和文件。

    为什么需要：组件是长时间常驻进程，如果把它的输出只交给启动它的那个 shell，
    一旦那个 shell 先退出（包装器掉线、终端关掉），日志就彻底丢了——
    实测发生过"job 报 exit 1 但进程其实还活着"，于是完全看不到它后来在干什么。
    写一份到文件里，任何时候都能 tail。
    """

    def __init__(self, stream, path):
        self._stream = stream
        self._file = path

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            self._file.write(data)
            self._file.flush()
        except Exception:
            pass
        return len(data) if data else 0

    def flush(self):
        for target in (self._stream, self._file):
            try:
                target.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def reconfigure(self, **_kwargs):                   # 兼容 sys.stdout.reconfigure
        return None

    def fileno(self):
        raise OSError("Tee has no fileno")


# 窗口标题尾巴（" - WPS Office"/" - Word"…）：入库/展示时去掉，只留文件名
_TITLE_TAILS = (" - wps office", " - wps", " - word", " - microsoft word",
                " - wps pdf", " - adobe acrobat", " - edge", " - google chrome")


def _doc_title(window_title: str) -> str:
    """窗口标题 → 文档名。库里存整条窗口标题会让同一份文件看起来像好几份。"""
    t = (window_title or "").strip()
    low = t.lower()
    for tail in _TITLE_TAILS:
        if low.endswith(tail):
            return t[: -len(tail)].strip()
    return t


OWN_LABEL_NAMES: tuple[str, ...] = tuple(_norm_line(n) for n in taxonomy_mod.RISK_TYPES.values())

# 组件自己的界面文字（状态条/设置面板）。整窗 ROI 会把这些一起截进来，
# 不排掉的话它们会混进"文档正文"，干扰按正文匹配合同与证据定位。
OWN_UI_MARKERS: tuple[str, ...] = (
    "contractsentinel", "在页面上显示标注", "临时关闭本次显示", "立即临时隐藏本次显示",
    "框线浓淡", "打开合同即自动归档", "规则：snapshot", "标准条款库：", "待回传：",
    "服务端：合同", "已注册：f8", "悬浮球", "退出组件", "更多设置",
)


def _looks_like_own_ui(text: str) -> bool:
    t = _norm_line(text)
    if not t:
        return False
    return any(m in t for m in OWN_UI_MARKERS)


def _looks_like_own_label(text: str) -> bool:
    """这行文字是不是**我们自己画的卡片/标签**被 OCR 读回来了？

    提示卡第一行就是"风险类型"（例如"单方解除权缺少合理边界"），所以 OCR 读到自己卡片时，
    文字一定以某个风险类型名开头。合同正文里几乎不会出现这种"我们自己起的名 + 条款原文"的组合。
    """
    t = _norm_line(text)
    if len(t) < 6:
        return False
    names = [n for n in OWN_LABEL_NAMES if n and n in t]
    if len(names) >= 2:
        return True
    return any(t.startswith(n) for n in OWN_LABEL_NAMES if len(n) >= 6)


def _same_finding(a, b) -> bool:
    """两条结论是不是"同一处风险"。

    判据：风险类型一致，并且（证据文字互相包含 或 位置重合）。
    用文字做判据是因为遮挡会让 OCR 把条款读短、把框画歪，位置就不再可靠。
    """
    if getattr(a, "risk_type", "") != getattr(b, "risk_type", ""):
        return False
    ea, eb = _norm_line(a.evidence), _norm_line(b.evidence)
    if ea and eb:
        short, long = (ea, eb) if len(ea) <= len(eb) else (eb, ea)
        if len(short) >= 6 and short in long:
            return True
    ax, ay = (a.rect[0] + a.rect[2]) / 2, (a.rect[1] + a.rect[3]) / 2
    bx, by = (b.rect[0] + b.rect[2]) / 2, (b.rect[1] + b.rect[3]) / 2
    return abs(ax - bx) <= 120 and abs(ay - by) <= 60


class DemoEngine:
    """后台分析线程：读屏 → 识别 → 规则命中，绝不阻塞 UI。"""

    def __init__(
        self,
        settings: config.Settings,
        display: DisplayManager,
        rule_set: rules_mod.RuleSet,
        any_window: bool,
        overlay_hwnd: int,
        vlm_client: VlmClient | None = None,
        max_roi: tuple[int, int] = roi_mod.DEFAULT_MAX_SIZE,
        freeze_after: int = 0,
    ):
        self.settings = settings
        self.display = display
        self.rule_set = rule_set
        self.any_window = any_window
        self.overlay_hwnd = overlay_hwnd
        self.vlm_client = vlm_client
        self.max_roi = max_roi
        self.freeze_after = freeze_after
        self.roi_center = False
        self.any_fg = False
        # CPU 预算（见 _cycle 里的三道闸）
        # 2026-10-07 调优：用户反馈"要等半天才框上"。实测瓶颈不是识别本身（1600×1200 一次
        # 1.5s 左右，首次因为要编译算子约 4s），而是**扫完之后的等待**：旧参数是
        # "冷却 3s + 文档模式最小间隔 2.5s + 画面稳定 0.6s"叠加，所以他滚一屏后
        # 最坏要 6~7 秒才看到框。现在把等待压到 ~0.8s，同时保留真正的保护：
        # 别人忙（≥80%）冷却 ×4、极忙（≥95%）不扫、每分钟次数封顶、鼠标在卡片上不扫。
        # 一次识别占 2 个核约 1.5s；即使按 24 次/分钟算，平均也就 1.2 个核，
        # 而"别人在忙就不扫"这条能保证不去和用户的程序抢 CPU。
        self.scan_budget_per_min = 24        # 每分钟最多扫 24 次（硬上限）
        self.scan_cooldown_s = 0.8           # 扫完只歇 0.8 秒（别人忙时 ×4 = 3.2 秒）
        self.cooldown_factor = 2.0           # 兼容旧参数：只在没设 scan_cooldown_s 时用"耗时 × 2"
        self.max_cpu_load = 0.95             # **别人**忙到这个程度：这一轮完全不扫
        self.busy_cpu_load = 0.80            # 别人忙过这个程度：冷却拉长 4 倍（不饿死功能）
        self.busy_streak_required = 3        # 连续几次采样都极忙才算数（单帧尖峰不算）
        self._cooldown_scale = 1.0
        self._scan_times: list[float] = []
        self._next_scan_allowed = 0.0
        self.cpu_sampler = winapi.CpuSampler()
        self._busy_streak = 0
        # 「换文档了」：目标文档变了就跳过冷却立刻扫一次，用户才觉得"打开就框出来"
        self._doc_changed = False
        # 挂起的"用大窗"标记：留到真正执行 OCR 的那一轮才消费（见 recognize 之后）
        self._pending_wide_roi = True
        self._last_target = (0, "")
        self._doc_mode_windows: dict[int, bool] = {}
        # 空文档提示去重：同一个"空文档"只提示一次，别每轮刷屏
        self._blank_reported: dict[int, int] = {}
        # 「这份合同筛出来 0 条」只提示一次（按文档指纹）
        self._no_risk_reported: set[str] = set()
        # 「有正文但拿不到磁盘路径，无法归档」也只提示一次
        self._nopath_reported: set[str] = set()
        # 由 main() 挂上 ControlCenter.maybe_auto_archive；没挂就是 None（自动归档自然关闭）
        self.auto_archive_hook = None
        # 后台评审结论就绪时置位：下一轮清掉缓存、改用对方的结论重新定位框选
        self._remote_dirty = False
        self.resolver = doc_mod.DocumentResolver()
        self.decisions = decisions_mod.DecisionStore()
        self.rewriter = rewrite_mod.WordComRewriter()
        self._screen_text: dict[int, list[str]] = {}   # hwnd -> 累计识别到的文本行（网页/图片场景生成整份修订稿用）
        self._image_titles: dict[int, str] = {}
        self._applied_edits: dict[str, rewrite_mod.RevisionEdit] = {}   # decision_id -> 用于撤销/回退
        self._gate_cache: dict[tuple, bool] = {}     # (hwnd, 文档指纹) -> 已确认是合同
        # ── "就着系统来"：屏幕上是 ContractMind 自己的合同页时，直接采用该合同的后台结论 ──
        # hwnd -> 该页打开的合同号（URL 里读到过就记住，避免每轮重新判断）
        self._cm_page_contract: dict[int, int] = {}
        self._cm_page_now = False                    # 本轮判定：这是 ContractMind 的合同页
        self._cm_page_cid: int | None = None         # 本轮判定：对应哪一号合同
        self._cm_text_cid: dict[str, int] = {}       # 文本指纹 -> 匹配到的合同号（兜底匹配用）
        self._cm_last_url = ""                       # 最近一次读到的地址栏（诊断用）
        # 由 main() 挂上：contract_id -> 该合同后台结论（DocFinding 列表）
        self.remote_findings_hook = None
        # 由 main() 挂上：contract_id -> None，让面板同步选中同一条合同
        self.system_contract_hook = None
        # 由 main() 挂上：(屏幕文本) -> (contract_id|None, 分数, 说明)，用于没有地址栏时按正文匹配
        self.contract_match_hook = None
        self._sticky_target: tuple[int, str] | None = None   # 上一次盯住的文档窗口
        self.pin_title: str = ""                     # --pin-title：固定监控某个标题的窗口
        self.ignore_hwnds: set[int] = set()          # 我们自己的窗口（覆盖层/悬浮图标），遮挡判断要排除
        self.overlay_window = None                   # 覆盖层窗口引用（用于自污染过滤）

        self.lock = threading.Lock()
        self.hits: list[Hit] = []
        self.status = "监控中"
        self.last_reason = ""
        self.running = True
        self.cycles = 0
        self.changes_detected = 0
        self.big_change_distance = 0.03     # 与"上次分析过的画面"差这么多 → 旧框位置要重新确认
        self.wide_change_distance = 0.05    # 差这么多 + 平移说不清 → 缩放/翻页，改用整页分析
        self.wide_roi = (1600, 1200)        # 缩放/翻页后这一轮用"整个可见页面"重新分析
        # 文档模式的重新扫描门槛：0.6s（原来 2.5s）。文档模式本来就有"画面稳定 + 内容真的变了"
        # 两道判断，这一层只是兜底防抖，压到 0.6s 就够，别让用户滚完一屏还干等。
        self.doc_min_interval_ms = 600.0
        self.doc_same_threshold = 0.015     # "和上次分析差不多"更宽容，避免框线抖动触发整页重扫
        # 文档级筛选：整份合同只筛一次（等级/理由/修改建议都对 ContractMind 同一套规则库），
        # 屏幕上只负责把已有结论显示出来。
        self.docscan = docscan_mod.DocumentScanner(rule_set)
        self._drawn_recent: list[tuple[float, list[tuple[int, int, int, int]]]] = []
        self.skipped = 0
        self.tracker = roi_mod.ChangeTracker(
            change_threshold=settings.monitor.change_threshold,
            stable_ms=260.0,          # 画面稳定 0.26 秒就够判断"你停手了"（原 0.6 秒）
            min_interval_ms=420.0,    # 两次分析之间最少隔 0.42 秒（原 0.8 秒）
        )
        self.min_interval_ms = self.tracker.min_interval_ms
        self.same_threshold = self.tracker.same_threshold
        self.anchors = anchor_mod.AnchorTracker()
        # ── 改写之后必须"重新定位"：用户在文档里接受/替换了条款，原文变了，
        #    旧框的位置（甚至条数）就不再成立。置一个脏标志，_cycle 在自己的线程里清缓存、
        #    丢掉锚点，并**把这份文档继续绑在同一个合同号上**重新按新原文定位（见 _force_rescan_after_edit）。
        self._edit_dirty = False
        self._edit_reason = ""
        self._forced_contract: tuple[int, int, str] | None = None   # (hwnd, contract_id, 文档路径)
        self._manual_rescan = ""                                     # 快捷键要求"立刻重新框选"
        self._force_next_analyze = False                             # 手动刷新时强行放行本轮扫描
        self._rescan_prev_hits: list = []                            # 手动刷新前的框（这一帧没定位到时还回去）
        # AI 按修改方向写好的条款：按"哪一条风险"缓存，画面刷新/重新定位后仍然可选（不丢用户等来的结果）
        self._ai_variants: dict[str, list[str]] = {}
        self.MAX_AI_CLAUSES = 3
        # 已经"接受/拒绝"过的结论：重新定位会换出新的 Hit 对象，靠 hit_id 把决策状态带过去，
        # 否则用户改完文档，卡片上的「已接受 · 撤销」会凭空消失（撤销窗口就废了）。
        self._hit_decisions: dict[str, str] = {}
        self.thread = threading.Thread(target=self._loop, name="sentinel-demo", daemon=True)
        self.viewport = ViewportGuard()
        self.page_ocr_cache = PageOcrCache()
        self._watching = False
        self._cycle_epoch = None
        self._consumed_epoch = None
        self._hits_epoch = None
        self._viewport_masks = ()  # GUI publishes rectangles; observer never calls Qt.
        self._observer_stop = threading.Event()
        self.observer = threading.Thread(target=self._observe_viewport,
                                         name="sentinel-viewport", daemon=True)

    def start(self) -> None:
        self._watching = True
        self.observer.start()
        self.thread.start()

    def stop(self) -> None:
        self.running = False
        self._observer_stop.set()

    def _observe_viewport(self) -> None:
        """Scrolling is noticed even while the OCR/network worker is busy."""
        while not self._observer_stop.is_set():
            start = time.monotonic()
            try:
                info = winapi.foreground_info()
                if info is not None and (info.pid == os.getpid() or info.hwnd in self.ignore_hwnds):
                    self._observer_stop.wait(0.1)
                    continue
                if (info is None or info.iconic or info.cloaked or
                        not self.settings.monitor.enabled or
                        (not self.any_window and not self.settings.is_monitored(info.process))):
                    self.viewport.deactivate()
                else:
                    toolbar = roi_mod.toolbar_band_px(info,
                        self.settings.monitor.toolbar_band_ratio,
                        self.settings.monitor.toolbar_band_max_px,
                        self.settings.monitor.toolbar_band_min_px)
                    x, y = info.client_origin
                    w, h = info.client_size
                    l, t, r, b = self.display.virtual_bounds()
                    left, top = max(l, x), max(t, y+toolbar)
                    rect = (left, top, min(r, x+w)-left, min(b, y+h)-top)
                    if min(rect[2:]) < 50:
                        self.viewport.deactivate("合同窗口不可见")
                    else:
                        thumb = capture.capture_thumbnail(*rect)
                        sig, mask = thumbnail_signature(thumb, rect, self._viewport_masks)
                        self.viewport.observe((info.hwnd, info.title or ""), rect, sig, mask)
            except Exception as exc:
                self.viewport.deactivate("页面检测暂不可用，正在重试")
                if getattr(self, "_observer_error", None) != type(exc).__name__:
                    self._observer_error = type(exc).__name__
                    print(f"[viewport] 检测重试：{type(exc).__name__}", flush=True)
            self._observer_stop.wait(max(0.025, 0.10-(time.monotonic()-start)))

    def viewport_navigation(self, x=None, y=None) -> None:
        if self._watching and (x is None or self.viewport.contains(x, y)):
            self.viewport.invalidate()

    def _viewport_current(self) -> bool:
        return not self._watching or self.viewport.current(self._cycle_epoch)

    def _begin_viewport(self, info) -> bool:
        if not self._watching:
            return True
        epoch = self.viewport.ticket((info.hwnd, info.title or ""))
        if epoch is None:
            return False
        self._cycle_epoch = epoch
        if epoch != self._consumed_epoch:
            self._consumed_epoch = epoch
            self.anchors.clear()
            self._set_hits([])
            self._set_status("正在定位当前页…")
            self._rescan_prev_hits = []
            self._drawn_recent = []  # Old-page masks must not erase the new page's text.
            self.tracker._last_analyzed_signature = None
            self._pending_wide_roi = True
            self._next_scan_allowed = 0.0
        return True

    def snapshot(self) -> tuple[list[Hit], str]:
        with self.lock:
            if self._watching and not self.viewport.current(self._hits_epoch):
                return [], self.viewport.reason
            context = getattr(self, "_annotation_context", "")
            count = len(self.hits)
            suffix = f" · {context} · 当前页标注 {count} 处" if context else ""
            if context and count == 0 and getattr(self, "_finding_count", 0):
                suffix += " · 请翻到风险条款所在页"
            return list(self.hits), self.status + suffix

    def _current_hits(self) -> list[Hit]:
        with self.lock:
            if self._watching and not self.viewport.current(self._hits_epoch):
                return []
            return list(self.hits)

    # ------------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        while self.running:
            started = time.perf_counter()
            try:
                self._cycle()
            except Exception as exc:
                self._set_status(f"异常：{type(exc).__name__}")
                print(f"[warn] {type(exc).__name__}: {exc}\n{traceback.format_exc()}", flush=True)
            # 每轮重新读取间隔：这样在设置面板里改轮询频率会立刻生效
            interval = max(0.15, self.settings.monitor.poll_interval_ms / 1000.0)
            time.sleep(max(0.05, interval - (time.perf_counter() - started)))

    def _resolve_target(self):
        """选一个"要盯的窗口"。

        规则（解决"我一边看文档一边打字，标注就没了"）：
          1. `--pin-title` 指定了标题 → 永远盯它（只要没最小化）；
          2. 前台是白名单应用 → 盯它，并记下来；
          3. 前台不是白名单（例如你在跟 AI 聊天）→ **继续盯刚才那个文档窗口**，
             只要它没被最小化、且没有被别的窗口完全盖住（用 WindowFromPoint 判断）。
        """
        fg = winapi.foreground_info()
        if self.pin_title:
            target = next(
                (w for w in winapi.enum_windows(include_minimized=False) if self.pin_title in w.title),
                None,
            )
            if target is not None:
                return target
            return None

        if fg is not None and (self.any_window or self.settings.is_monitored(fg.process)):
            self._sticky_target = (fg.hwnd, fg.title)
            return fg

        # 前台不是监控目标：粘住上一次的文档窗口（只要它还有一部分露在屏幕上）
        if self._sticky_target:
            hwnd, title = self._sticky_target
            info = winapi.window_info(hwnd)
            if info is not None and not info.iconic:
                if winapi.is_partially_visible(hwnd, self.ignore_hwnds):
                    return info
                self._set_status(f"{info.process} · 文档窗口被完全遮挡，暂停标注")
                self._set_hits([])
                return None
        self._sticky_target = None
        return fg

    def remote_updated(self) -> None:
        """后台评审结论已就绪（由 ControlCenter 的通知线程调用）。

        只置一个标志——真正清缓存放在 `_cycle` 自己的线程里做，避免跨线程动状态。
        """
        self._remote_dirty = True
        if getattr(self, "_watching", False):
            self.page_ocr_cache.clear()
            self.viewport.invalidate("审核结果更新，重新定位中")

    def _force_rescan_after_edit(self, contract_id: int = 0, reason: str = "",
                                 hwnd: int = 0, doc_path: str = "") -> None:
        """文档刚被改写过（接受并修订 / 方案替换 / 撤销）→ 下一轮**重新定位**。

        用户要求："修改内容后，定位框也要重新定位"。原因很实在：替换条款会改变行数与换行，
        旧框的坐标立刻失真；被改掉的那一条原文已不存在，它的框也该消失。
        所以这里不直接动缓存（那是在别的线程），只置标志 + 记住"这份文档还属于哪个合同"，
        由 `_cycle` 在采集线程里清缓存、丢锚点、立刻重扫并按新原文重新框选。
        """
        self._edit_dirty = True
        self._edit_reason = reason or "内容已改写"
        self.page_ocr_cache.clear()
        if self._watching:
            self.viewport.invalidate("合同内容更新，重新定位中")
        if contract_id:
            if not hwnd:
                # 优先记"组件正在分析的那个窗口"：点卡片时前台窗口可能是覆盖层自己，
                # 拿它当依据会在下一轮就失效（见 _forced_contract_cid 的说明）。
                hwnd = int((self._last_target or (0, ""))[0] or 0)
            if not hwnd:
                info = winapi.foreground_info()
                hwnd = int(getattr(info, "hwnd", 0) or 0)
            if not doc_path:
                doc_path = str(getattr(self.last_document_ref, "path", "") or "")
            self._forced_contract = (int(hwnd or 0), int(contract_id), doc_path)
        print(f"[改写] 已请求重新定位（{self._edit_reason}）"
              + (f"｜继续用合同 #{contract_id} 的结论" if contract_id else ""), flush=True)

    def _bind_edited_fingerprint(self, contract_id: int, title: str, doc_path: str) -> None:
        """把"改写后新指纹"登记成"已归档到该合同号"，避免自动归档再传一份上去。

        背景：自动归档按**文档文本指纹**去重（`doc_library.archived_id`）。用户接受了我们的
        修订之后正文变了、指纹也变了，组件就会以为"这是一份新合同"，把它再上传一遍 ——
        同一个文件在 ContractMind 里堆出一串合同号（实测踩过：#8 改完又冒出 #10）。
        这里把新指纹直接绑到原合同号上（只动组件自己的合同库，不碰 ContractMind 的任何文件）。
        """
        fp = str(getattr(self.docscan, "last_fingerprint", "") or "")
        if not fp or not contract_id:
            return
        try:
            lib = getattr(self.docscan, "library", None)
            if lib is None:                               # 极端情况下退化为临时打开一份
                from sentinel.docscan import FindingLibrary

                lib = FindingLibrary()
            have = 0
            try:
                have = int(lib.archived_id(fp, str(self.docscan.version or "")) or 0)
            except Exception:
                have = 0
            if have == int(contract_id):
                return                                    # 已经对齐，不必每次都写库
            lib.mark_archived(fp, str(self.docscan.version or ""), int(contract_id),
                              title=title, path=doc_path)
            if have:
                print(f"[改写] 新指纹原记为合同 #{have}，已对齐到 #{contract_id}（不重复归档）", flush=True)
            else:
                print(f"[改写] 新指纹已登记为合同 #{contract_id}（不会重复归档）", flush=True)
        except Exception as exc:                          # noqa: BLE001
            print(f"[改写] 登记新指纹失败（不影响重新定位）：{type(exc).__name__}: {exc}", flush=True)

    def force_rescan(self, reason: str = "手动重新框选") -> str:
        """快捷键/面板触发：**立刻**丢掉当前标注，重新识别并按已有结论重排框（用户要求）。

        用在"漏框、忘框、框没跟上"的时候：不必等下一次自动扫描（那要等冷却/稳定/间隔），
        按一下就重扫。这里只置标志，真正的清场与识别在采集线程里做（避免跨线程动状态）。
        与"改写后重新定位"的区别：**不动文档级结论缓存**——结论没变，只是让框重新落位，
        所以不会重新拉后台、也不会重新归档。
        """
        self._manual_rescan = reason
        self.page_ocr_cache.clear()
        if self._watching:
            self.viewport.invalidate("正在重新识别并框选")
        info = self._last_target[0] if self._last_target else 0
        print(f"[rescan] {reason}：已请求立刻重扫（窗口 {info or '未识别'}）", flush=True)
        return "正在重新识别并框选…"

    def _rescan_fallback(self, outcome) -> bool:
        """手动刷新这一帧没定位到结论时，把**原来的框**还回去（返回是否还了）。

        用户按"重新框选"是想补框、不是想清空；所以只有"这一轮真的定位到了"才替换结果。
        顺手把变化检测的"已分析"标记清掉，让下一轮尽快自己再试一次。
        """
        if not self._viewport_current():
            self._rescan_prev_hits = []
            return False
        if not self._rescan_prev_hits:
            return False
        kept = self._rescan_prev_hits
        self._rescan_prev_hits = []
        if getattr(outcome, "hits", None):
            return False
        outcome.hits = kept
        self.anchors.remember_ui_state(kept)
        self.tracker._last_analyzed_signature = None
        print(f"[rescan] 这一帧没定位到结论（画面可能被挡/正在重排）→ "
              f"保留原来的 {len(kept)} 条框，稍后自动重试", flush=True)
        return True

    def _consume_manual_rescan(self) -> bool:
        """把"手动重新框选"的请求落成实际动作（只在采集线程里调用）。"""
        reason = self._manual_rescan
        if not reason:
            return False
        self._manual_rescan = ""
        # ① 冷却与"本分钟次数"一律放行——这是用户明确的手动动作，不该被节流拦住；
        #    真正的机器保护（别人 ≥95% 忙就不扫）仍然生效，见 _cycle 里的 CPU 闸。
        self._next_scan_allowed = 0.0
        self._scan_times = []
        # ② 旧框全部作废：跟着文字挪过的位置不再可信，宁可重画一遍。
        #    但先留一份"原来有哪些框"：万一这一帧恰好定位不到（被挡/正在重排），
        #    要能原样还回去，不能让"刷新"变成"清空"（见 _cycle 末尾的兜底）。
        self._rescan_prev_hits = self._current_hits()
        self.anchors.clear()
        self._set_hits([])
        # ③ 让变化检测把这一帧当"新画面"，否则它会以为"内容没变"而直接跳过
        self.tracker._last_analyzed_signature = None
        self._force_next_analyze = True        # 这一轮必须真的扫，不再被节流拦下
        self._set_status(f"{reason}：正在重新识别…")
        print(f"[rescan] {reason} → 已丢弃旧框，立刻重扫一次", flush=True)
        return True

    def _consume_edit_dirty(self) -> bool:
        """真正执行"改写后重新定位"的清场动作；返回是否做了。

        与 `_force_rescan_after_edit` 分工：那边只置标志（可能从 GUI/钩子线程调用），
        这边在采集线程里动缓存/锚点/命中列表，避免跨线程改状态。
        """
        if not self._edit_dirty:
            return False
        self._edit_dirty = False
        self._next_scan_allowed = 0.0             # 不等冷却：改完立刻重扫
        self.docscan._cache_key = ""              # 旧原文的结论缓存作废
        self.docscan._cache = []
        self.docscan.last_remote_id = ""
        self.tracker._last_analyzed_signature = None   # 让变化检测把这一帧当"新画面"
        self.anchors.clear()                      # 旧框位置一律不沿用
        self._screen_text.clear()                 # 累积的屏幕文本也是旧原文
        self._set_hits([])
        print(f"[改写] {self._edit_reason} → 已丢弃旧框，按新原文重新定位", flush=True)
        return True

    def _forced_contract_cid(self, info, doc_path: str) -> int | None:
        """改写过的文档仍然属于原来那个合同 → 返回合同号（不匹配当前文档就返回 None）。

        改写只改变条款文字，不改变"这是哪一份合同"，所以归属要**保持**；
        但换了窗口、或打开了另一份文件时必须失效，否则会把 A 合同的结论框到 B 合同上。

        判定顺序：**磁盘路径优先**（同一份文件就是同一个合同，最可靠），路径拿不到时
        才退化为窗口比对。之所以不把窗口当唯一依据：接受修订是点我们**覆盖层**上的按钮，
        那一刻前台窗口往往是覆盖层自己，拿它去比会立刻把绑定判为失效（踩过：
        改完就被认成合同 #10，同一份文件在系统里多出一号合同）。
        """
        got = self._forced_contract
        if not got:
            return None
        hwnd, cid, path = got
        if path and doc_path:
            return (cid or None) if path == doc_path else None
        if hwnd and info is not None and int(getattr(info, "hwnd", 0) or 0) != hwnd:
            return None
        return cid or None

    def _cycle(self) -> None:
        info = self._resolve_target()
        if info is None:
            return
        if not self._begin_viewport(info):
            return
        # 目标文档换了吗（换了窗口，或窗口标题变了 = 另存为/改名/切了另一份合同）？
        # 换成新文档就跳过冷却立刻扫一次——否则用户"打开一份合同"最多要等一整个冷却周期
        # （耗时 × 2，实测 5–10 秒）才看到框，观感就是"没反应"。
        target_now = (info.hwnd, info.title or "")
        self._doc_changed = target_now != self._last_target
        if self._doc_changed:
            # Same HWND may contain several WPS/browser tabs. Keep text and
            # positions scoped to the document, never to the window alone.
            self._screen_text.pop(info.hwnd, None)
            self._annotation_context = ""
            self._finding_count = 0
            self._cm_page_contract.pop(info.hwnd, None)
            self._doc_mode_windows.pop(info.hwnd, None)
            self.anchors.clear()
            self._set_hits([])
            self._rescan_prev_hits = []
            self._drawn_recent = []
            self.tracker._last_analyzed_signature = None
            self._pending_wide_roi = True
        self._last_target = target_now
        if self._doc_changed:
            self._next_scan_allowed = 0.0
        if info.process.lower() in config.IMAGE_VIEWER_PROCESSES:
            image_title = info.title or ""
            if self._image_titles.get(info.hwnd) != image_title:
                # 同一查看器打开另一张图时，不把上一张图正文混入当前证据。
                self._image_titles[info.hwnd] = image_title
                self._screen_text.pop(info.hwnd, None)
                self._doc_mode_windows.pop(info.hwnd, None)
                self.anchors.clear()
                self._set_hits([])
                self.tracker._last_analyzed_signature = None
                self._pending_wide_roi = True
        # ⚠ 这里**不要**清掉 _forced_contract：目标窗口只是暂时变了（用户切到别的应用、
        #   组件按 pin-title 找窗口时拿到的前台窗口变了）就把它丢掉的话，改写后的归属会失效，
        #   于是"同一份文件"被当成新合同按正文重新认领（实测：改完从 #8 掉到 #10）。
        #   归属失效由 _forced_contract_cid() 自己按**磁盘路径**判断（换了文件自然就不匹配）。
        # 刚在文档里改写过（接受并修订 / 方案替换 / 撤销）：原文变了，必须重新定位。
        # 清掉全部与"旧原文"绑定的缓存（文档清单缓存、锚点、累积的屏幕文本、分析签名），
        # 并让这一轮立刻重扫——不等冷却，否则用户改完要盯着一个已经不成立的框好几秒。
        if self._edit_dirty:
            self._consume_edit_dirty()
        # 快捷键"立即重新框选"：同样在采集线程里清场，然后这一轮直接重扫
        if self._manual_rescan:
            self._consume_manual_rescan()
        # 后台评审结论到了：丢掉本地清单缓存，下一轮就用对方的结论去定位原文
        if self._remote_dirty:
            self._remote_dirty = False
            self.docscan._cache_key = ""
            self.docscan.last_remote_id = ""
            self.docscan._match_tried.clear()
            self.docscan._remote_cache.clear()
            self._doc_mode_windows.clear()
            self.tracker._last_analyzed_signature = None
            print("[后台] 已切换为 ContractMind 评审结论，重新按原文定位", flush=True)
        if info is None or info.hwnd == self.overlay_hwnd:
            return
        if info.client_size[0] < 120 or info.client_size[1] < 120:
            return

        if not self.any_window and not self.settings.is_monitored(info.process) and not self.pin_title:
            self._annotation_context = ""
            self._set_status(f"未监控：{info.process}")
            self._set_hits([])
            return

        # 实时监测：这份合同内容**是否还在屏幕上**？
        #   * 最小化 / 被别的窗口完全盖住 / 文档已关闭 → 立刻收起标注与弹窗
        #     （修掉"Word 页面都看不到了，弹窗还挂着"）
        #   * 只是切到别的应用、文档仍然露在屏幕上 → 标注保留，但不重新分析
        #     （避免屏幕采集抓到压在上面那个窗口的内容）
        is_fg = info.hwnd == winapi.foreground_hwnd()
        visible_on_screen = (not info.iconic) and winapi.is_partially_visible(info.hwnd, self.ignore_hwnds)
        if not visible_on_screen:
            if self._current_hits():
                print(f"[hide] {info.process} · 内容已不在屏幕上，收起标注", flush=True)
            self.anchors.clear()
            self._set_hits([])
            self._set_status(f"{info.process} · 内容不在屏幕上，已收起标注")
            return
        if not is_fg and not self.any_fg:
            self._set_status(f"{info.process} · 内容仍在屏幕上，保持标注（{len(self._current_hits())} 条）")
            return

        toolbar = roi_mod.toolbar_band_px(
            info,
            self.settings.monitor.toolbar_band_ratio,
            self.settings.monitor.toolbar_band_max_px,
            self.settings.monitor.toolbar_band_min_px,
        )
        # 文档级筛选：先取整份文档全文（WPS/Word COM，缓存）——拿到全文就说明
        # "这是一份能整体筛一遍的文档"，那么屏幕上只需要把已有结论显示出来。
        # PDF / 网页 / 图片没有 COM 全文，就退化为"逐帧累积的屏幕文本"（同一个语料，
        # 用的还是同一套规则与同一份清单）。
        ref = self.resolver.resolve(info)
        self.last_document_ref = ref if (ref is not None and ref.path) else None
        com_text = ref.text if (ref is not None and ref.text) else ""
        # COM 读到了这个窗口、但正文是空的 → 这是一份**空/未保存**的文档（WPS 新建后没存盘最常见）。
        # 这种情况绝不能拿屏幕上的窗口界面文字冒充合同正文：那既匹配不到任何条款，
        # 还会因为界面文字一直在变，给同一份文档在合同库里堆出一串重复记录。
        blank_doc = doc_mod.is_empty_document(ref)
        doc_text = com_text
        if not blank_doc and len(_norm_line(doc_text)) < 40:
            # PDF / 网页 / 图片没有 COM 全文，退化为"逐帧累积的屏幕文本"
            doc_text = self.screen_text_for(info.hwnd)

        # ── "就着系统来"：判断这一屏是不是 ContractMind 自己的合同页 ──────────────
        # 用户的硬要求：与"合同管理里打开的内容"匹配。所以在这种页面上，组件不再自己按规则猜，
        # 而是直接取该合同在后台的评审结论（几号合同 = 地址栏 URL / 标题 / 正文比对）。
        page_text = self.screen_text_for(info.hwnd)
        self._cm_page_now = syspage.looks_like_contractmind_page(page_text, info.title or "")
        self._cm_page_cid = None
        if self._cm_page_now:
            # Address bar wins over accumulated OCR text and the previous tab's
            # cached ID. Titles may remain identical when navigating contracts.
            url = browser_mod.browser_url(info.hwnd, info.title or "")
            cid = syspage.contract_id_from_text(url or "") if url else None
            previous_cid = self._cm_page_contract.get(info.hwnd)
            if url and cid != previous_cid:
                self._screen_text.pop(info.hwnd, None)
                page_text = ""
                doc_text = com_text
                self._cm_page_contract.pop(info.hwnd, None)
                self._cm_last_url = url
            if not url:
                cid = (syspage.contract_id_from_text(page_text, info.title or "")
                       or self._cm_page_contract.get(info.hwnd))
            if cid is None:
                # 首选：直接问浏览器要地址栏 URL（比"截到地址栏再 OCR"可靠得多）
                url = browser_mod.browser_url(info.hwnd, info.title or "")
                if url:
                    cid = syspage.contract_id_from_text(url)
                    if cid is None:
                        # 地址栏不是本合同页（比如他停在合同列表）→ 记下来便于排查
                        self._cm_last_url = url
            if cid is None and self.contract_match_hook is not None and len(_norm_line(page_text)) >= 80:
                # 地址栏读不到（全屏 / 桌面壳）时的兜底：拿屏幕上的原文跟后台每份合同比一遍
                probe_key = hashlib.sha256(_norm_line(page_text).encode("utf-8")).hexdigest()[:16]
                cid = self._cm_text_cid.get(probe_key)
                if cid is None:
                    try:
                        cid, score, note = self.contract_match_hook(page_text)
                        print(f"[系统页] 按正文匹配合同：{note}", flush=True)
                    except Exception as exc:
                        cid = None
                        print(f"[系统页] 正文匹配失败（不影响其它功能）：{type(exc).__name__}: {exc}", flush=True)
                    if cid is not None:
                        self._cm_text_cid[probe_key] = cid
            if cid:
                self._cm_page_contract[info.hwnd] = cid
                self._cm_page_cid = cid
                if self.system_contract_hook is not None:
                    try:
                        self.system_contract_hook(int(cid))
                    except Exception:
                        pass
            else:
                # 还没认出是哪份合同：先按"整页大窗"扫，把地址栏/正文读全，下一轮就能认出来。
                # 同时清掉分析签名与冷却——否则用户要等一整个冷却周期（耗时×2）才看到第一根框。
                self._pending_wide_roi = True
                self._next_scan_allowed = 0.0
                self.tracker._last_analyzed_signature = None
            if len(_norm_line(page_text)) > len(_norm_line(doc_text)):
                doc_text = page_text

        doc_mode = (not blank_doc) and len(_norm_line(doc_text)) >= 40
        self._annotation_context = ""
        self.status_anchor = info.client_origin
        if blank_doc:
            findings = []
            # 去重键要用"文档标识"，不能用 id(ref)——resolver 每次返回的都是新对象，那样会刷屏
            name = _doc_title(info.title) if info is not None else "未命名"
            ident = f"{info.hwnd}:{ref.name or ref.path or name}" if info is not None else name
            if self._blank_reported.get(info.hwnd) != ident:
                self._blank_reported[info.hwnd] = ident
                if (ref.source or "") == "title":
                    # COM 里没有这份文档：那个窗口不是"打开着的文档"（WPS 的 Qt 外壳/首页
                    # 也会顶着文档名当标题）。把"其实开着的是哪几份"说出来，别让用户以为文档空了。
                    opened = []
                    try:
                        opened = self.resolver.open_document_names()
                    except Exception:
                        opened = []
                    extra = ("；它当前打开的是：" + "、".join(opened[:3])) if opened else \
                            "（COM 里一份都没打开）"
                    print(f"[未打开] {name}：这个窗口不是一份打开着的文档{extra}。"
                          f"在 WPS 里真正打开该文件后才会标注。", flush=True)
                else:
                    print(f"[空文档] {name}：正文 0 字（未保存的新建文档？），没有可识别的内容。"
                          f"存盘并写入条款后会自动识别。", flush=True)
        elif doc_mode:
            title = _doc_title(info.title) if info is not None else ""
            doc_path = str(ref.path) if (ref is not None and ref.path) else ""
            before = self.docscan.last_fingerprint
            # 只有真实正文（COM 全文）才入库；屏幕累积文本入库会堆重复记录
            persist = bool(_norm_line(com_text))
            # 这份文档刚被改写过时，指纹已经变了——但它还是同一个合同（改写不改变归属），
            # 所以直接把已知的合同号喂给筛选器：新指纹会记下"→ 该合同"，然后继续按新原文定位。
            forced_cid = self._forced_contract_cid(info, doc_path)
            findings = self.docscan.findings_for(
                doc_text, title=title, path=doc_path, persist=persist,
                contract_id=(self._cm_page_cid if self._cm_page_now else None) or forced_cid,
            )
            source_label = "后台审核" if self.docscan.last_source == "contractmind" else "本地预筛"
            self._finding_count = len(findings)
            self._annotation_context = f"{source_label} · 全文风险 {len(findings)} 项"
            finding_signature = (info.hwnd, self.docscan.last_fingerprint,
                                 tuple((f.finding_id, f.evidence, f.level) for f in findings))
            if finding_signature != getattr(self, "_finding_signature", None):
                self._finding_signature = finding_signature
                self.tracker._last_analyzed_signature = None
                self.anchors.clear()
                self._set_hits([])
            if forced_cid:
                # 改写过的文档：内容变了 → 指纹也变了。**它还是同一个合同**，所以把新指纹
                # 直接登记为"已归档到该合同号"，否则自动归档会以为是新合同、再传一份上去
                # （同一个文件在 ContractMind 里堆出好几号合同）。
                self._bind_edited_fingerprint(forced_cid, title, doc_path)
            if self._cm_page_now and self._cm_page_cid:
                mark = (self._cm_page_cid, len(findings))
                if getattr(self, "_cm_reported", None) != mark:      # 每轮都打印会刷屏
                    self._cm_reported = mark
                    print(f"[系统页] 采用合同 #{self._cm_page_cid} 的后台结论："
                          f"{len(findings)} 条（按页面原文定位框选）", flush=True)
            # 让"从库里取的"还是"这轮新识别的"一眼可见——这正是用户要的合同库体验
            src = self.docscan.last_source
            if src == "scan" and self.docscan.last_fingerprint != before and persist:
                lib_n = self.docscan.library.count()
                print(f"[库] 新识别并入库：{title or doc_path or '未命名'}｜"
                      f"结论 {len(findings)} 条｜库内共 {lib_n} 份", flush=True)
            elif src == "contractmind" and self.docscan.last_fingerprint != before:
                note = self.docscan.last_match_note
                cid = self.docscan.last_remote_contract
                print(f"[后台] 采用 ContractMind 评审结论：{title or doc_path or '未命名'}｜"
                      f"{len(findings)} 条（按原文定位框选，说明取后台文字）"
                      + (f"｜{note}" if note else ""), flush=True)
                if cid and self.system_contract_hook is not None:
                    try:
                        self.system_contract_hook(int(cid))     # 面板同步选中同一份合同
                    except Exception:
                        pass
            elif src == "library" and self.docscan.last_fingerprint != before:
                print(f"[库] 命中已有结论：{title or doc_path or '未命名'}｜{len(findings)} 条（未重扫）", flush=True)
            # 自动归档**不在这里**做：要等下面「合同闸门」确认它真是合同再归档。
            # 否则一张刚好有路径的非合同文档也会被上传（用户要求：0 条问题也要归档，但非合同不要）。
            if not self._doc_mode_windows.get(info.hwnd):
                # 刚攒够文本（PDF / 网页 / 图片就是靠逐帧累积攒出来的）：
                # 让下一轮立刻按清单重扫一次，不用等用户滚动才切换过来。
                self._doc_mode_windows[info.hwnd] = True
                self.tracker._last_analyzed_signature = None
                print(f"[mode] 已切到「文档清单」模式（累积 {len(_norm_line(doc_text))} 字），下一轮重扫", flush=True)
        else:
            findings = []

        # 有文档全文时用"整个可见页面"来定位结论，而且**位置固定**（贴着页面顶部、水平居中）：
        # 这一版最重要的一条——ROI 跟着鼠标跑的话，鼠标一抖就换了一块内容，变化检测就认为
        # "画面变了"，于是不停地重新 OCR（一次 1.5–4.5 秒）。实测用户没翻页也会被反复扫描、
        # 甚至偶发"命中 0 条"（正好扫到空白/页边）。固定下来之后，只有真正滚动/缩放才重扫。
        if doc_mode:
            placement = roi_mod.compute_reading_roi(
                info,
                (-100000, -100000),                 # 忽略鼠标位置
                max_size=self.wide_roi,
                toolbar_band=toolbar,
            )
            if self._cm_page_now:
                # ContractMind 自己的合同页：必须**看全这一页**（左原文 + 右结果 + 地址栏）。
                # 居中取 1600x1200 只能截到原文栏的窄边，证据读不全就一条都框不出来。
                try:
                    placement = roi_mod.window_roi(info, self.display.virtual_bounds())
                except Exception:
                    placement = roi_mod.window_roi(info)
        else:
            # 刚换到一份新文档时**别**跟着鼠标取小窗：那一帧很可能扫不到正文（鼠标不在文字上），
            # 于是白花一次 OCR，再等一个冷却周期才出框——用户看到的就是"打开了没反应"。
            # 用"挂起"标记而不是只看本轮：本轮可能被空文档/节流吃掉，标记要留到真正扫描那一轮。
            placement = roi_mod.compute_reading_roi(
                info,
                (-100000, -100000),  # Fixed reading region even when COM is unavailable.
                max_size=self.wide_roi,
                toolbar_band=toolbar,
            )
        # 图片没有 COM 全文，必须保留页首合同标题/主体，不能只看鼠标附近。
        if info.process.lower() in config.IMAGE_VIEWER_PROCESSES:
            placement = roi_mod.image_roi(info, self.display.virtual_bounds())
        # 文档模式：固定 ROI、整页定位，所以把"重新扫描"的门槛抬高——
        # 只有真的滚动/缩放/改文档才值得再花 1.5–4.5 秒 OCR 一次。
        self.tracker.min_interval_ms = self.doc_min_interval_ms if doc_mode else self.min_interval_ms
        self.tracker.same_threshold = self.doc_same_threshold if doc_mode else self.same_threshold

        x, y, w, h = placement.rect
        if w <= 0 or h <= 0:
            return
        self._mask_rects()                             # 采集前先记一次"我们画在哪"（含卡片历史）
        frame_raw = capture.capture_rect(x, y, w, h)
        self_rects = self._mask_rects()

        # 变化检测用**原始帧**：ChangeTracker 自己会把"我们画过的格子"排除掉，
        # 不需要先抹平（抹平反而会干扰它的判断）。
        state = self.tracker.update(frame_raw, info.hwnd, exclude_rects=self_rects)
        if state.changed:
            self.changes_detected += 1
        # 快捷键"立即重新框选"：用户明确要求重扫，就不受"稳定/间隔/是否变化"这些节流限制
        # （只受下面那道"别人极忙就不扫"的硬保护约束）。
        force_now = bool(self._force_next_analyze)
        if force_now:
            self._force_next_analyze = False
            state.should_analyze = True
            state.reason = "手动重新框选"
        # 演示用：分析 N 轮后停止分析，但**继续跟随**（用于单独验证跟随是否准确）
        frozen = bool(self.freeze_after and self.cycles >= self.freeze_after)

        # 每一轮先做一次轻量跟随（ROI 原点位移 + 内容滚动），保证标注不滞后于窗口移动/滚动
        follow_note = ""
        if self.anchors.anchors:
            dy, score = self.anchors.reproject(
                frame_raw, roi_origin=(x, y), window_origin=info.client_origin, hwnd=info.hwnd,
                exclude_rects=self_rects,
            )
            visible, dropped = self.anchors.apply_to_hits(self._current_hits())
            self._set_hits(visible)
            dx_o, dy_o = self.anchors.last_origin_delta
            dx_w, dy_w = self.anchors.last_window_delta
            dx_c = self.anchors.last_shift_x_px
            mode = self.anchors.last_mode
            if mode in ("window", "scroll") and (abs(dx_w) + abs(dy_w) >= 2 or abs(dy) >= 3
                                                 or abs(dx_c) >= 3):
                print(
                    f"[follow] 模式={mode} 窗口Δ({dx_w:+d},{dy_w:+d}) 内容Δ({dx_c:+.0f},{dy:+.0f})px "
                    f"score={score:.2f} 跟随 {len(visible)} 条" + (f" 失效{dropped}" if dropped else ""),
                    flush=True,
                )
            elif mode == "roi-retarget" and (abs(dx_o) + abs(dy_o) >= 2):
                print(
                    f"[follow] 模式=roi-retarget 观测窗Δ({dx_o:+d},{dy_o:+d}) → 框不动（文字没动）",
                    flush=True,
                )
            mode_label = {"window": "跟随窗口", "scroll": "跟随滚动", "roi-retarget": "保持原文位置",
                          "uncertain": "定位已保留", "idle": "原文定位", "stale": "重新定位"}.get(mode, "原文定位")
            follow_note = f" · {mode_label}"
            self._dump_follow_qa(info, visible, dx_o, dy_o, dy, score)

        # ── 关键顺序：**跟随之后**才计算要抹掉的区域 ─────────────────────────
        # 滚动/拖动窗口会把文字整体挪走，框也跟着挪（上一段的 reproject）。
        # 如果拿"跟随前"的旧位置去抹平画面，就会把**别的行**抹掉、却把真正的框留在
        # 画面里给 OCR 读到——实测表现就是"上下滑动翻页后框的大小/位置/数量都变了"。
        self_rects = self._mask_rects()

        if frozen or not state.should_analyze:
            self.skipped += 1
            self._set_status(f"{info.process}{follow_note or ' · ' + state.reason}")
            if self.skipped % 12 == 0:
                print(f"[skip] {state.reason} | 指纹距离 {state.distance:.4f} "
                      f"屏蔽 {sum(state.mask)} 格（共 {len(state.mask)}）", flush=True)
            return

        # 鼠标正悬停在提示卡上时**不做 OCR**：卡片跟着鼠标走，采集瞬间与"询问它画在哪"之间
        # 会移动，抹不干净就会把卡片自己的文字读成新条款（实测会冒出近 1000px 宽的错位框）。
        # 这时用户在看卡片，不分析也不会漏——鼠标一离开卡片，下一轮立刻补上。
        if self.overlay_window is not None and self.overlay_window.hover_card_active():
            self.skipped += 1
            self._set_status(f"{info.process} · 鼠标在提示卡上，暂缓分析")
            return

        # ── CPU 预算与负载保护 ────────────────────────────────────────────────
        # 2026-10 真实事故：QA 实例把"不在前台就不扫"的保护关掉后，机器被反复整页 OCR
        # （每次 1.5–4.5 秒）拖到 WPS 点不动。所以这里保留四道闸：
        #   ① 每分钟扫描次数封顶（默认 24 次）；
        #   ② 每扫一次歇一小会儿（0.8s，别人忙时 ×4）；
        #   ③ 别人已经很忙（≥95%，连续 3 次）这一轮直接跳过，不去和用户的程序抢 CPU；
        #   ④ 鼠标停在提示卡上时暂缓（采集会被自己的卡片污染）。
        # 但**手动"重新框选"（F9）例外**：那是用户明确要求的，①②直接放行，③也让路——
        # 只在日志里说明"机器忙，但你要刷，我扫这一次"。
        now_mono = time.monotonic()
        self._scan_times = [t for t in self._scan_times if now_mono - t <= 60.0]
        if len(self._scan_times) >= self.scan_budget_per_min and not force_now:
            self.skipped += 1
            self._set_status(f"{info.process} · 本分钟扫描已达上限（{self.scan_budget_per_min} 次），稍后再扫")
            return
        if now_mono < self._next_scan_allowed and not force_now:
            # 「换文档了就该立刻扫」：目标文档变了就不再等冷却（见 _doc_changed）
            if not self._doc_changed:
                self.skipped += 1
                self._set_status(f"{info.process} · 冷却中（{self._next_scan_allowed - now_mono:.1f}s）")
                return
        # 闸门按**别人的**负载判断（扣掉本进程）。以前看整机占用，结果组件自己的 OCR
        # 把整机推到 ≥95%，反过来把自己锁住——日志里刷满 "[throttle] 整机 CPU 97%…不扫"，
        # 而组件一停整机只有 48%。现在只有"用户自己在忙"才会让路。
        sampler = self.cpu_sampler.sample()
        load = sampler.others
        self._cooldown_scale = 1.0
        if load >= self.max_cpu_load:
            # 连续多次采样都极忙才算数：单帧尖峰（例如别处一次 GC）不该打断识别
            self._busy_streak += 1
            if self._busy_streak >= self.busy_streak_required:
                if not force_now:
                    self.skipped += 1
                    self._set_status(f"{info.process} · 机器繁忙（{load:.0%}），暂缓扫描")
                    print(f"[throttle] 别人占用 {load:.0%} ≥ {self.max_cpu_load:.0%}"
                          f"（连续 {self._busy_streak} 次），这一轮不扫", flush=True)
                    return
                print(f"[rescan] 机器较忙（{load:.0%}），但这是你手动要求的刷新，仍然扫这一次", flush=True)
        else:
            self._busy_streak = 0
        if load >= self.busy_cpu_load and self._scan_times:
            # 比较忙（>=80%）：照常扫，但冷却拉长——功能不至于被饿死，也不和用户抢 CPU
            self._cooldown_scale = 4.0

        # ── 这一轮的旧框还值不值得信？ ─────────────────────────────────────────
        # 判据：① 画面与"上次分析过的画面"差了多少；② 跟随模块对这次位移有没有把握
        #      （window/scroll/roi-retarget 都是有把握的；stale/uncertain 是说不清）。
        # 只要"画面变了"且"说不清怎么变的"，旧框的位置就不再可信：
        #   * 不能拿它去抹平画面 → 会把**别的行**抹掉，OCR 只能读到乱码（实测缩放后
        #     读到"7.方逾期亦付的"、滑动翻页后框宽从 574 变成 160）；
        #   * 也不能把旧结论合并进来 → 又会出现"同一处两条框"。
        # 换成：干净画面重新分析 + 直接用新结论替换。
        content_moved = state.distance_analyzed >= self.big_change_distance
        confident = self.anchors.last_mode in ("window", "scroll", "roi-retarget", "idle")
        skip_merge = False
        if content_moved and not confident and (self._current_hits() or self.anchors.anchors):
            print(f"[reproject] 平移说不清（与上次分析差异 {state.distance_analyzed:.3f}、"
                  f"模式 {self.anchors.last_mode}、拟合 {self.anchors.last_score:.2f}）"
                  f"→ 本轮不屏蔽、不与旧结论合并", flush=True)
            self_rects = []
            skip_merge = True
            self.changes_detected += 1

            if state.distance_analyzed >= self.wide_change_distance:
                # 整体变了（缩放 / 翻页 / 换文档）：旧框的尺寸也没意义了，先撤掉，
                # 并按"整个可见页面"重新分析——只看阅读区的话屏幕上其它条款会没标注，
                # 用户看到的正是"数量变了"。
                print("[reset] 画面整体变了（缩放/翻页）→ 撤掉旧标注，按整个可见页面重新分析", flush=True)
                self.anchors.clear()
                self._set_hits([])
                wide = roi_mod.compute_reading_roi(
                    info,
                    (-100000, -100000) if self.roi_center else winapi.cursor_pos(),
                    max_size=self.wide_roi,
                    toolbar_band=toolbar,
                )
                if wide.rect[2] > w or wide.rect[3] > h:
                    placement = wide
                    x, y, w, h = wide.rect
                    frame_raw = capture.capture_rect(x, y, w, h)

        # 防自污染：只有"旧框位置可信"时才抹平
        frame = frame_raw
        if self_rects:
            frame = capture.mask_regions(frame_raw, self_rects)

        if not self._viewport_current():
            return
        cache_key = self.page_ocr_cache.key((info.hwnd, info.title or ""), frame)
        ocr_result = self.page_ocr_cache.get(cache_key) if self.settings.analysis.cache_enabled and not force_now else None
        if ocr_result is None:
            self._set_status(f"{info.process} · 正在识别当前页面…")
            self._scan_times.append(time.monotonic())  # Discarded work still consumes CPU budget.
            ocr_result = ocr_vision.recognize(frame, min_confidence=self.settings.analysis.ocr_min_confidence)
            if self.settings.analysis.cache_enabled and self._viewport_current():
                self.page_ocr_cache.put(cache_key, ocr_result)
        else:
            ocr_result.elapsed_ms = 0.0  # No inference took place on a cache hit.
            print("[viewport] 相同页面复用 OCR，按当前合同结论重新定位", flush=True)
        if not self._viewport_current():
            self._set_status("页面已变化，已丢弃上一页识别结果")
            return
        # 到这里"这一轮真的扫了"——把"换文档要用大窗"的挂起标记消费掉。
        # 只在检测到变化的那一轮设标记是不够的：那一轮可能被空文档/节流吃掉，
        # 结果下一次真正扫描又退回鼠标小窗（实测日志里换文档后第一帧仍是 ROI cursor）。
        self._pending_wide_roi = False
        # 先累积屏幕文本再判闸门：**这是浏览器页面能工作的前提**。
        # 以前累积写在闸门之后，于是"非合同内容"的早期判断会把页面文字全丢掉，
        # 网页/图片这类没有 COM 全文的窗口永远攒不够 40 字、永远进不了文档清单模式
        # （实测 Edge 上 ContractMind 合同页被连判几千次「要素 0 项」，一条都没框）。
        self._accumulate_screen_text(info.hwnd, ocr_result)

        # 防自污染兜底：万一卡片位置没被抹干净，把它读出来的那几行直接丢掉。
        # 注意：**不能**再按"我们自己框的整块矩形"去丢 OCR 行——文档模式下我们是靠这些行
        # 来定位已知条款的，把框内那几行丢掉等于把要显示的条款也丢了（实测命中数在 0/3/5/6/7 之间跳）。
        own = [line for line in ocr_result.lines
               if _looks_like_own_label(getattr(line, "text", ""))
               or _looks_like_own_ui(getattr(line, "text", ""))]
        if own:
            ocr_result.lines = [line for line in ocr_result.lines if line not in own]
            print(f"[self-filter] 丢弃 {len(own)} 行疑似自己卡片/标签的文字", flush=True)

        # 文档定位（放在闸门之前：闸门优先用整份文档全文判定，可见区只有十几行太容易误判）
        ref = self.resolver.resolve(info)
        context_text = ""
        document_note = ""
        if ref is not None and ref.text:
            context_text = ref.text[:1200]
            document_note = f" · 文档 {ref.name}（{ref.char_count} 字）"

        # 合同闸门：同一窗口/同一文档一旦确认过是合同，就保持确认（滚动不该把结论翻掉）
        doc_key = (info.hwnd, ref.text_hash if (ref and ref.text) else (info.title or ""))
        if self._gate_cache.get(doc_key):
            gate_result = gate_mod.GateResult(True, 1.0, reason="此前已确认（同一文档）")
        elif self._cm_page_now or syspage.looks_like_contractmind_page(ocr_result.text, info.title or ""):
            # ContractMind 自己的合同页：**它就是那份合同**，不该按关键词再判一次
            # （实测这一页会被判成「要素 0 项、得分 0.00」，于是整页一条都不框）
            self._cm_page_now = True
            if self._cm_page_cid is None:
                cid = (syspage.contract_id_from_text(ocr_result.text, info.title or "")
                       or self._cm_page_contract.get(info.hwnd))
                if cid is None:
                    url = browser_mod.browser_url(info.hwnd, info.title or "")
                    if url:
                        cid = syspage.contract_id_from_text(url)
                if cid:
                    self._cm_page_cid = cid
                    self._cm_page_contract[info.hwnd] = cid
                    if self.system_contract_hook is not None:
                        try:
                            self.system_contract_hook(int(cid))
                        except Exception:
                            pass
            if self._cm_page_cid is None:
                # 还没认出来：这一轮先按"整页"扫（下一轮地址栏/正文就能读到）
                self._pending_wide_roi = True
            gate_result = gate_mod.GateResult(True, 1.0, reason="ContractMind 合同页面")
            self._gate_cache[doc_key] = True
        else:
            gate_text = ref.text if (ref and ref.text) else ocr_result.text
            gate_result = gate_mod.evaluate(info.title, gate_text)
            if gate_result.is_contract:
                self._gate_cache[doc_key] = True
        if not gate_result.is_contract:
            self.tracker.mark_analyzed(state)
            self._set_hits([])
            self._annotation_context = ""
            self._set_status(f"{info.process} · 非合同内容")
            print(f"[skip] {info.process:<12} | 非合同内容：{gate_result.reason}", flush=True)
            return

        # 这一轮才认出是 ContractMind 合同页（上一轮还没攒到界面词）：
        # 用本帧的整页文字立刻重算一次清单，别让用户多等一个冷却周期。
        if self._cm_page_now and not doc_mode and self._cm_page_cid:
            page_now = self.screen_text_for(info.hwnd)
            if len(_norm_line(page_now)) >= 40:
                doc_text = page_now
                doc_mode = True
                findings = self.docscan.findings_for(
                    doc_text, title=_doc_title(info.title) if info is not None else "",
                    path="", persist=False, contract_id=self._cm_page_cid,
                )
                print(f"[系统页] 本轮改用合同 #{self._cm_page_cid} 的后台结论：{len(findings)} 条", flush=True)

        # 到这里已经确认「这是一份合同」——**哪怕一条问题都没筛出来也要归档/入库**。
        # 0 条只是"不需要框选"，不代表这份合同不存在、不用记档。
        doc_title_now = _doc_title(info.title) if info is not None else ""
        doc_path_now = str(ref.path) if (ref is not None and ref.path) else ""
        if doc_mode and not findings:
            fp = self.docscan.last_fingerprint or ""
            if fp and fp not in self._no_risk_reported:
                self._no_risk_reported.add(fp)
                src_note = (f"来源={ref.source if ref else '?'}"
                            f" 正文={ref.char_count if ref else 0} 字"
                            f" 路径={doc_path_now or '（空）'}")
                print(f"[本地预筛] {doc_title_now or doc_path_now or '未命名'}："
                      f"当前规则未命中；不代表完整审核无风险｜{src_note}", flush=True)
        if self.auto_archive_hook is not None and doc_path_now:
            try:
                self.auto_archive_hook(doc_path_now, doc_title_now, self.docscan.last_fingerprint)
            except Exception as exc:
                print(f"[归档] 自动归档钩子异常（不影响标注）：{type(exc).__name__}: {exc}", flush=True)
        elif self.auto_archive_hook is not None and doc_mode and doc_title_now and not self._cm_page_now:
            # 有正文却没有磁盘路径 → 无法上传，明确说清（否则用户只看到"没归档"却不知为何）。
            # ContractMind 合同页不算这种情况：那份合同本来就已经在系统里了，不需要再上传一次。
            # 有正文却没有磁盘路径 → 无法上传，明确说清（否则用户只看到"没归档"却不知为何）
            key = f"no-path:{doc_title_now}"
            if key not in self._nopath_reported:
                self._nopath_reported.add(key)
                print(f"[归档] 检测到合同「{doc_title_now}」但拿不到磁盘路径"
                      f"（WPS 未把它注册给 COM？），无法归档", flush=True)

        pipeline_note = ""
        if doc_mode:
            # ── 文档级清单模式（本轮架构调整的核心）─────────────────────────────
            # 风险清单已经在"读第一遍文档"时算好了（等级/理由/修改建议都来自规则库，
            # 与 ContractMind 同一套），屏幕侧只做一件事：**把清单里当前能看到的那几条
            # 显示出来**。所以缩放/翻页/滚动都不会改变清单本身，只会改变框的位置。
            outcome = self._locate_outcome(findings, ocr_result, frame)
            # ref 可能为 None（图片/网页/PDF 没有 COM 文档对象，清单来自累积的屏幕文本）
            src_label = ref.name if (ref is not None and ref.name) else "屏幕累积文本"
            pipeline_note = (f" | 文档清单 {len(findings)} 条"
                             f"（本次可见 {len(outcome.hits)} 条 · {src_label}）")
            skip_merge = True          # 清单是权威的，不需要"保留上一次的结论"
        else:
            outcome = analyze(
                frame,
                ocr_result,
                self.rule_set,
                process_name=info.process,
                min_confidence=self.settings.analysis.ocr_min_confidence,
            )
            if self.vlm_client is not None and self.vlm_client.ready:
                pipe = pipeline_mod.run_pipeline(
                    frame,
                    ocr_result,
                    self.rule_set,
                    vlm_client=self.vlm_client,
                    process_name=info.process,
                    window_title=info.title,
                    app=info.process,
                    min_confidence=self.settings.analysis.ocr_min_confidence,
                    context_text=context_text,
                )
                outcome.hits = pipe.hits
                pipeline_note = f" | {pipe.summary}"

        # 内容还在屏幕上就不该消失：把仍在可视区的既有结论并进来（同一处只留一份）。
        # 但"旧框位置不可信"的这一轮要跳过合并，直接用新结论替换。
        if skip_merge:
            kept_covered = 0
        else:
            outcome.hits, kept_covered = self._keep_covered_hits(
                outcome.hits, self_rects, info, trust_old=(not content_moved) or confident)
        if kept_covered:
            print(f"[merge] 保留 {kept_covered} 条仍在画面上的既有结论", flush=True)

        # 手动"重新框选"的兜底：按下去那一瞬间画面可能正好被别的窗口挡住 / 正在重排 /
        # 自己的卡片盖着正文，这一帧就一条都定位不到。**绝不能因此把好框弄丢**——
        # 用户按这个键是想"补框"，不是想清空。
        if not self._viewport_current():
            return
        self._rescan_fallback(outcome)

        self.tracker.mark_analyzed(state)
        self.cycles += 1
        # 记账并设冷却：默认**固定 3 秒**（用户要求）；机器很忙时按 _cooldown_scale 拉长。
        scan_seconds = max(0.2, (getattr(ocr_result, "elapsed_ms", 0.0) or 0.0) / 1000.0)
        base_cooldown = self.scan_cooldown_s if self.scan_cooldown_s else scan_seconds * self.cooldown_factor
        self._next_scan_allowed = time.monotonic() + base_cooldown * self._cooldown_scale
        # 屏幕文本已在 OCR 之后立刻累积过（见上，浏览器页面靠它攒出整份正文），这里不再重复
        self._decorate_hits(outcome.hits, frame)
        # 保留展开/决策状态，再把新结论登记为锚点
        self.anchors.remember_ui_state(self._current_hits())
        self.anchors.restore_ui_state(outcome.hits)
        self.anchors.set_hits(outcome.hits, frame, roi_origin=(x, y),
                              window_origin=info.client_origin, hwnd=info.hwnd)
        self._set_hits(outcome.hits)
        self._set_status(
            f"{info.process} · OCR {outcome.lines_scanned} 行 · 命中 {len(outcome.hits)} · {outcome.rule_source}"
            f"{document_note}"
        )

        title = (info.title or "")[:34]
        print(
            f"[{self.cycles:03d}] {info.process:<12} | {title:<34} | ROI {placement.reason:<6} {w}x{h} @({x},{y}) | "
            f"采集 {frame.elapsed_ms:5.1f}ms OCR {ocr_result.elapsed_ms:6.1f}ms 分析 {outcome.elapsed_ms:5.1f}ms | "
            f"行 {outcome.lines_scanned:3d} 命中 {len(outcome.hits)}（合并 {outcome.merged_groups} 组）"
            f" | 触发 {state.reason}(帧间 {state.distance:.4f} / 与上次分析 {state.distance_analyzed:.4f}"
            f" · 跟随 {self.anchors.last_mode} v{self.anchors.last_shift_px:+.0f}"
            f" h{self.anchors.last_shift_x_px:+.0f} 分{self.anchors.last_score:.2f})"
            + (f" | 剔除伪行 {outcome.artifact_lines}" if outcome.artifact_lines else "")
            + f"{pipeline_note}{document_note}",
            flush=True,
        )
        for hit in outcome.hits:
            print(f"      · {hit.level:<6} {hit.risk_name:<18} {hit.rect}", flush=True)
        if outcome.systemic_note:
            print(f"      ! {outcome.systemic_note}", flush=True)

        self._dump_qa(info, placement, outcome, ocr_result)

    # ------------------------------------------------------------------ 状态与落盘
    def _mask_rects(self, memory_s: float = 0.7) -> list[tuple[int, int, int, int]]:
        """要"抹平"的区域（屏幕物理像素），用于防自污染。

        关键：**框只抹它的四条边线，不抹框内部**。
        现在框里既没有底色也没有红字（只剩 1px 描边），把整条框涂掉等于把**正文**也涂掉——
        OCR 于是只能读出残句（实测读出"无任何例外"），再生成错位的重复框。
        只抹 2px 宽的边线：既盖住我们那条线，又几乎不动正文。

        另外把卡片/状态胶囊整体抹掉（它们里面真有我们的文字），并保留最近 0.7 秒的历史
        （卡片跟着鼠标走，只按"当下位置"抹会漏掉采集瞬间那一块）。
        """
        now = time.monotonic()
        band = 2
        out: list[tuple[int, int, int, int]] = []
        for hit in self._current_hits():
            x0, y0, x1, y1 = hit.rect
            out.append((x0 - band, y0 - band, x1 + band, y0 + band))     # 上边线
            out.append((x0 - band, y1 - band, x1 + band, y1 + band))     # 下边线
            out.append((x0 - band, y0 - band, x0 + band, y1 + band))     # 左边线
            out.append((x1 - band, y0 - band, x1 + band, y1 + band))     # 右边线

        win = self.overlay_window
        if win is not None and not getattr(win, "exclude_from_capture", True):
            try:
                fresh = list(win.last_drawn_rects())
            except Exception:
                fresh = []
            if fresh:
                pad = 4
                self._drawn_recent.append(
                    (now, [(r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad) for r in fresh]))
        self._drawn_recent = [item for item in self._drawn_recent if now - item[0] <= memory_s]
        for _, rects in self._drawn_recent:
            out.extend(rects)
        return out

    def _keep_covered_hits(self, fresh: list[Hit], self_rects, info,
                           trust_old: bool = True) -> tuple[list[Hit], int]:
        """本轮结论 ∪ **仍在屏幕上的**既有结论（同一处风险只留一份）。

        两条约定：
          * 只要条款内容还在屏幕上，标注就不该消失——所以换一轮分析不能把旧结论全丢掉；
          * 已经滚出可视区/窗口外的旧框要清掉，不能留在无关的正文上。

        另外要防"越滚越多"：遮挡会让 OCR 把相邻几行并成一块、位置偏掉的重复结论，
        这时**丢新的、留旧的**（旧的位置是没被遮挡时算出来的，更准）。
        """
        prev = self._current_hits()
        if not prev:
            return fresh, 0
        cx, cy = info.client_origin
        cw, ch = info.client_size

        def in_view(rect) -> bool:
            return rect[0] < cx + cw and cx < rect[2] and rect[1] < cy + ch and cy < rect[3]

        def covered(rect) -> bool:
            return any(rect[0] < sr[2] and sr[0] < rect[2] and rect[1] < sr[3] and sr[1] < rect[3]
                       for sr in self_rects)

        out = list(fresh)
        kept = 0
        replaced = 0
        for old in prev:
            if not in_view(old.rect):
                continue
            dup = next((h for h in out if _same_finding(old, h)), None)
            if dup is None:
                out.append(old)
                kept += 1
                continue
            # 旧结论被我们自己的标注盖住、新结论没被盖住时，说明新结论是从"被抹掉一块的
            # 画面"里读出来的，位置往往偏了 → 保留旧的那一份。
            # **前提是"文字确实没动"**：滚动之后旧的坐标已经过期，必须用新的。
            if trust_old and self_rects and covered(old.rect) and not covered(dup.rect):
                out.remove(dup)
                out.append(old)
                kept += 1
                replaced += 1
        if replaced:
            print(f"[dedupe] 用 {replaced} 条旧结论替换掉因遮挡而定位偏移的新结论", flush=True)
        return out, kept

    def _original_panel_lines(self, ocr):
        """ContractMind 合同页：只保留左侧"合同原文"栏的文本行。

        右侧审核结果栏会**再引用一遍证据原文**，不过滤的话框会落在右侧引用上，
        用户看到的就不是"框在我原文上"。划不出边界时原样返回（宁可不过滤，也不能丢内容）。
        """
        if not self._cm_page_now:
            return ocr.lines
        boundary = syspage.original_panel_boundary([(l.text, l.bbox) for l in ocr.lines])
        if boundary is None:
            return ocr.lines
        kept = [l for l in ocr.lines if float(l.bbox[0]) < boundary]
        return kept if len(kept) >= 3 else ocr.lines

    def _locate_findings(self, findings, ocr, frame) -> list[Hit]:
        """把"文档级结论清单"投影到当前画面：找得到就画框，找不到就不画。

        这是本轮架构调整的核心——屏幕侧只负责**显示**已有结论，
        不再从画面里"重新发现风险"，所以缩放/翻页/滚动都不会改变清单本身。
        """
        hits: list[Hit] = []
        lines = self._original_panel_lines(ocr)
        if lines is not ocr.lines:
            import copy as _copy

            ocr = _copy.copy(ocr)
            ocr.lines = lines
        for f in findings:
            regions = locate_mod.find_evidence_regions(f.evidence, ocr, frame)
            if not regions:
                continue
            best = regions[0]
            # OCR 给的是**字形紧框**，直接拿它画会让框线压在字上（实测比文字小 3–6px）。
            # 外扩 3px（物理像素）让它真正"包住"这一行，看起来才是"框在原文上"。
            bx0, by0, bx1, by1 = best.rect
            pad = 3
            rect = (bx0 - pad, by0 - pad, bx1 + pad, by1 + pad)
            hits.append(Hit(
                hit_id=f.finding_id,
                rect=tuple(rect),
                level=f.level,
                risk_type=f.risk_type,
                risk_name=f.risk_name,
                evidence=f.evidence,
                reason=f.reason,
                suggestion=f.suggestion,
                suggested_clause=str(getattr(f, "suggested_clause", "") or ""),
                confidence=round(0.5 + 0.5 * float(getattr(best, "score", 1.0)), 3),
                source=f.source,
                marks=[],
                reference_name=getattr(f, "reference_name", ""),
                reference_text=getattr(f, "reference_text", ""),
                reference_code=getattr(f, "reference_code", ""),
                # 卡片要显示的（来自 ContractMind 的风险条目）
                page_number=getattr(f, "page_number", 0) or 0,
                clause_number=str(getattr(f, "clause_number", "") or ""),
                category=str(getattr(f, "category", "") or ""),
                potential_impact=getattr(f, "potential_impact", "") or "",
                source_label=getattr(f, "source_label", "") or "",
                risk_confidence=float(getattr(f, "confidence", 0.0) or 0.0),
                risk_id=int(getattr(f, "risk_id", 0) or 0),
                contract_id=int(getattr(f, "contract_id", 0) or 0),
                variants=self._variants_for(f),
                ai_variant=self._ai_variant_for(f),      # AI 已经按方向写好的条款（跨画面刷新保留）
                # 已接受/已拒绝：重新定位换了对象也要看得出来（"已接受 · 撤销"不能消失）
                decision=self._decision_for(f.finding_id),
            ))
        return hits

    def _variants_for(self, f) -> list[dict]:
        """给一条结论准备「建议修改方案」里**真正能替换进文档**的条款（尽量凑够 2~3 个）。

        注意 ContractMind 的 `suggestion` 是**修改方向**（"协商明确付款期限、设置逾期责任"这类指路），
        **不是**可以替换原文的条款——直接拿它替换会把合同写成一句指导语（踩过）。所以只收完整条款：

          1. ContractMind 的 `suggested_clause`（模型评审时它是一条完整条款；规则评审时它不是条款）
          2. ContractMind 标准条款库里**同一类风险的若干条**参考条文（取前 2 条，给用户挑）
          3. AI 助手按修改方向生成的建议条款（异步补进来，见 main() 的 on_ai_answer）

        用户要求"起码 2~3 个选项"，所以按下"接受并修订"时若不足 2 个会自动去请 AI 再生成一个。
        """
        out: list[dict] = []
        seen: set[str] = set()

        def add(label: str, text: str, min_len: int = 24) -> None:
            text = (text or "").strip()
            if len(text) < min_len or text in seen:
                return
            seen.add(text)
            out.append({"label": label, "text": text})

        # ① 对方给的 suggested_clause：只有它确实像"条款"（不是那句修改方向）才收
        raw = (getattr(f, "suggested_clause", "") or "").strip()
        direction = (getattr(f, "suggestion", "") or "").strip()
        if raw and raw != direction:
            add("ContractMind 建议条款", raw, min_len=16)

        # ② 标准条款库：同类的前 2 条
        try:
            from sentinel import standards as _std

            refs = _std.references_for(getattr(f, "risk_type", ""), getattr(f, "risk_name", ""), limit=2)
        except Exception:
            refs = []
        for i, got in enumerate(refs or []):
            name = str(got[0] or "")
            add(f"参考条文 · {name or '标准条款库'}" + (f"（{i + 1}）" if i else ""), str(got[1] or ""))
        # ③ AI 已经按修改方向写好的条款：屏幕上重新定位、卡片重画时不能丢。
        #    门槛放到 12 字：它是明确要求"只输出条款正文"拿来的，短条款（如"乙方可提前三十日通知解除"）也算数。
        cached = self._ai_variant_for(f)
        if cached:
            add("AI 助手（按修改方向改写）", cached, min_len=12)
        return out[:3]

    # ------------------------------------------------- 记住"AI 按方向写好的条款"
    @staticmethod
    def _ai_clause_key(f) -> str:
        """按"哪一条风险"记住 AI 写的条款：合同号 + 风险号 + 证据片段。"""
        ev = str(getattr(f, "evidence", "") or "")[:40]
        return (f"{int(getattr(f, 'contract_id', 0) or 0)}"
                f"|{int(getattr(f, 'risk_id', 0) or 0)}|{ev}")

    def remember_ai_clause(self, hit, text: str) -> bool:
        """把 AI 生成的条款存进引擎级小表，**跨画面刷新保留**（返回是否是新的一条）。"""
        text = (text or "").strip()
        key = self._ai_clause_key(hit)
        if not text or not key:
            return False
        got = self._ai_variants.get(key) or []
        if text in got:
            return False
        got.append(text)
        self._ai_variants[key] = got[-self.MAX_AI_CLAUSES:]
        return True

    def _ai_variant_for(self, f) -> str:
        got = self._ai_variants.get(self._ai_clause_key(f)) or []
        return got[-1] if got else ""

    def _decision_for(self, finding_id: str) -> str | None:
        """这条结论之前被接受/拒绝过吗？（hit_id 稳定，重新定位后仍能带回卡片状态）"""
        return self._hit_decisions.get(finding_id)

    def direction_of(self, f) -> str:
        """ContractMind 给的**修改方向**（只做说明，不参与替换）。"""
        return (getattr(f, "suggestion", "") or "").strip()

    def _locate_outcome(self, findings, ocr, frame):
        """用"定位到的结论"拼出与旧流程同构的 AnalyzeOutcome（日志/QA 都不用改）。"""
        start = time.perf_counter()
        hits = self._locate_findings(findings, ocr, frame)
        hits, overlaps = _resolve_overlaps(hits)
        hits.sort(key=lambda h: (LEVEL_ORDER.get(h.level, 9), h.rect[1], h.rect[0]))
        return analyze_mod.AnalyzeOutcome(
            hits=hits,
            matched_lines=[],
            lines_scanned=len(ocr.lines),
            rules_tested=len(findings),
            rule_source=self.docscan.rule_set.source,
            rule_version=self.docscan.version,
            elapsed_ms=(time.perf_counter() - start) * 1000.0,
            frame_rect=frame.rect,
            systemic_note=systemic_assessment([h.risk_type for h in hits]),
            merged_groups=overlaps,
            overlaps_merged=overlaps,
        )

    def _set_hits(self, hits: list[Hit]) -> None:
        with self.lock:
            if hits and not self._viewport_current():
                return
            self.hits = hits
            self._hits_epoch = self._cycle_epoch

    def _set_status(self, text: str) -> None:
        with self.lock:
            self.status = text

    # ------------------------------------------------------------------ 现场信息与决策闭环
    def _accumulate_screen_text(self, hwnd: int, ocr_result) -> None:
        """按窗口累计识别到的文本行（去重），供网页/图片场景生成整份修订稿。"""
        bucket = self._screen_text.setdefault(hwnd, [])
        seen = {_norm_line(x) for x in bucket}
        for line in ocr_result.lines:
            key = _norm_line(line.text)
            if len(key) >= 4 and key not in seen:
                bucket.append(line.text.strip())
                seen.add(key)
        if len(bucket) > 4000:
            del bucket[: len(bucket) - 4000]

    def screen_text_for(self, hwnd: int) -> str:
        return "\n".join(self._screen_text.get(hwnd, []))

    def _decorate_hits(self, hits, frame) -> None:
        """采样纸张底色 + 估计字号（红字覆盖渲染要用，见 docs/02 §5.4）。"""
        for hit in hits:
            x0, y0, x1, y1 = hit.rect
            try:
                hit.bg_color = frame.sample_region_median(
                    x0 - frame.rect[0], y0 - frame.rect[1], x1 - frame.rect[0], y1 - frame.rect[1]
                )
            except Exception:
                hit.bg_color = None
            hit.font_size = int(max(11, min(28, round(max(1, y1 - y0) / 1.45))))

    def handle_decision(self, hit_id: str, action: str) -> str:
        """接受 / 拒绝 / 撤销 的完整闭环（FR-08 + FR-09）。

        `accept_variant:N` = 用第 N 个「建议修改方案」替换原文（卡片上点圈1/圈2/圈3）。
        """
        hit = next((h for h in self._current_hits() if h.hit_id == hit_id), None)
        if hit is None:
            return "未找到该命中（可能已随画面刷新）"
        variant_text = ""
        if action.startswith("accept_variant:"):
            try:
                idx = int(action.split(":", 1)[1])
            except ValueError:
                idx = 0
            variant_text = hit.suggestion_text(idx)
            if not variant_text:
                return f"方案 {idx} 没有内容，无法替换"
            action = "accept"
        elif action == "accept":
            # 普通"接受并修订"：只能用**可替换条款**（参考条文 / AI 建议条款）。
            # ContractMind 的 `suggestion` 是**修改方向**（指路），拿它替换原文会把合同写成一句指导语。
            variant_text = hit.suggestion_text(1) if hit.variants else ""
            if not variant_text:
                return ("这条 ContractMind 只给了修改方向、没有可直接替换的条款："
                        "已请 AI 助手按该方向生成条款，稍候再点一次（也可点卡片上的『询问 AI 助手』）")
        info = winapi.foreground_info()
        # 注意：这里的前台窗口**可能是覆盖层自己**（用户刚点的就是卡片上的按钮）。
        # 所以"改写的是哪份文档"以 resolver / last_document_ref 的路径为准，
        # 重新定位的归属也靠路径判定（见 _forced_contract_cid）。
        ref = self.resolver.resolve(info) if info is not None else None
        # 优先改"组件正在分析的那份文档"：用户可能点了卡片之后切了窗口，
        # 那时按前台窗口去找文档会改错文件（甚至找不到）。
        if (ref is None or not ref.path) and self.last_document_ref is not None:
            ref = self.last_document_ref
            info = None
        edit_path = str(getattr(ref, "path", "") or "")
        doc_hash = ref.text_hash if ref else ""

        if action == "reject":
            d = self.decisions.record(hit_id, "reject", doc_hash=doc_hash,
                                      risk_type=hit.risk_type, risk_name=hit.risk_name)
            hit.decision = "reject"
            self._hit_decisions[hit_id] = "reject"
            return f"已拒绝「{hit.risk_name}」（记录 {d.id}）"

        if action == "undo":
            d = self.decisions.last_undoable()
            if d is None:
                return "没有可撤销的修订（已超出 10 秒撤销窗口）"
            if d.method == "word-com":
                ok, msg = self.rewriter.undo(1)
                # 真机事实：WPS 的 Undo 会"静默成功"却不回退 —— 必须校验并兜底
                time.sleep(0.4)
                still = self._document_contains(d, hit)
                if still:
                    edit = self._applied_edits.get(d.id)
                    if edit is not None:
                        ok2, msg2 = self.rewriter.reverse_edit(edit)
                        msg = f"{msg} → Undo 未生效，已用反向替换恢复（{msg2}）"
                    else:
                        msg = f"{msg} → Undo 未生效，且缺少回退所需信息（可用备份 {d.backup_path or '无'}）"
            else:
                ok, msg = True, "已撤销决策记录（生成的修订稿文件保留在磁盘）"
            self.decisions.mark_undone(d.id)
            self._hit_decisions.pop(hit_id, None)
            # 撤回也改了原文 → 同样要重新定位，把框放回恢复后的文字上
            self._force_rescan_after_edit(
                int(getattr(hit, "contract_id", 0) or 0),
                reason=f"已撤销 {d.id} 的修订",
                doc_path=edit_path,
            )
            return f"撤销 {d.id}：{msg}"

        edit = rewrite_mod.RevisionEdit(
            original_text=hit.evidence,
            # ⚠ 兜底里**绝不能**出现 hit.suggestion：那是"修改方向"（指路语），不是条款。
            new_text=variant_text or hit.suggested_clause or "",
            risk_type=hit.risk_type,
            risk_name=hit.risk_name,
            reason=hit.reason,
            hit_id=hit_id,
        )
        if not edit.new_text.strip():
            return "这条还没有可用的建议条款（需要模型生成，可在设置里配置视觉模型）"
        result = self._apply_edit(edit, ref, info)
        d = self.decisions.record(
            hit_id, "accept", doc_hash=doc_hash, risk_type=hit.risk_type, risk_name=hit.risk_name,
            output_path=result.output_path, backup_path=result.backup_path, method=result.method,
        )
        if result.ok:
            hit.decision = "accept"
            hit.revision_undoable = result.method == "word-com"
            self._applied_edits[d.id] = edit
            self._hit_decisions[hit_id] = "accept"
            # 原文已经变了 → 让下一轮丢掉旧框、按**新原文**重新定位（这一条被改掉后框会自然消失，
            # 后面还没处理的条款要重新量位置，否则框会偏到别的行上）。
            self._force_rescan_after_edit(
                int(getattr(hit, "contract_id", 0) or 0),
                reason=f"已写入「{hit.risk_name or hit.risk_type}」的修订",
                doc_path=edit_path,
            )
            return f"{result.message}｜通道 {result.method}｜记录 {d.id}｜产物 {result.output_path or '（原文件内修订）'}"
        return f"改写未完成（{result.method}）：{result.message}"

    def _document_contains(self, decision, hit) -> bool:
        """校验文档里是否还留着刚写入的建议条款（用于判断 Undo 是否真的生效）。"""
        try:
            info = winapi.foreground_info()
            ref = self.resolver.resolve(info, force=True) if info else None
            if ref is None or not ref.text:
                return False
            probe = (hit.suggested_clause or hit.suggestion or "")[:20]
            return bool(probe) and probe in ref.text
        except Exception:
            return False

    def _apply_edit(self, edit, ref, info):
        """按文件类型选择通道：Word 原地改 / PDF 生成 Word 修订版 / 屏幕全文生成整份修订稿。"""
        path = Path(ref.path) if (ref and ref.path) else None
        suffix = path.suffix.lower() if path else ""
        if path and path.exists() and suffix in (".docx", ".doc", ".docm", ".wps"):
            result = self.rewriter.apply([edit])
            if result.ok:
                # 写后校验：真的在文档里能看到新文字才算成功（WPS 有时候"说成功但不落盘"）
                if not self._document_contains_edit(edit):
                    return rewrite_mod.RewriteResult(
                        ok=False, method=result.method,
                        message=f"{result.message}，但文档里读不到新内容（可能未保存/被撤销）",
                        output_path=result.output_path, backup_path=result.backup_path,
                    )
            return result
        if path and path.exists() and suffix == ".pdf":
            return rewrite_mod.pdf_to_revision(path, [edit])
        text = (ref.text if ref and ref.text else "") or self.screen_text_for(info.hwnd if info else 0)
        name = (ref.name if ref and ref.name else "屏幕采集合同").rsplit(".", 1)[0]
        return rewrite_mod.generate_from_screen(text, [edit], name=name)

    def _document_contains_edit(self, edit) -> bool:
        """文档里现在能不能读到这条修订的新文字（写后校验，防止"说成功其实没落盘"）。"""
        needle = _norm_line(edit.new_text or "")[:24]
        if not needle:
            return True
        try:
            app = self.rewriter.attach()
            if app is None:
                return True                      # 连不上就没法校验，不因此判失败
            for doc in app.Documents:
                try:
                    text = _norm_line(str(doc.Content.Text or ""))
                except Exception:
                    continue
                if needle in text:
                    return True
        except Exception:
            return True
        return False

    def outputs(self) -> list[str]:
        seen: list[str] = []
        for d in self.decisions.list(limit=50):
            if d.output_path and d.output_path not in seen and d.action == "accept" and not d.undone:
                seen.append(d.output_path)
        return seen

    def _dump_follow_qa(self, info, hits, dx, dy, content_dy, score) -> None:
        """把"跟随之后"的框位置写盘，供 QA 截图核对框是否仍落在文字上。"""
        try:
            QA_DIR.mkdir(parents=True, exist_ok=True)
            payload = {
                "ts": time.time(),
                "mode": "follow",
                "window": {"process": info.process, "title": info.title, "hwnd": info.hwnd,
                           "client_rect": list(info.client_rect)},
                "shift": {"roi_dx": dx, "roi_dy": dy, "content_dy": round(content_dy, 1), "score": round(score, 3)},
                "hits": [
                    {"hit_id": h.hit_id, "rect": list(h.rect), "level": h.level,
                     "risk_name": h.risk_name, "evidence": h.evidence}
                    for h in hits
                ],
            }
            (QA_DIR / "last_follow.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            print(f"[warn] 写 follow QA 失败：{exc}", flush=True)

    def _dump_qa(self, info, placement, outcome, ocr_result) -> None:
        """把这一轮的框选结果写到 storage/qa/last_hits.json，供 QA 脚本核对。"""
        try:
            QA_DIR.mkdir(parents=True, exist_ok=True)
            payload = {
                "ts": time.time(),
                "window": {"process": info.process, "title": info.title, "hwnd": info.hwnd,
                           "client_rect": list(info.client_rect)},
                "roi": placement.to_dict(),
                "rule_source": outcome.rule_source,
                "rule_version": outcome.rule_version,
                "ocr_lines": outcome.lines_scanned,
                "ocr_detail": [
                    {"text": getattr(line, "text", ""), "bbox": list(getattr(line, "bbox", ()) or ())}
                    for line in getattr(ocr_result, "lines", [])
                ],
                "hits": [
                    {
                        "hit_id": h.hit_id,
                        "rect": list(h.rect),
                        "level": h.level,
                        "risk_type": h.risk_type,
                        "risk_name": h.risk_name,
                        "evidence": h.evidence,
                        "confidence": h.confidence,
                        "expanded": bool(getattr(h, "expanded", False)),
                        "has_suggested_clause": bool(h.suggested_clause),
                        "decision": getattr(h, "decision", None),
                    }
                    for h in outcome.hits
                ],
                "matched_lines": [m.to_dict() for m in outcome.matched_lines[:20]],
                "summary": outcome.summary(),
            }
            (QA_DIR / "last_hits.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            print(f"[warn] 写 QA 记录失败: {exc}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="ContractSentinel M1 演示")
    parser.add_argument("--any", action="store_true", help="分析任意前台窗口")
    parser.add_argument("--seconds", type=float, default=0.0, help="运行 N 秒后退出（0=一直运行）")
    parser.add_argument("--once", action="store_true", help="完成一次分析后退出")
    parser.add_argument("--high-contrast", action="store_true")
    parser.add_argument("--interval", type=int, default=0, help="轮询间隔毫秒")
    parser.add_argument("--capture-visible", action="store_true",
                        help="让覆盖层出现在截图里（仅供开发期截图验收；默认不出现）")
    parser.add_argument("--vlm-stub", action="store_true",
                        help="用进程内 VLM 桩服务跑通「规则 + 模型 + 融合」全链路（无需密钥）")
    parser.add_argument("--vlm-url", default="", help="OpenAI 兼容的视觉模型端点（如 Qwen-VL 兼容模式）")
    parser.add_argument("--vlm-model", default="", help="视觉模型名")
    parser.add_argument("--vlm-key", default="", help="API Key（也可只放进设置/凭据管理器）")
    parser.add_argument("--open-output", action="store_true", help="退出时自动打开生成的修订合同（FR-09）")
    parser.add_argument("--demo-expand", action="store_true",
                        help="演示用：首轮分析后自动展开等级最高的一条（展示分析/建议/接受拒绝与红字覆盖）")
    parser.add_argument("--freeze-after", type=int, default=0,
                        help="演示用：分析 N 轮后定格（保持画面稳定，便于截图/演示）")
    parser.add_argument("--roi-center", action="store_true",
                        help="演示用：阅读区固定在窗口中央（不跟随鼠标，便于复现）")
    parser.add_argument("--pin-title", default="",
                        help="固定监控标题包含该字符串的窗口（切到别的应用也不会丢标注）")
    parser.add_argument("--no-icon", action="store_true", help="不显示悬浮小图标（测试用）")
    parser.add_argument("--read-only-sync", action="store_true",
                        help="验证用：同步已有审核，不自动上传或触发真实模型审核")
    parser.add_argument("--qa-grab", default="",
                        help="诊断用：N 秒后把覆盖层自己的渲染导出成 PNG（证明它画了什么）")
    parser.add_argument("--qa-grab-after", type=float, default=12.0, help="--qa-grab 的等待秒数")
    parser.add_argument("--allow-capture", action="store_true",
                        help="允许组件被截图/录屏捕获（远程桌面或串流观看时必须打开）")
    parser.add_argument("--max-cpu-load", type=float, default=0.0,
                        help="QA：覆盖 CPU 硬阈值（0=用默认 0.95）")
    parser.add_argument("--busy-cpu-load", type=float, default=0.0,
                        help="QA：覆盖 CPU 软阈值（0=用默认 0.80）")
    parser.add_argument("--scan-budget", type=int, default=0,
                        help="QA：覆盖每分钟扫描上限（0=用默认 24）")
    parser.add_argument("--scan-cooldown", type=float, default=None,
                        help="扫完一次歇几秒（默认 0.8；机器很忙时会自动拉长）")
    parser.add_argument("--qa-state", default="", help="QA：把覆盖层交互状态写到这个 json 文件")
    parser.add_argument("--log-file", default="",
                        help="把输出同时写一份到这个文件（常驻进程建议加：包装器掉了也还有日志）")
    parser.add_argument("--any-fg", action="store_true",
                        help="目标窗口不在前台时也继续分析（QA 用；正常使用不要开）")
    parser.add_argument("--allow-multi", action="store_true",
                        help="允许同时运行多个实例（默认禁止，防止标注互相打架）")
    args = parser.parse_args()

    config.ensure_dirs()
    if args.log_file:
        # 先把日志接上再干别的：启动阶段的失败也要留下痕迹
        try:
            log_path = Path(args.log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = log_path.open("a", encoding="utf-8", buffering=1)
            sys.stdout = _Tee(sys.stdout, log_fh)
            sys.stderr = _Tee(sys.stderr, log_fh)
            print(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 组件启动，日志同时写入 "
                  f"{log_path} =====", flush=True)
        except Exception as exc:
            print(f"[warn] 日志文件打不开（{type(exc).__name__}: {exc}），只输出到控制台")
    if not args.allow_multi and not winapi.acquire_single_instance():
        winapi.PanelWakeup.request()
        print("[info] 组件已运行，已请求打开现有设置面板。")
        return 0
    panel_wakeup = winapi.PanelWakeup()
    settings = config.Settings.load()
    if args.interval:
        settings.monitor.poll_interval_ms = args.interval
    if args.high_contrast:
        settings.appearance.high_contrast = True

    ok, err = ocr_vision.available()
    if not ok:
        print(f"[fatal] OCR 引擎不可用：{err}")
        return 2
    ocr_vision.configure(settings.analysis.ocr_intra_threads)
    print(f"[info] OCR 推理线程数：{ocr_vision.current_threads()}（本机 6 核高负载下最优）")

    rule_set = rules_mod.load_rules()
    print(f"[info] 规则来源：{rule_set.source} | 版本 {rule_set.version} | 共 {rule_set.count} 条")
    if rule_set.source == "builtin":
        print("[info] 提示：ContractMind 未提供规则快照，当前使用内置兜底规则。")
        print("       启动 ContractMind 后运行 scripts\\sync_rules.py 可拉取其真实规则库。")

    display = DisplayManager(settings.dpi)
    allow_capture = args.allow_capture or bool(getattr(settings.appearance, "allow_capture", False))
    settings.appearance.allow_capture = allow_capture      # 让悬浮图标也遵循同一开关
    exclude = settings.appearance.exclude_from_capture and not args.capture_visible and not allow_capture
    app = OverlayApp(display, high_contrast=settings.appearance.high_contrast, exclude_from_capture=exclude,
                     revision_mode=settings.appearance.revision_mode, appearance=settings.appearance)
    app.window.keyword_marks = bool(getattr(settings.appearance, "keyword_marks", False))
    overlay_hwnd = int(app.window.winId())
    print(f"[info] 覆盖层是否从截图中排除：{'是' if exclude else '否（可被截图/录屏/远程捕获）'}")

    # 视觉模型：命令行 > 设置；未配置时管线自动退化为纯规则路径
    stub_server = None
    vlm_client: VlmClient | None = None
    if args.vlm_stub:
        from sentinel.vision.stub_server import VlmStubServer

        stub_server = VlmStubServer().start()
        vlm_client = VlmClient(VlmConfig(enabled=True, base_url=stub_server.base_url, model="stub-vl"))
        print(f"[info] 已启用 VLM 桩服务：{stub_server.base_url}（仅用于演示/验证）")
    elif args.vlm_url and args.vlm_model:
        vlm_client = VlmClient(VlmConfig(enabled=True, base_url=args.vlm_url, model=args.vlm_model,
                                         api_key=args.vlm_key))
        print(f"[info] 已启用真实视觉模型：{args.vlm_model} @ {args.vlm_url}")
    elif settings.analysis.vlm_enabled and settings.analysis.vlm_base_url and settings.analysis.vlm_model:
        vlm_client = VlmClient(VlmConfig(enabled=True, base_url=settings.analysis.vlm_base_url,
                                         model=settings.analysis.vlm_model))
        print(f"[info] 已启用设置中的视觉模型：{settings.analysis.vlm_model}")
    else:
        print("[info] 未配置视觉模型 → 使用纯规则路径（设置里可添加 OpenAI 兼容端点）")

    def _warmup() -> None:
        """提前加载 OCR 模型：否则第一次分析要多等 3–10 秒（本机实测）。

        2026-10-07 补强：只预热 320×200 的小图不够——识别是按**输入尺寸**编译算子的，
        真实阅读区是 1600×1200，第一次正式扫描仍然要付 2~3 秒的编译成本（实测首轮 4.0s、
        之后 1.5s）。这里再补一张"和真实阅读区同尺寸"的空图预热一次，把那份成本挪到启动阶段。
        """
        try:
            frame = capture.capture_rect(0, 0, 320, 200)
            start = time.perf_counter()
            ocr_vision.recognize(frame)
            print(f"[info] OCR 引擎预热完成（{time.perf_counter() - start:.1f}s）", flush=True)
        except Exception as exc:
            print(f"[warn] OCR 预热失败：{exc}", flush=True)
        try:
            w, h = 1600, 1200
            import numpy as _np

            from sentinel.capture import Frame as _Frame

            blank = _Frame(_np.zeros((h, w, 4), dtype=_np.uint8).tobytes(), w, h, (0, 0, w, h), 0.0)
            start = time.perf_counter()
            ocr_vision.recognize(blank)
            print(f"[info] OCR 大图预热完成（{w}×{h}，{time.perf_counter() - start:.1f}s）"
                  f"——首屏框选不必再等算子编译", flush=True)
        except Exception as exc:
            print(f"[warn] OCR 大图预热跳过：{type(exc).__name__}: {exc}", flush=True)

    threading.Thread(target=_warmup, name="ocr-warmup", daemon=True).start()

    engine = DemoEngine(settings, display, rule_set, args.any, overlay_hwnd, vlm_client=vlm_client,
                        freeze_after=args.freeze_after)
    engine.roi_center = args.roi_center
    engine.any_fg = args.any_fg
    if args.max_cpu_load:
        engine.max_cpu_load = args.max_cpu_load
    if args.busy_cpu_load:
        engine.busy_cpu_load = args.busy_cpu_load
    if args.scan_budget:
        engine.scan_budget_per_min = args.scan_budget
    if args.scan_cooldown is not None:
        engine.scan_cooldown_s = float(args.scan_cooldown)

    engine.pin_title = args.pin_title
    engine.ignore_hwnds = {overlay_hwnd}
    engine.overlay_window = app.window
    if args.pin_title:
        print(f"[info] 固定监控标题包含「{args.pin_title}」的窗口（你切到任何应用都不会丢标注）")
    engine.start()

    # 悬浮小图标 + 设置面板 + 全局快捷键
    control = None
    if not args.no_icon:
        control = control_mod.ControlCenter(app.window, settings, config.SETTINGS_PATH)
        control.read_only_sync = args.read_only_sync
        # 覆盖层识别到文档时回调它：开关打开才真的上传，同一份只归档一次。
        # 注意必须挂在 **engine** 上——`_cycle` 是 DemoEngine 的方法，挂在 `app`（OverlayApp）
        # 上等于没挂：自动归档从来没被调用过，用户看到的就是"明明开了开关却没归档"。
        engine.auto_archive_hook = control.maybe_auto_archive
        app.auto_archive_hook = control.maybe_auto_archive      # 兼容：两处都留一份引用
        # 后台评审结论就绪 → 通知覆盖层改用对方的结论框原文
        control.on_remote_ready = engine.remote_updated
        # 「立即重新框选」快捷键（默认 F9）：漏框/忘框时手动刷新一次，见 DemoEngine.force_rescan
        control.rescan_hook = engine.force_rescan
        if getattr(control, "rescan_result", ("", ""))[0]:
            print(f"[info] 重新框选快捷键：{control.rescan_result[1]}"
                  f"（{control.rescan_result[0]}）")

        # ── "就着系统来"：屏幕上就是 ContractMind 合同页时，直接采用该合同的后台结论 ──
        def _remote_findings(cid: int):
            """合同号 → 该合同的后台结论（DocFinding 列表）。未登录/不可达返回 None（退回本地）。"""
            sync = getattr(control, "cm_sync", None)
            if sync is None:
                return None
            try:
                return sync.findings_for_contract(int(cid))
            except Exception:
                return None

        def _match_contract_by_text(text: str):
            sync = getattr(control, "cm_sync", None)
            if sync is None:
                return None, 0.0, "同步未初始化"
            try:
                return sync.match_contract_by_text(text)
            except Exception as exc:
                return None, 0.0, f"{type(exc).__name__}: {exc}"

        def _follow_system_contract(cid: int):
            """页面切了合同 → 面板同步选中同一条，保证"清单"和"框选"是同一份合同。"""
            if getattr(control, "_cm_contract_id", 0) == int(cid):
                return
            try:
                control._cm_bridge.select.emit(int(cid))
            except Exception:
                pass

        engine.remote_findings_hook = _remote_findings
        engine.contract_match_hook = _match_contract_by_text
        engine.system_contract_hook = _follow_system_contract
        engine.docscan.remote_resolver = _remote_findings
        # 「按正文认领合同」：WPS/PDF/网页里打开的合同，即使指纹对不上，也用正文去后台认领，
        # 认到就直接采用该合同的后台结论（用户要求"就着系统来"）
        engine.docscan.contract_matcher = _match_contract_by_text
        control.show()
        engine.ignore_hwnds.add(int(control.icon.winId()))
        print("[info] 悬浮图标已就位（可拖动；单击打开设置面板）")
        print(f"[info] 临时隐藏快捷键：{control.hotkeys.current or '（未设置）'}"
              f" | 注册成功={control.hotkeys.registered}")
        print("[info] 窗口位置/大小完全由你决定：文档窗口只要还有一部分露在屏幕上就会继续标注")

    expanded_once = [False]

    def sync() -> None:
        if panel_wakeup.consume() and control is not None:
            if not control.panel.isVisible():
                control.toggle_panel()
            else:
                control.panel.raise_()
                control.panel.activateWindow()
        engine._viewport_masks = tuple(app.window.last_drawn_rects())
        info = winapi.foreground_info()
        keys_down = {key for key in (0x21, 0x22) if winapi.user32.GetAsyncKeyState(key) & 0x8000}
        if keys_down - getattr(engine, "_page_keys_down", set()):
            if info and settings.is_monitored(info.process):
                engine.viewport_navigation()
        engine._page_keys_down = keys_down
        hits, status = engine.snapshot()
        undoable = engine.decisions.last_undoable()
        for h in hits:
            if h.decision == "accept":
                h.revision_undoable = bool(undoable and undoable.hit_id == h.hit_id)
        if args.demo_expand and hits and not expanded_once[0]:
            # 优先展开"带可替换条款"的最高等级命中，这样能同时展示红字覆盖
            target = next((h for h in hits if h.suggested_clause), hits[0])
            target.expanded = True
            engine.anchors.remember_ui_state(hits)
            expanded_once[0] = True
        app.window.set_hits(hits)
        app.window.status_anchor = getattr(engine, "status_anchor", None)
        app.window.set_status(status)
        if control is not None:
            control.set_badge(len(hits), status)
        if args.qa_state:
            # QA：把覆盖层交互状态落盘，便于自动化核对
            # （右键有没有弹出卡片、卡片有没有展开、鼠标穿透状态、每条的决策）
            try:
                w = app.window
                QA_DIR.mkdir(parents=True, exist_ok=True)
                payload = {
                    "ts": time.time(),
                    "monotonic": time.monotonic(),
                    "viewport_epoch": engine.viewport.epoch,
                    "hits_epoch": engine._hits_epoch,
                    "viewport_changed_at": engine.viewport.changed_at,
                    "status": status,
                    "card_hit_id": w.card_hit_id(),
                    "card_rect": (list(w.card_rect_physical()) if w.card_rect_physical() else None),
                    "card_buttons": w.card_buttons_physical(),
                    "variants": w.variant_rects_physical(),
                    "click_through": bool(w._click_through),
                    "enabled": bool(w.enabled),
                    "scan_cooldown_s": float(engine.scan_cooldown_s),
                    "cooldown_remaining": round(max(0.0, engine._next_scan_allowed - time.monotonic()), 2),
                    "hits": [
                        {"hit_id": h.hit_id, "rect": list(h.rect), "level": h.level,
                         "risk_name": h.risk_name, "expanded": bool(h.expanded),
                         "decision": h.decision,
                         # 卡片新功能的可观测状态（QA 靠它判定反馈/AI 是否真的发生了）
                         "risk_id": int(getattr(h, "risk_id", 0) or 0),
                         "clause_number": getattr(h, "clause_number", ""),
                         "page_number": int(getattr(h, "page_number", 0) or 0),
                         "source_label": getattr(h, "source_label", ""),
                         "risk_confidence": float(getattr(h, "risk_confidence", 0.0) or 0.0),
                         "fb_note": getattr(h, "fb_note", ""),
                         "ai_state": getattr(h, "ai_state", ""),
                         "ai_text": (getattr(h, "ai_text", "") or "")[:200]}
                        for h in hits
                    ],
                }
                target = Path(args.qa_state)
                if not target.is_absolute():
                    target = ROOT / target
                target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as exc:
                print(f"[warn] 写覆盖层状态失败：{exc}", flush=True)

    timer_interval_ms = 120

    def on_decision(hit_id: str, action: str) -> None:
        # ⚠ 关键：这个回调是从**鼠标钩子**里直接发出来的，而钩子回调运行在操作系统的
        # "输入同步调用"上下文里——在那里发出去 COM 调用会被拒（实测 0x8001010D =
        # RPC_E_CALL_CANCELED，表现就是"点接受并修订没反应"）。
        # 所以这里只把活派发回 Qt 事件循环，真正改 Word 的动作在普通上下文里跑。
        def run() -> None:
            label = {"accept": "接受并修订", "reject": "拒绝", "undo": "撤销"}.get(action, action)
            try:
                message = engine.handle_decision(hit_id, action)
            except Exception as exc:                     # noqa: BLE001
                message = f"{type(exc).__name__}: {exc}"
            print(f"[decision] {label} {hit_id} → {message}", flush=True)
            app.window.set_hits(engine._current_hits())
            app.window.set_status(message[:80])
            app.window.update()

        QTimer.singleShot(0, run)

    app.window.decision_made.connect(on_decision)

    def _hit_by_id(hit_id: str):
        return next((h for h in engine._current_hits() if h.hit_id == hit_id), None)

    def on_feedback(hit_id: str, kind: str) -> None:
        """卡片上的"正确 / 误报 / 修正"：回传给 ContractMind（走同步门面里那一处实现）。"""
        hit = _hit_by_id(hit_id)
        if hit is None or control is None:
            return
        label = {"correct": "正确", "wrong": "误报", "fix": "修正"}.get(kind, kind)
        ok, msg = control.feedback_for_hit(hit, kind)
        hit.fb_note = ("已回传：" if ok else "未回传：") + label
        print(f"[feedback] {label} {hit.risk_name or hit.risk_type} → {msg}", flush=True)
        app.window.update()

    def on_ask_ai(hit_id: str) -> None:
        """卡片上的"询问 AI 助手"：问原因/依据（不是要条款）。"""
        hit = _hit_by_id(hit_id)
        if hit is None or control is None:
            return
        hit.ai_state = "asking"
        app.window.update()
        control.ask_ai_for_hit(hit)
        print(f"[ai] 询问 AI 助手：{hit.risk_name or hit.risk_type}", flush=True)

    def on_want_clause(hit_id: str) -> None:
        """按下"接受并修订"但可替换条款不足 2 个 → 请 AI **按修改方向**改写原条款。"""
        hit = _hit_by_id(hit_id)
        if hit is None or control is None:
            return
        print(f"[ai] 按修改方向生成条款：{hit.risk_name or hit.risk_type}"
              f"｜方向：{(hit.suggestion or '')[:40]}", flush=True)
        control.ask_ai_for_hit(hit, want_clause=True)

    def on_ai_answer(hit_id: str, ok: bool, text: str) -> None:
        hit = _hit_by_id(hit_id)
        if hit is None:
            return
        hit.ai_state = "done" if ok else "failed"
        hit.ai_text = text
        hit.expanded = True                     # 有回答了就直接展开给他看
        # AI 给的建议条款 → 作为一个备选方案（拿到才算数）
        clause = (getattr(hit, "ai_variant", "") or "").strip()
        if ok and clause:
            # 同时记进引擎级小表：之后重新定位把 Hit 换成新对象，这条也还能选（不丢）
            engine.remember_ai_clause(hit, clause)
            if all(clause != v.get("text") for v in hit.variants):
                hit.variants.append({"label": "AI 助手（按修改方向改写）", "text": clause})
        # 用户要求"起码 2~3 个选项"：还不够 2 个就再问一次（换个更保守的写法）
        if (len(hit.variants) < 2 and not hit.ai_retried
                and hit.variants_open and control is not None):
            hit.ai_retried = True
            hit.ai_state = "asking"
            print("[ai] 方案不足 2 个 → 再请 AI 给一个更保守的写法", flush=True)
            control.ask_ai_for_hit(
                hit, question="请再给一个**更保守、对我方更有利**的条款写法（只输出条款正文）。")
        print(f"[ai] {'回答' if ok else '失败'}（{len(text)} 字"
              + (f"；附建议条款 {len(clause)} 字" if clause else "") + f"）：{text[:70]}", flush=True)
        app.window.set_hits(engine._current_hits())
        app.window.update()

    app.window.feedback_made.connect(on_feedback)
    app.window.ask_ai_requested.connect(on_ask_ai)
    app.window.clause_requested.connect(on_want_clause)

    def on_suggestion(hit_id: str, index: int) -> None:
        """点了卡片上的圈N 或它的气泡 → 用第 N 个方案替换 Word 原文（同样要派发回事件循环）"""
        def run() -> None:
            try:
                message = engine.handle_decision(hit_id, f"accept_variant:{index}")
            except Exception as exc:                     # noqa: BLE001
                message = f"{type(exc).__name__}: {exc}"
            print(f"[suggest] 方案 {index} {hit_id} → {message}", flush=True)
            app.window.set_hits(engine._current_hits())
            app.window.set_status(message[:80])
            app.window.update()

        QTimer.singleShot(0, run)

    app.window.suggestion_clicked.connect(on_suggestion)
    if control is not None:
        control.on_ai_answer(on_ai_answer)
    timer = QTimer()
    timer.timeout.connect(sync)
    timer.start(timer_interval_ms)

    # 全局鼠标钩子：右击框 → 打开/切换提示卡；左键点别处 → 收起提示卡。    # 覆盖层平时是鼠标穿透的（不挡你在 WPS 里操作），所以只能靠这个低级钩子拿到右击。
    from sentinel.mousehook import MouseHook

    def on_right_down(x: int, y: int) -> bool:
        hit = app.window.hit_at_physical(x, y)
        if hit is None:
            # 兜底：覆盖层窗口里的列表是主线程每 120ms 推过去的，可能比 worker 侧旧一帧；
            # 再拿 worker 的最新列表、并放宽容差找一次（"明明点在框里却没命中"就是这个原因）。
            hits_now, _status = engine.snapshot()
            best, best_d = None, 1e9
            for h in hits_now:
                rx0, ry0, rx1, ry1 = h.rect
                d = max(rx0 - x, 0, x - rx1) + max(ry0 - y, 0, y - ry1)
                if d < best_d:
                    best, best_d = h, d
            if best is not None and best_d <= 14:
                hit = best
            else:
                near = f"最近 {best_d:.0f}px" if best is not None else "无"
                print(f"[right-click] 未命中 @({x},{y})｜当前 {len(hits_now)} 条，{near}"
                      f"｜前两条 {[list(h.rect) for h in hits_now[:2]]}", flush=True)
                return False                   # 不在框上：右键照常交给 WPS（弹它自己的菜单）
        opened = app.window.toggle_card(hit.hit_id)
        print(f"[right-click] {hit.risk_name} → {'显示提示卡' if opened else '收起提示卡'}"
              f"｜@({x},{y}) 框={list(hit.rect)}", flush=True)
        return True                            # 吞掉：不要在框上弹 WPS 的右键菜单

    def on_left_down(x: int, y: int) -> bool:
        # ⓪ 点在「建议修改方案」的圈或气泡上 → 把建议写进文档（并吞掉这次点击）
        if app.window.handle_suggest_click(x, y):
            print(f"[suggest] 点击建议圈/气泡 @({x},{y}) → 替换文档内容", flush=True)
            return True
        # ① 点在卡片上 → 我们自己处理（展开/收起/接受/拒绝），并吞掉这次点击
        if app.window.handle_card_click(x, y):
            print(f"[card-click] 卡片交互 @({x},{y})", flush=True)
            return True
        # ② 其它地方 → 收起卡片，点击照常落到 WPS 上
        if app.window.dismiss_card_unless_inside(x, y):
            print("[left-click] 收起提示卡", flush=True)
        return False

    hook = MouseHook(on_right_down=on_right_down, on_left_down=on_left_down,
                     on_scroll=engine.viewport_navigation)
    if hook.install():
        print("[info] 鼠标钩子已就绪：右键点框=显示/收起提示卡，左键点别处=收起")
    else:
        print(f"[warn] 鼠标钩子安装失败（err={hook.last_error}）：右键功能不可用")

    if args.qa_grab:
        def _grab() -> None:
            try:
                pix = app.window.grab()
                target = Path(args.qa_grab)
                if not target.is_absolute():
                    target = ROOT / target
                target.parent.mkdir(parents=True, exist_ok=True)
                pix.save(str(target))
                hits, status = engine.snapshot()
                print(f"[qa] 覆盖层渲染已导出：{target}（{pix.width()}x{pix.height()}，当前命中 {len(hits)} 条）", flush=True)
            except Exception as exc:
                print(f"[qa] 导出失败：{type(exc).__name__}: {exc}", flush=True)

        QTimer.singleShot(int(args.qa_grab_after * 1000), _grab)

    if args.once:
        deadline = time.time() + 90
        while engine.cycles < 1 and time.time() < deadline:
            time.sleep(0.5)
        engine.stop()
        hits, status = engine.snapshot()
        print(f"\n[once] 分析 {engine.cycles} 轮 | 命中 {len(hits)} 条 | 状态：{status}")
        for hit in hits:
            print(f"   - {hit.level:<6} {hit.risk_name:<20} {hit.rect} :: {hit.evidence[:60]}")
        return 0 if hits else 1

    if args.seconds > 0:
        QTimer.singleShot(int(args.seconds * 1000), app.quit)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    try:
        return app.run()
    finally:
        engine.stop()
        panel_wakeup.close()
        hook.uninstall()
        if control is not None:
            control.hotkeys.unregister()
        outputs = engine.outputs()
        if outputs:
            print("\n本次会话产生的修订产物：")
            for path in outputs:
                print(f"  · {path}")
            if args.open_output:
                print(f"[open] 打开修改后合同：{outputs[-1]}")
                rewrite_mod.open_path(outputs[-1])
        print(f"决策统计：{engine.decisions.stats()}")
        if stub_server is not None:
            stub_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
