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
import json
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
    taxonomy as taxonomy_mod,
    winapi,
)
from sentinel import analyze as analyze_mod  # noqa: E402
from sentinel.analyze import analyze  # noqa: E402
from sentinel.analyze import _resolve_overlaps  # noqa: E402
from sentinel.analyze import _to_hit  # noqa: E402,F401  （保持既有导入面）
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.overlay import Hit, OverlayApp  # noqa: E402
from sentinel.taxonomy import LEVEL_ORDER, systemic_assessment  # noqa: E402
from sentinel.vision import locate as locate_mod  # noqa: E402
from sentinel.vision import ocr as ocr_vision  # noqa: E402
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
        self.scan_budget_per_min = 8         # 每分钟最多扫 8 次
        self.cooldown_factor = 2.0           # 冷却 = 本次耗时 × 2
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
        self._applied_edits: dict[str, rewrite_mod.RevisionEdit] = {}   # decision_id -> 用于撤销/回退
        self._gate_cache: dict[tuple, bool] = {}     # (hwnd, 文档指纹) -> 已确认是合同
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
        # 文档模式的重新扫描门槛（固定 ROI 之后，属于兜底保险）
        self.doc_min_interval_ms = 2500.0   # 至少间隔 2.5 秒才允许再扫一次
        self.doc_same_threshold = 0.015     # "和上次分析差不多"更宽容，避免框线抖动触发整页重扫
        # 文档级筛选：整份合同只筛一次（等级/理由/修改建议都对 ContractMind 同一套规则库），
        # 屏幕上只负责把已有结论显示出来。
        self.docscan = docscan_mod.DocumentScanner(rule_set)
        self._drawn_recent: list[tuple[float, list[tuple[int, int, int, int]]]] = []
        self.skipped = 0
        self.tracker = roi_mod.ChangeTracker(
            change_threshold=settings.monitor.change_threshold,
            stable_ms=600.0,
            min_interval_ms=800.0,
        )
        self.min_interval_ms = self.tracker.min_interval_ms
        self.same_threshold = self.tracker.same_threshold
        self.anchors = anchor_mod.AnchorTracker()
        self.thread = threading.Thread(target=self._loop, name="sentinel-demo", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.running = False

    def snapshot(self) -> tuple[list[Hit], str]:
        with self.lock:
            return list(self.hits), self.status

    def _current_hits(self) -> list[Hit]:
        with self.lock:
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

    def _cycle(self) -> None:
        info = self._resolve_target()
        if info is None:
            return
        # 目标文档换了吗（换了窗口，或窗口标题变了 = 另存为/改名/切了另一份合同）？
        # 换成新文档就跳过冷却立刻扫一次——否则用户"打开一份合同"最多要等一整个冷却周期
        # （耗时 × 2，实测 5–10 秒）才看到框，观感就是"没反应"。
        target_now = (info.hwnd, info.title or "")
        self._doc_changed = target_now != self._last_target
        self._last_target = target_now
        if self._doc_changed:
            self._next_scan_allowed = 0.0
        # 后台评审结论到了：丢掉本地清单缓存，下一轮就用对方的结论去定位原文
        if self._remote_dirty:
            self._remote_dirty = False
            self.docscan._cache_key = ""
            self.docscan.last_remote_id = ""
            self._doc_mode_windows.clear()
            self.tracker._last_analyzed_signature = None
            print("[后台] 已切换为 ContractMind 评审结论，重新按原文定位", flush=True)
        if info is None or info.hwnd == self.overlay_hwnd:
            return
        if info.client_size[0] < 120 or info.client_size[1] < 120:
            return

        if not self.any_window and not self.settings.is_monitored(info.process) and not self.pin_title:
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
        blank_doc = (ref is not None) and not _norm_line(com_text)
        doc_text = com_text
        if not blank_doc and len(_norm_line(doc_text)) < 40:
            # PDF / 网页 / 图片没有 COM 全文，退化为"逐帧累积的屏幕文本"
            doc_text = self.screen_text_for(info.hwnd)
        doc_mode = (not blank_doc) and len(_norm_line(doc_text)) >= 40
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
            findings = self.docscan.findings_for(doc_text, title=title, path=doc_path, persist=persist)
            # 让"从库里取的"还是"这轮新识别的"一眼可见——这正是用户要的合同库体验
            src = self.docscan.last_source
            if src == "scan" and self.docscan.last_fingerprint != before and persist:
                lib_n = self.docscan.library.count()
                print(f"[库] 新识别并入库：{title or doc_path or '未命名'}｜"
                      f"结论 {len(findings)} 条｜库内共 {lib_n} 份", flush=True)
            elif src == "contractmind" and self.docscan.last_fingerprint != before:
                print(f"[后台] 采用 ContractMind 评审结论：{title or doc_path or '未命名'}｜"
                      f"{len(findings)} 条（按原文定位框选，说明取后台文字）", flush=True)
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
        else:
            # 刚换到一份新文档时**别**跟着鼠标取小窗：那一帧很可能扫不到正文（鼠标不在文字上），
            # 于是白花一次 OCR，再等一个冷却周期才出框——用户看到的就是"打开了没反应"。
            # 用"挂起"标记而不是只看本轮：本轮可能被空文档/节流吃掉，标记要留到真正扫描那一轮。
            wants_wide = self._pending_wide_roi or self.roi_center
            placement = roi_mod.compute_reading_roi(
                info,
                (-100000, -100000) if wants_wide else winapi.cursor_pos(),
                max_size=self.wide_roi if self._pending_wide_roi else self.max_roi,
                toolbar_band=toolbar,
            )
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
            follow_note = f" · {mode}"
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
        # （每次 1.5–4.5 秒）拖到 WPS 点不动。这里加三道闸：
        #   ① 每分钟扫描次数封顶（默认 8 次）；
        #   ② 每扫一次按耗时冷却（冷却 = 耗时 × 2），把占空比压到 ~1/3 核以下；
        #   ③ 整机已经 > 85% 忙时这一轮直接跳过，不去和用户的程序抢 CPU。
        now_mono = time.monotonic()
        self._scan_times = [t for t in self._scan_times if now_mono - t <= 60.0]
        if len(self._scan_times) >= self.scan_budget_per_min:
            self.skipped += 1
            self._set_status(f"{info.process} · 本分钟扫描已达上限（{self.scan_budget_per_min} 次），稍后再扫")
            return
        if now_mono < self._next_scan_allowed:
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
                self.skipped += 1
                self._set_status(f"{info.process} · 机器繁忙（{load:.0%}），暂缓扫描")
                print(f"[throttle] 别人占用 {load:.0%} ≥ {self.max_cpu_load:.0%}"
                      f"（连续 {self._busy_streak} 次），这一轮不扫", flush=True)
                return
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

        ocr_result = ocr_vision.recognize(frame, min_confidence=self.settings.analysis.ocr_min_confidence)
        # 到这里"这一轮真的扫了"——把"换文档要用大窗"的挂起标记消费掉。
        # 只在检测到变化的那一轮设标记是不够的：那一轮可能被空文档/节流吃掉，
        # 结果下一次真正扫描又退回鼠标小窗（实测日志里换文档后第一帧仍是 ROI cursor）。
        self._pending_wide_roi = False

        # 防自污染兜底：万一卡片位置没被抹干净，把它读出来的那几行直接丢掉。
        # 注意：**不能**再按"我们自己框的整块矩形"去丢 OCR 行——文档模式下我们是靠这些行
        # 来定位已知条款的，把框内那几行丢掉等于把要显示的条款也丢了（实测命中数在 0/3/5/6/7 之间跳）。
        own = [line for line in ocr_result.lines if _looks_like_own_label(getattr(line, "text", ""))]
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
        else:
            gate_text = ref.text if (ref and ref.text) else ocr_result.text
            gate_result = gate_mod.evaluate(info.title, gate_text)
            if gate_result.is_contract:
                self._gate_cache[doc_key] = True
        if not gate_result.is_contract:
            self.tracker.mark_analyzed(state)
            self._set_hits([])
            self._set_status(f"{info.process} · 非合同内容")
            print(f"[skip] {info.process:<12} | 非合同内容：{gate_result.reason}", flush=True)
            return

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
                print(f"[无风险] {doc_title_now or doc_path_now or '未命名'}：逐条筛过，"
                      f"未发现可标的问题条款（已入库）｜{src_note}", flush=True)
        if self.auto_archive_hook is not None and doc_path_now:
            try:
                self.auto_archive_hook(doc_path_now, doc_title_now, self.docscan.last_fingerprint)
            except Exception as exc:
                print(f"[归档] 自动归档钩子异常（不影响标注）：{type(exc).__name__}: {exc}", flush=True)
        elif self.auto_archive_hook is not None and doc_mode and doc_title_now:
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

        self.tracker.mark_analyzed(state)
        self.cycles += 1
        # 记账：这一轮扫了多久 → 冷却 = 耗时 × 2，并计入"本分钟扫描次数"
        scan_seconds = max(0.2, (getattr(ocr_result, "elapsed_ms", 0.0) or 0.0) / 1000.0)
        self._scan_times.append(time.monotonic())
        self._next_scan_allowed = time.monotonic() + scan_seconds * self.cooldown_factor * self._cooldown_scale
        self._accumulate_screen_text(info.hwnd, ocr_result)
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
            print(f"      · {hit.level:<6} {hit.risk_name:<18} {hit.rect} :: {hit.evidence[:46]}", flush=True)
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

    def _locate_findings(self, findings, ocr, frame) -> list[Hit]:
        """把"文档级结论清单"投影到当前画面：找得到就画框，找不到就不画。

        这是本轮架构调整的核心——屏幕侧只负责**显示**已有结论，
        不再从画面里"重新发现风险"，所以缩放/翻页/滚动都不会改变清单本身。
        """
        hits: list[Hit] = []
        for f in findings:
            regions = locate_mod.find_evidence_regions(f.evidence, ocr, frame)
            if not regions:
                continue
            best = regions[0]
            hits.append(Hit(
                hit_id=f.finding_id,
                rect=tuple(best.rect),
                level=f.level,
                risk_type=f.risk_type,
                risk_name=f.risk_name,
                evidence=f.evidence,
                reason=f.reason,
                suggestion=f.suggestion,
                suggested_clause="",
                confidence=round(0.5 + 0.5 * float(getattr(best, "score", 1.0)), 3),
                source=f.source,
                marks=[],
                reference_name=getattr(f, "reference_name", ""),
                reference_text=getattr(f, "reference_text", ""),
                reference_code=getattr(f, "reference_code", ""),
            ))
        return hits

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
            self.hits = hits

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
        """接受 / 拒绝 / 撤销 的完整闭环（FR-08 + FR-09）。"""
        hit = next((h for h in self._current_hits() if h.hit_id == hit_id), None)
        if hit is None:
            return "未找到该命中（可能已随画面刷新）"
        info = winapi.foreground_info()
        ref = self.resolver.resolve(info) if info is not None else None
        doc_hash = ref.text_hash if ref else ""

        if action == "reject":
            d = self.decisions.record(hit_id, "reject", doc_hash=doc_hash,
                                      risk_type=hit.risk_type, risk_name=hit.risk_name)
            hit.decision = "reject"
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
            return f"撤销 {d.id}：{msg}"

        edit = rewrite_mod.RevisionEdit(
            original_text=hit.evidence,
            new_text=hit.suggested_clause or hit.suggestion or "",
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
            return self.rewriter.apply([edit])
        if path and path.exists() and suffix == ".pdf":
            return rewrite_mod.pdf_to_revision(path, [edit])
        text = (ref.text if ref and ref.text else "") or self.screen_text_for(info.hwnd if info else 0)
        name = (ref.name if ref and ref.name else "屏幕采集合同").rsplit(".", 1)[0]
        return rewrite_mod.generate_from_screen(text, [edit], name=name)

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
                        help="QA：覆盖每分钟扫描上限（0=用默认 8）")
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
        print("[fatal] 已经有一个 ContractSentinel 组件在运行。")
        print("        两个实例会各画一套标注、各自跟随，屏幕上看起来就是「标注自己在乱跳」。")
        print("        请先退出正在运行的那个（悬浮图标 → 退出组件），或加 --allow-multi 强制再开一个。")
        return 3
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
        """提前加载 OCR 模型：否则第一次分析要多等 3–10 秒（本机实测）。"""
        try:
            frame = capture.capture_rect(0, 0, 320, 200)
            start = time.perf_counter()
            ocr_vision.recognize(frame)
            print(f"[info] OCR 引擎预热完成（{time.perf_counter() - start:.1f}s）", flush=True)
        except Exception as exc:
            print(f"[warn] OCR 预热失败：{exc}", flush=True)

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
        # 覆盖层识别到文档时回调它：开关打开才真的上传，同一份只归档一次。
        # 注意必须挂在 **engine** 上——`_cycle` 是 DemoEngine 的方法，挂在 `app`（OverlayApp）
        # 上等于没挂：自动归档从来没被调用过，用户看到的就是"明明开了开关却没归档"。
        engine.auto_archive_hook = control.maybe_auto_archive
        app.auto_archive_hook = control.maybe_auto_archive      # 兼容：两处都留一份引用
        # 后台评审结论就绪 → 通知覆盖层改用对方的结论框原文
        control.on_remote_ready = engine.remote_updated
        control.show()
        engine.ignore_hwnds.add(int(control.icon.winId()))
        print("[info] 悬浮图标已就位（可拖动；单击打开设置面板）")
        print(f"[info] 临时隐藏快捷键：{control.hotkeys.current or '（未设置）'}"
              f" | 注册成功={control.hotkeys.registered}")
        print("[info] 窗口位置/大小完全由你决定：文档窗口只要还有一部分露在屏幕上就会继续标注")

    expanded_once = [False]

    def sync() -> None:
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
                    "card_hit_id": w.card_hit_id(),
                    "card_rect": (list(w.card_rect_physical()) if w.card_rect_physical() else None),
                    "click_through": bool(w._click_through),
                    "enabled": bool(w.enabled),
                    "hits": [
                        {"hit_id": h.hit_id, "rect": list(h.rect), "level": h.level,
                         "risk_name": h.risk_name, "expanded": bool(h.expanded),
                         "decision": h.decision}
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
        message = engine.handle_decision(hit_id, action)
        label = {"accept": "接受并修订", "reject": "拒绝", "undo": "撤销"}.get(action, action)
        print(f"[decision] {label} {hit_id} → {message}", flush=True)
        app.window.set_hits(engine._current_hits())
        app.window.set_status(message[:80])

    app.window.decision_made.connect(on_decision)
    timer = QTimer()
    timer.timeout.connect(sync)
    timer.start(timer_interval_ms)

    # 全局鼠标钩子：右击框 → 打开/切换提示卡；左键点别处 → 收起提示卡。
    # 覆盖层平时是鼠标穿透的（不挡你在 WPS 里操作），所以只能靠这个低级钩子拿到右击。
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
        # ① 点在卡片上 → 我们自己处理（展开/收起/接受/拒绝），并吞掉这次点击
        if app.window.handle_card_click(x, y):
            print(f"[card-click] 卡片交互 @({x},{y})", flush=True)
            return True
        # ② 其它地方 → 收起卡片，点击照常落到 WPS 上
        if app.window.dismiss_card_unless_inside(x, y):
            print("[left-click] 收起提示卡", flush=True)
        return False

    hook = MouseHook(on_right_down=on_right_down, on_left_down=on_left_down)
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
