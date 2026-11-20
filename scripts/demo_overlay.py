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
import os
import json
import signal
import sys
import ctypes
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
        self._buf = ""  # 2026-11-12：不完整行缓冲（时间戳用）

    def write(self, data):
        if not data:
            return 0
        # 2026-11-12 验收修复：每条完整日志行前缀 [HH:MM:SS]——与录屏对照时不再靠
        # “第 N 条 perf 行”当尺子猜时间（昨晚 44 秒视频对日志全靠 perf 节拍反推）。
        self._buf += data
        out = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line:
                out.append(f"[{time.strftime('%H:%M:%S')}] {line}\n")
            else:
                out.append("\n")
        if out:
            payload = "".join(out)
            try:
                self._stream.write(payload)
            except Exception:
                pass
            try:
                self._file.write(payload)
                self._file.flush()
            except Exception:
                pass
        return len(data)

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
        # 由 main() 挂上 ControlCenter.agent_feed_hook：本轮 findings 喂给 agent（docs/18）
        self.agent_feed = None
        # 后台评审结论就绪时置位：下一轮清掉缓存、改用对方的结论重新定位框选
        self._remote_dirty = False
        self.resolver = doc_mod.DocumentResolver()
        self.decisions = decisions_mod.DecisionStore()
        self.rewriter = rewrite_mod.WordComRewriter()
        self._screen_text: dict[int, list[str]] = {}   # hwnd -> 累计识别到的文本行（网页/图片场景生成整份修订稿用）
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

        self.lock = threading.RLock()  # 2026-11-12：_cycle 移到独立线程后，HF 翻译与重锚可能嵌套加锁
        self.hits: list[Hit] = []
        self.status = "监控中"
        self.last_reason = ""
        self.running = True
        self.cycles = 0
        self.changes_detected = 0
        self.big_change_distance = 0.03     # 与"上次分析过的画面"差这么多 → 旧框位置要重新确认
        self.wide_change_distance = 0.05    # 差这么多 + 平移说不清 → 缩放/翻页，改用整页分析
        # 2026-11-20 01:48：OCR 耗时 ∝ 像素数。整页重分析从 1600x1200 收到 1280x960
        # （像素 -36% → 识别时间约 -35%），代价是页面边缘 160px 内的条款可能要滚动才标。
        # 2026-11-20 03:25：OCR 耗时 ∝ 像素。1280x960 → 1040x780（像素 -34%），
        # 目标：滚动/缩放停手后 2.5~3.5 秒内完成重定位（用户要求 5 秒内）。
        # 2026-11-20 03:40：定位速度优先。1040x780 → 820x620（像素 -37%），
        # 实测 OCR 1.5~3s → 预计 0.8~1.6s。代价：页面边缘约 110px 内的条款需滚动后才会标。
        # 2026-11-20 03:25：820x620 太小，命中掉到 1~2 条（演示不可接受）。
        # 取 1100x840：命中恢复 9~12 条，OCR 约 1.5~2.5 秒。
        self.wide_roi = (1100, 840)         # 缩放/翻页后这一轮用"整个可见页面"重新分析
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
            grid=(64, 36),            # 2026-11-12 晚：32×18 太粗，1% 缩放（约 10px 位移）分不出来
                                     # → 框不重锚、越漂越远（用户看到的"错位"）；64×36 能抓住
        )
        self.min_interval_ms = self.tracker.min_interval_ms
        self.same_threshold = self.tracker.same_threshold
        self.anchors = anchor_mod.AnchorTracker()
        # ── 高频文档滚动跟随（~16ms，见 _track_scroll）──────────────────────
        # 窗口没动但文档在滚：低频 _cycle 400ms 才 reproject 一次，框会"一卡一卡"。
        # 这里每 tick 采阅读区中央一小块（抹掉自己的框线），行均值剖面互相关估帧间
        # 垂直位移，把框刚性平移过去；低频 reproject 通过 pre_shift 知道已平移量，
        # 只补剩余 + 逐条精配纠偏，不会二次平移。
        self._hf_prev_profile = None      # 上一 tick 小区域的行剖面
        self._hf_prev_region = None       # 上一 tick 小区域的屏幕矩形（区域变了→重置基线）
        self._hf_pre_dy = 0.0            # 自上次全量分析以来已平移的垂直位移（px，供 reproject 扣除）
        self._hf_pre_dx = 0.0            # 2026-11-12：水平分量（_hf_translate 累积）
        self._hf_prev_col = None         # 2026-11-12：列剖面基线（水平轴跟踪）
        self._hf_frac_x = 0.0            # 2026-11-12：水平亚像素累加器
        self._hf_drift_accum_x = 0.0     # 2026-11-12：水平累积漂移
        self._win_tween: list[tuple[float, float]] = []  # 2026-11-12：大跳变缓动队列（跨屏拖窗）
        self._hf_rows = 256              # 剖面行数：560px/256≈2.2px/行，量化够细
        self._hf_max_steps = 96          # 单 tick 最大跟随 ±96 行（≈±211px）：2026-11-12 验收反馈——
                                         # 快速甩动滚动单 tick 常超 105px，窗口加大防止框"冻结"
        # 2026-11-20 01:30：0.55 → 0.35。实测 [hf] 快速跟随 30 分钟只触发几次，
        # 说明多数滚动 tick 的相关分在 0.35~0.55 之间被拒 → 框不动。宁可跟得糙一点，
        # 也不能不动（残差由 OCR 重锚/OFFSET 修正）。
        # 2026-11-20 02:10：dxcam 采到下滚动时 score 只有 0.46~0.55，卡在阈值上被丢 →
        # 降到 0.30（宁跟勿停，残差由 OCR/偏置修正兜底）。
        # 2026-11-20 02:18：0.30 太松 → 低分帧（0.33/0.53）被采纳成 -374px 的假位移，
        # 用户看到"乱跳"。收到 0.55：宁可跟得慢一点，也不能跳。
        # 2026-11-20 03:35：UIA 滚动探测的状态位必须**先定义**——
        # 之前首次访问就抛 AttributeError，把整个 UIA 循环清空（每读一次崩一次）。
        self._uia_scrolling = False
        # 2026-11-20 03:52：给一个**初始比例**，否则"先有鸡先有蛋"——
        # 实时平移要比例、比例要靠重定位后的框位移学习、而框不动就没得学。
        # 由实测标定：一格滚轮 ≈ 1082 个单位 ≈ 116px → 0.107 px/单位。
        # 学习逻辑会在此基础上逐步修正（每次重定位后）。
        # 2026-11-20 08:05：标定修正——真比例 = scale/20 ≈ 0.1005（100% 时）。
        # 旧值 0.115 偏大 15%，学习又漂到 0.149+ → 框冲过头（用户"对不齐/跟不上"）。
        # 2026-11-20 08:10：实测修正——同一行文字位移 ÷ 滚动条变化 = 0.0959（100% 时）。
        # 之前 0.1005 大 4.8% → 滚 3 格累积 ~17px 偏移（实测 8~29px）。
        self._uia_unit = 0.0959
        self._uia_vel = 0.0      # 滚动条速度 EMA，用于"提前量"外推
        self._uia_ref = None
        self._uia_pat = None
        self._uia_el = None
        self._hf_min_score = 0.55        # 2026-11-20 01:48：0.35 太松（框数量暴涨）→ 取中间值 0.45
        # 2026-11-12：采信阈值 0.80→0.55——快速滚动时相关分下降但方向仍可信，
                                         # 宁可先跟着动一点、由低频 re-anchor 纠偏，也不原地冻结
        self._clip_rect: tuple[int, int, int, int] | None = None  # 2026-11-12：文档可视区裁剪（物理像素）
        self._hf_base_time = 0.0         # 基线建立时刻（低分保持基线时从这里计时）
        self._hf_frac = 0.0             # 亚像素累加：还没到 0.5px 的位移小数部分
        # 2026-11-19：滚轮驱动的即时翻滚（见 _on_mouse_wheel / _track_scroll）
        self._wheel_delta_acc = 0        # 钩子线程累加的滚轮增量（±120/格）
        self._wheel_notches = 0.0        # 同上的"格数"（学习每格像素数用）
        self._wheel_t = 0.0              # 最近一次滚轮时刻
        self._notch_px = 0.0             # 学到的「一格滚轮 ≈ 多少像素」（0=未知，全局兜底）
        self._notch_map = {}             # 按行距分桶的「一格像素数」：{桶: px}
        self._hf_pred_pending = 0.0      # 已预测平移、但还没从后续测量里扣除的像素
        # 多探针防遮盖：中央区域被别的窗口挡住时剖面相关崩溃（score<0.8）、框会冻结；
        # 那时切到左/右/底部条带候选里还能用的一个继续跟（center 排在最前，
        # 不再被挡时会自然接管回来）。
        self._hf_probe = "center"       # 当前激活探针：center/left/right/bottom
        self._hf_low_streak = 0         # 当前探针连续低分 tick 数
        self._hf_lost_lock = False      # 2026-11-12：HF 丢锁（大跳跃/换页）→ 强制 OCR 重锚
        # 2026-11-12 延迟重构：GDI 抓帧（固定开销 ~16ms）移出 HF 线程。
        #   * 探针采集线程（~16ms 节拍）：抓探针区 + 每 6 圈抓遮挡检测区，存最新帧；
        #   * HF 循环只消费最新帧（剖面+相关 ~3ms）→ 60Hz 节拍不再被屏幕读取拖垮；
        #   * _cycle（400ms 低频分析）跑在独立线程 → 85-117ms 的分析尖峰不再打断跟随。
        self._cycle_busy = False
        self._probe_cap = None          # (frame, region, ts) 最新探针帧
        self._occ_cap = None            # (frame, region, ts) 最新遮挡检测帧
        self._probe_cap_lock = threading.Lock()
        self._probe_cap_running = False
        self._probe_cap_thread = None
        self._occ_last_prof = None      # 2026-11-12：上一帧 occ 剖面（隐藏期稳定性判断用）
        self._occ_last_region = None
        self._occ_stable_t = None
        self._hf_idle_profile = None    # 2026-11-12：0 命中时的内容级基线（丢锁检测用）
        self._hf_idle_region = None
        self._hf_idle_low_streak = 0
        # ── 2026-11-12 漂移自愈（验收实测：静止时框缓慢下沉、最终被裁剪区裁掉而消失）──
        # 假微位移（探针区内光标闪烁/鼠标抖动）会被高频跟随采纳并累积，低频层在内容不变时
        # 不纠偏 → 框逐渐偏离文字。两道防线：
        # ① _track_scroll：微位移（|dy|<2px）需更高置信（≥0.85）+ 0.2px 亚像素死区；
        # ② no-analyze 闸：内容与上次分析相同但累积漂移 >30px → 恢复到 OCR 位置并弃基线。
        self._hf_drift_accum = 0.0             # 上次 OCR 以来高频跟随的累积位移（px）
        self._last_ocr_hits: list[Hit] = []    # 最近一次 OCR 完成时的命中位置（自愈基准）
        # ── 2026-11-12：最小化/遮挡自动隐藏（验收反馈"特别是遮盖，不能实时反应过来"）──
        # 窗口被最小化或被别的窗口盖住时，框自动隐藏（不再浮在遮挡物上面）；
        # 窗口回来（还原/露出）时框自动恢复，并强制重新分析一次。
        self._was_iconic = False
        self._hidden = False
        self._hidden_hits: list[Hit] = []
        self._hidden_clip = None        # 2026-11-12：隐藏前暂存的裁剪区（恢复时还原，否则遮挡检测停摆）
        self._occ_state = "visible"     # visible / hidden
        self._occ_pending: str | None = None
        self._occ_pending_t = 0.0
        self._occ_tick = 0
        self._occ_baseline_prof = None   # 裁剪区行剖面基线（上次分析时采，像素级遮挡检测用）
        self._occ_baseline_region = None
        # ── 异步 OCR：识别（1.5–9 s）放 worker 线程，主循环的高频跟随不再被它阻塞 ──
        self._ocr_job = None            # dict: frame/placement/info/self_rects/state/result/error/done/gen
        self._ocr_gen = 0               # 代数：新 OCR 顶掉旧的（F9 强制重扫）
        self._ocr_align = False         # 应用 OCR 结果后要"对齐到当前帧"（补偿 OCR 期间的窗口移动/滚动）
        # ── 改写之后必须"重新定位"：用户在文档里接受/替换了条款，原文变了，
        #    旧框的位置（甚至条数）就不再成立。置一个脏标志，_cycle 在自己的线程里清缓存、
        #    丢掉锚点，并**把这份文档继续绑在同一个合同号上**重新按新原文定位（见 _force_rescan_after_edit）。
        self._edit_dirty = False
        self._edit_reason = ""
        self._forced_contract: tuple[int, int, str] | None = None   # (hwnd, contract_id, 文档路径)
        self._manual_rescan = ""                                     # 快捷键要求"立刻重新框选"
        self._force_next_analyze = False                             # 手动刷新时强行放行本轮扫描
        self._cover_since = 0.0                                      # 2026-11-19：遮挡判定去抖起点（见 _resolve_target）
        self._skip_ocr_this_cycle = False                            # 2026-11-19：刚性平移/编辑场景跳过冗余 OCR
        self._rescan_prev_hits: list = []                            # 手动刷新前的框（这一帧没定位到时还回去）
        # AI 按修改方向写好的条款：按"哪一条风险"缓存，画面刷新/重新定位后仍然可选（不丢用户等来的结果）
        self._ai_variants: dict[str, list[str]] = {}
        self.MAX_AI_CLAUSES = 3
        # 已经"接受/拒绝"过的结论：重新定位会换出新的 Hit 对象，靠 hit_id 把决策状态带过去，
        # 否则用户改完文档，卡片上的「已接受 · 撤销」会凭空消失（撤销窗口就废了）。
        self._hit_decisions: dict[str, str] = {}
        self.thread = threading.Thread(target=self._loop, name="sentinel-demo", daemon=True)

    def start(self) -> None:
        self._probe_cap_running = True
        self._probe_cap_thread = threading.Thread(
            target=self._probe_cap_loop, name="sentinel-probe-cap", daemon=True)
        self._probe_cap_thread.start()
        self.thread.start()

    def stop(self) -> None:
        self.running = False
        self._probe_cap_running = False

    def snapshot(self) -> tuple[list[Hit], str]:
        with self.lock:
            return list(self.hits), self.status

    def take_pending_child_attach(self) -> int:
        """2026-11-15：取走把覆盖层挂成目标窗口子窗口的待办（0=没有）。
        由 GUI 线程的 sync() 调用——SetParent 必须在 GUI 线程执行。"""
        with self.lock:
            h = int(getattr(self, "_pending_child_attach", 0) or 0)
            if h:
                self._pending_child_attach = 0
            return h

    def _current_hits(self) -> list[Hit]:
        with self.lock:
            return list(self.hits)

    def clip_rect(self) -> tuple[int, int, int, int] | None:
        """2026-11-12：文档可视区（物理像素）。overlay 用它裁框——滚出边框即隐藏，和文字同一位置。

        2026-11-12 修复：隐藏期间返回暂存的裁剪区——否则被遮挡隐藏后，遮挡检测器
        拿不到裁剪区、永远判不出"露出"，框就再也不回来（实测死锁）。

        2026-11-12 修复：读取时与窗口实际边框求交——窗口被拖拽/缩放后，存储的裁剪区
        （上次分析时按 OCR 行算的）可能伸出窗口外；像素遮挡检测器若采到窗口外的桌面
        壁纸会误判"被遮挡"，框在用户动窗口的瞬间消失且不回来（实测：高度 1050→600
        后 [occ] 被遮挡 → gated-hidden 卡死）。求交是纯读运算（不改存储值），下一次
        分析按新的 OCR 行重算裁剪区后自然收敛。
        """
        with self.lock:
            rect = self._clip_rect if self._clip_rect is not None else self._hidden_clip
            hwnd = self._last_target[0] if self._last_target else 0
        if rect is None or not hwnd:
            return rect
        try:
            if self.child_mode:
                # 2026-11-15 子窗口模式：裁剪区是客户区坐标 → 与客户区边界 (0,0,w,h) 求交
                # （旧代码与屏幕空间 frame 边界求交 → 交集退化 → 裁剪区永不被裁）
                _o, (cw, ch) = winapi.client_rect_screen(hwnd)
                fx0, fy0, fx1, fy1 = 0, 0, cw, ch
            else:
                fx0, fy0, fx1, fy1 = winapi.frame_bounds(hwnd)
        except Exception:
            return rect
        x0, y0, x1, y1 = rect
        nx0, ny0 = max(x0, fx0 - 4), max(y0, fy0 - 4)
        nx1, ny1 = min(x1, fx1 + 4), min(y1, fy1 + 4)
        if nx1 - nx0 < 50 or ny1 - ny0 < 50:
            return rect  # 退化（窗口极小/最小化中）→ 保持原样，避免病态裁剪
        return (nx0, ny0, nx1, ny1)

    # ------------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        last_cycle = 0.0
        _perf_ticks: list[float] = []
        _perf_last_rep = 0.0
        while self.running:
            started = time.perf_counter()
            _t_win = _t_scr = _t_cyc = _t_occ = 0.0
            # 高频窗口位移跟随（~16ms）：只查窗口客户区原点、按 delta 平移框，不抓帧不做 NCC。
            # 这是修"一卡一卡"的关键：窗口在动时框每 ~16ms 就跟一次，不再等 400ms。
            try:
                _ta = time.perf_counter()
                win_dx, win_dy = self._track_window()
                _tb = time.perf_counter()
                # 高频文档滚动跟随（~16ms）：窗口没动但文档在滚 → 小区域剖面互相关估垂直位移
                self._track_scroll(window_moved=(win_dx != 0 or win_dy != 0))
                _t_win = (_tb - _ta) * 1000.0
                _t_scr = (time.perf_counter() - _tb) * 1000.0
            except Exception as exc:
                # 高频路径出错不能杀死线程：重置基线，下一 tick 重来（限流打印）
                self._hf_prev_profile = None
                self._hf_prev_region = None
                self._hf_base_time = 0.0
                self._hf_low_streak = 0
                self._hf_err_n = getattr(self, "_hf_err_n", 0) + 1
                if self._hf_err_n <= 3 or self._hf_err_n % 100 == 0:
                    print(f"[hf] {type(exc).__name__}: {exc}", flush=True)
            # 2026-11-13：对齐遥测（60Hz 同帧静态偏移；--telemetry 开启）
            if getattr(self, "telemetry_on", False):
                try:
                    self._telemetry_tick(
                        locals().get("win_dx", 0), locals().get("win_dy", 0))
                except Exception as _tel_exc:
                    # 2026-11-13 凌晨调试：遥测静默死亡的元凶显形（限流 5s 一条）
                    _n = getattr(self, "_tel_dbg_n", 0) + 1
                    self._tel_dbg_n = _n
                    if _n <= 3 or _n % 300 == 0:
                        import traceback as _tb
                        print(f"[tel-dbg] {_tel_exc!r}", flush=True)
                        print(_tb.format_exc(limit=5), flush=True)
            # 2026-11-15 v34：静止自校正（消费遥测最新对齐；静止≥2s 且 |off|≥8px 才动手）
            try:
                self._geom_watch()
                # 2026-11-20 04:10：**只保留一个纠偏来源**。
                # 用户反馈"先对了一下又乱跳"= 多个校正器依次作用于同一批框
                # （static-nudge → gy-fix → snap → ncc-refine），互相推翻。
                # 现在精度只由「OCR 后的一次逐框精配」负责，其余全部停用。
                self._box_size_guard()
            except Exception:
                pass
            # 低频文档分析（poll_interval_ms，默认 400ms）：抓帧 + NCC 滚动 + 逐条精配 + 规则分析。
            # 每轮重新读取间隔：这样在设置面板里改轮询频率会立刻生效。
            interval = max(0.15, self.settings.monitor.poll_interval_ms / 1000.0)
            if started - last_cycle >= interval:
                last_cycle = started
                # 2026-11-12：隐藏期间跳过分析（避免把框重新锚到遮挡物的内容上）；
                # _force_next_analyze（_show_hits/手动刷新会置位）放行本轮。
                if self._hidden and not self._force_next_analyze:
                    self._cycdbg("gated-hidden")
                elif not self._cycle_busy:
                    # 2026-11-12：_cycle 跑在独立线程——HF 节拍不再等低频分析
                    # （原来同线程同步跑，每 400ms 卡 85-117ms，用户感知"不跟手/卡住"）。
                    self._cycle_busy = True
                    threading.Thread(
                        target=self._cycle_worker, name="sentinel-cycle", daemon=True).start()
            # 2026-11-12：遮挡检测每 ~100ms 一次（z 序覆盖率；盖住藏框、露出恢复）
            self._occ_tick += 1
            if self._occ_tick % 6 == 0:
                try:
                    _to = time.perf_counter()
                    self._track_occlusion()
                    _t_occ = (time.perf_counter() - _to) * 1000.0
                except Exception:
                    pass
            # 2026-11-12 延迟研究：每 tick 总耗时 + 5s 汇总（avg/max），定位"卡住"的尖峰
            _tick_ms = (time.perf_counter() - started) * 1000.0
            _perf_ticks.append(_tick_ms)
            if len(_perf_ticks) > 400:
                del _perf_ticks[:200]
            _now_m = time.monotonic()
            if _now_m - _perf_last_rep >= 5.0 and _perf_ticks:
                _perf_last_rep = _now_m
                _mx = max(_perf_ticks)
                _av = sum(_perf_ticks) / len(_perf_ticks)
                _extra = ""
                _pp = getattr(self, "_hf_prof_stats", None)
                _ss = getattr(self, "_hf_scroll_stats", None)
                if _pp and _pp[3]:
                    _extra += f" prof[copy={_pp[0]/_pp[3]:.1f} fill={_pp[1]/_pp[3]:.1f} mean={_pp[2]/_pp[3]:.1f} n={_pp[3]}"
                    _pp[0] = _pp[1] = _pp[2] = 0.0; _pp[3] = 0
                if _ss and _ss[3]:
                    _extra += f" scr[lock={_ss[0]/_ss[3]:.1f} prof={_ss[1]/_ss[3]:.1f} corr={_ss[2]/_ss[3]:.1f} n={_ss[3]}"
                    _ss[0] = _ss[1] = _ss[2] = 0.0; _ss[3] = 0
                print(f"[perf] tick avg={_av:.1f}ms max={_mx:.1f}ms n={len(_perf_ticks)} "
                      f"win={_t_win:.0f} scr={_t_scr:.0f} cyc={_t_cyc:.0f} occ={_t_occ:.0f}{_extra}", flush=True)
                _perf_ticks.clear()
            # 睡到下一个 ~16ms 节拍（60fps 高频跟随；_track_window 很便宜，不阻塞）
            time.sleep(max(0.005, 0.016 - (time.perf_counter() - started)))

    def _cycle_worker(self) -> None:
        """2026-11-12：低频分析（400ms 节拍）的独立线程包装。"""
        try:
            self._cycle()
        except Exception as exc:
            self._set_status(f"异常：{type(exc).__name__}")
            print(f"[warn] {type(exc).__name__}: {exc}\n{traceback.format_exc()}", flush=True)
        finally:
            self._cycle_busy = False

    def _hf_probe_region_now(self):
        """当前探针区域（屏幕坐标）；无目标/最小化返回 None。探针采集线程与 HF 共用。"""
        hwnd = self._last_target[0] if self._last_target else 0
        if not hwnd:
            return None
        info = winapi.window_info(hwnd)
        if info is None or info.iconic:
            return None
        cx, cy = info.client_origin
        cw, ch = info.client_size
        if cw <= 0 or ch <= 0:
            return None
        toolbar = roi_mod.toolbar_band_px(
            info,
            self.settings.monitor.toolbar_band_ratio,
            self.settings.monitor.toolbar_band_max_px,
            self.settings.monitor.toolbar_band_min_px,
        )
        # 2026-11-20 01:52：**固定用中心探针**。实测 [hf-dbg] 里 dy 恒为 ±0.1~0.2px，
        # 而文档明明在滚动 —— 说明探针被切到了空的候选带（left/bottom），那里没有文字可测。
        # 中心带覆盖正文，永远有文字；被遮挡时分数会掉（低分路径会兜底重置基线），
        # 但不会再出现"分数 1.00、位移 0"的假静止。
        return self._hf_probe_region(cx, cy, cw, ch, toolbar, "center")

    def _grab_region_dxcam(self, region):
        """2026-11-20 02:50：**子进程 DXGI 采集**（dxcam 在主进程内必失败，见文件头注释）。

        子进程 sentinel/dxgrab.py 以 60fps 抓帧写共享内存；这里只做零拷贝读取。
        首次调用时启子进程，区域变化/子进程死亡则重启。
        """
        import subprocess as _sp, struct as _st, sys as _sys
        from multiprocessing import shared_memory as _shm_mod
        reg = tuple(int(v) for v in region)
        _dbg = getattr(self, "_dxp_dbg", 0)
        if _dbg < 4:
            self._dxp_dbg = _dbg + 1
            print(f"[dxproc-dbg] 进入 region={reg} need_check", flush=True)
        need = (getattr(self, "_dxp_region", None) != reg
                or getattr(self, "_dxp_proc", None) is None
                or getattr(self, "_dxp_proc").poll() is not None
                or getattr(self, "_dxp_shm", None) is None)
        if need:
            try:
                self._dxp_close()
            except Exception:
                pass
            try:
                w = reg[2] - reg[0]; h = reg[3] - reg[1]
                if w <= 0 or h <= 0:
                    return None
                name = f"csprobe_{os.getpid()}_{int(time.monotonic()*1000)%100000}"
                root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                script = os.path.join(root, "sentinel", "dxgrab.py")
                proc = _sp.Popen([_sys.executable, "-X", "utf8", script,
                                  "--shm", name, "--x", str(reg[0]), "--y", str(reg[1]),
                                  "--w", str(w), "--h", str(h)],
                                 stdout=_sp.DEVNULL, stderr=_sp.PIPE,
                                 creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
                shm = None
                for _i in range(60):      # 最多等 3 秒让子进程创建共享内存
                    time.sleep(0.05)
                    if proc.poll() is not None:
                        break
                    try:
                        shm = _shm_mod.SharedMemory(name=name)
                        break
                    except FileNotFoundError:
                        continue
                if shm is None:
                    try:
                        err = proc.stderr.read().decode("utf-8", "replace")[:200] if proc.stderr else ""
                    except Exception:
                        err = ""
                    print(f"[dxproc] 子进程启动失败: {err}", flush=True)
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return None
                self._dxp_proc = proc
                self._dxp_shm = shm
                self._dxp_region = reg
                self._dxp_seq = 0
                print(f"[dxproc] GPU 采集子进程已启动 {w}x{h} @ {reg}", flush=True)
            except Exception as _e:
                print(f"[dxproc] 失败 {type(_e).__name__}: {_e}", flush=True)
                return None
        try:
            buf = self._dxp_shm.buf
            seq, ts, w, h = _st.unpack("<QdII", bytes(buf[0:24]))
            if seq == 0 or seq == getattr(self, "_dxp_seq", 0):
                return None
            self._dxp_seq = seq
            data = bytes(buf[24:24 + w * h * 4])
            return capture.Frame(data, w, h, reg, 0.0)
        except Exception:
            return None

    def _dxp_close(self):
        try:
            if getattr(self, "_dxp_proc", None) is not None:
                self._dxp_proc.kill()
        except Exception:
            pass
        try:
            if getattr(self, "_dxp_shm", None) is not None:
                self._dxp_shm.close()
                self._dxp_shm.unlink()
        except Exception:
            pass
        self._dxp_proc = None
        self._dxp_shm = None

    def _grab_region_dxcam_old(self, region):
        """旧实现（保留参考）。2026-11-20 02:12：DXGI(GPU) 采集。实测 WPS 是 GPU 合成窗口，GDI 抓屏拿到过期帧
        （用户手滚时 dy 恒 0）；dxcam 走 Desktop Duplication 能测到 ±116px 真实位移。"""
        try:
            import dxcam as _dx, time as _t
            reg = tuple(int(v) for v in region)
            # 2026-11-20 02:35：**独立采集线程 + 非阻塞取帧**。
            # 之前直接在主探针循环里调 cam.start()/get_latest_frame() 会把探针线程阻塞住
            # （实测 hf-dbg 归零 = 探针停摆）。这里让一个专用线程去 grab，探针只取"最新成品帧"。
            if getattr(self, "_dxcam_region", None) != reg or getattr(self, "_dxcam_thread", None) is None:
                try:
                    if getattr(self, "_dxcam", None) is not None:
                        try:
                            self._dxcam.stop()
                        except Exception:
                            pass
                    cam = _dx.create(output_color="BGRA")
                    # 2026-11-20 02:40：流式采集（start + get_latest_frame）——grab() 每次重建
                    # 复制会话，实测失败 632 次；start() 只建一次会话，之后从环形缓冲取最新帧。
                    cam.start(region=reg, target_fps=60, video_mode=True)
                    self._dxcam = cam
                    self._dxcam_region = reg
                    self._dxcam_frame = None
                    self._dxcam_stop = False
                    import threading as _th
                    def _worker(_cam=cam, _reg=reg, _self=self):
                        while not _self._dxcam_stop:
                            try:
                                a = _cam.get_latest_frame()   # 阻塞到有新帧；线程隔离，不拖探针
                                if a is not None:
                                    _self._dxcam_frame = (a, _t.monotonic())
                            except Exception:
                                _t.sleep(0.05)
                            except Exception:
                                _t.sleep(0.05)
                    t = _th.Thread(target=_worker, name="dxcam-grab", daemon=True)
                    t.start()
                    self._dxcam_thread = t
                    _t.sleep(0.06)
                except Exception as _e:
                    print(f"[dxcam] 启动失败: {type(_e).__name__}: {_e}", flush=True)
                    return None
            f = getattr(self, "_dxcam_frame", None)
            if f is None or (_t.monotonic() - f[1]) > 0.15:
                self._dxcam_none = getattr(self, "_dxcam_none", 0) + 1
                return None
            arr = f[0]
            cam = getattr(self, "_dxcam", None)
            # 2026-11-20 02:32：改用**流式采集**（start + get_latest_frame）。
            # 之前的 cam.grab() 是"按需抓一帧"，组件内频繁返回 None/超时（实测 err=3），
            # 回退 GDI 后拿旧画面 → 位移恒 0。OBS 稳定就是因为走的是持续复制流。
            if cam is None or getattr(self, "_dxcam_region", None) != reg:
                try:
                    if cam is not None:
                        cam.stop()
                except Exception:
                    pass
                cam = _dx.create(output_color="BGRA")
                cam.start(region=reg, target_fps=60, video_mode=True)
                self._dxcam = cam
                self._dxcam_region = reg
                _t.sleep(0.05)
            t0 = _t.perf_counter()
            dt = (_t.perf_counter() - t0) * 1000.0
            return capture.Frame(arr.tobytes(), arr.shape[1], arr.shape[0],
                                 tuple(int(v) for v in region), dt)
        except Exception as _e:
            self._dxcam_err = getattr(self, "_dxcam_err", 0) + 1
            if self._dxcam_err <= 3:
                print(f"[dxcam] 采集失败: {type(_e).__name__}: {_e}（回退 GDI）", flush=True)
            return None

    def _uia_scroll_loop(self) -> None:
        """2026-11-20 03:30：**UIA 事件式滚动探测**（替代像素探针）。

        探针抓屏对 GPU 合成窗口拿不到真实更新，导致滚动永远测不到。
        UI Automation 直接读 WPS 竖直滚动条的 RangeValue（实测 1082 / 0..6582），
        与渲染方式无关、100% 准确。策略：
          - 每 100ms 读一次值；值变化 → 记为"正在滚动"
          - 停止变化 350ms → 触发一次强制重锚（ROI 1040x780，实测 1~3 秒完成）
        这样既不会在滚动中反复重扫，又能保证停手后快速精确归位。
        """
        try:
            import comtypes.client as _cc
            from comtypes.gen import UIAutomationClient as _UIA
            import ctypes as _ct
            from ctypes import wintypes as _wt
        except Exception as _e:
            print(f"[uia] 不可用: {_e}（保持原探针）", flush=True)
            return
        # COM 单元初始化：UIA 对象跨线程使用的前提，缺了它每次访问都会抛异常
        try:
            _ct.windll.ole32.CoInitializeEx(None, 0x2)   # COINIT_APARTMENTTHREADED
        except Exception:
            pass
        _u32 = _ct.windll.user32
        uia = None
        el = None
        last_val = None
        last_change = 0.0
        anchor_val = None
        while getattr(self, "_uia_running", True):
            try:
                tgt = getattr(self, "_last_target", None)
                if not tgt:
                    time.sleep(0.3)
                    continue
                hwnd = int(tgt[0])
                if uia is None or el is None:
                    uia = _cc.CreateObject(_UIA.CUIAutomation, interface=_UIA.IUIAutomation)
                    root = uia.ElementFromHandle(hwnd)
                    cond = uia.CreatePropertyCondition(_UIA.UIA_ControlTypePropertyId,
                                                       _UIA.UIA_ScrollBarControlTypeId)
                    found = root.FindAll(_UIA.TreeScope_Descendants, cond)
                    el = None
                    for _i in range(min(found.Length, 8)):
                        _cand = found.GetElement(_i)
                        try:
                            _pat = _cand.GetCurrentPattern(_UIA.UIA_RangeValuePatternId).QueryInterface(
                                _UIA.IUIAutomationRangeValuePattern)
                            if _pat.CurrentMaximum > 0 and _pat.CurrentMaximum > _pat.CurrentMinimum:
                                el = _cand
                                break
                        except Exception:
                            continue
                    if el is None:
                        time.sleep(0.5)
                        continue
                    print("[uia] 已锁定 WPS 滚动条（事件式滚动探测就绪）", flush=True)
                # 2026-11-20 03:50：**缓存 Pattern 对象**——之前每 tick 重新 GetCurrentPattern，
                # comtypes 跨次调用容易失效（日志里"已锁定"每秒重复 = 每次都重建），
                # 导致读到值失败、滚动永远检测不到。
                pat = getattr(self, "_uia_pat", None)
                if pat is None or el is not self._uia_el:
                    pat = el.GetCurrentPattern(_UIA.UIA_RangeValuePatternId).QueryInterface(
                        _UIA.IUIAutomationRangeValuePattern)
                    self._uia_pat = pat
                    self._uia_el = el
                val = float(pat.CurrentValue)
                span = float(pat.CurrentMaximum) - float(pat.CurrentMinimum)
                now = time.monotonic()
                if last_val is not None and abs(val - last_val) > 0.5:
                    if not getattr(self, "_uia_scrolling", False):   # 首次未定义会让整轮抛异常
                        # 滚动开始：记下"初始滚动条值 + 各框中心"，用于学习"单位→像素"比例
                        try:
                            _cs = {h.hit_id: (h.rect[1] + h.rect[3]) / 2.0 for h in self._current_hits()}
                            if _cs:
                                self._uia_ref = (float(val), _cs)
                        except Exception:
                            pass
                    last_change = now
                    self._uia_scrolling = True
                    # 2026-11-20 03:35：**滚动中实时平移**——用滚动条增量 × 已学习的
                    # 像素/单位比例，直接挪框（不等 OCR）。这就是"物理跟随"。
                    _unit = getattr(self, "_uia_unit", None)
                    if _unit:
                        _dv = val - last_val
                        # 2026-11-20 03:44：**提前量**——轮询天然落后 WPS 的渲染一帧左右，
                        # 用速度外推补一半，让框"领先"而不是"跟随"，主观上就不滞后了。
                        _vel = getattr(self, "_uia_vel", 0.0)
                        _vel = 0.6 * _vel + 0.4 * _dv
                        self._uia_vel = _vel
                        # 2026-11-20 04:00：**整数残差累积**——旧的 1px 门槛会把慢滚/小增量
                        # 直接丢掉（用户"有时候像没检测到"）。小数余量留下，攒够 1px 一起移动。
                        # 2026-11-20 04:18：**取消提前量**——提前量会把框推过头，
                        # 停手后 OCR 又把它拉回来 = 用户看到的"乱跳"。现在纯按实际增量平移。
                        _step = -_dv * _unit + getattr(self, "_uia_resid", 0.0)
                        _istep = int(round(_step))
                        self._uia_resid = _step - _istep
                        _step = _istep
                        if abs(_step) >= 1:
                            try:
                                _hs = self._current_hits()
                                if _hs:
                                    _st = int(round(_step))
                                    with self.lock:
                                        for _h in _hs:
                                            _x0, _y0, _x1, _y1 = _h.rect
                                            _h.rect = (_x0, _y0 + _st, _x1, _y1 + _st)
                                            _an = self.anchors.anchors.get(_h.hit_id)
                                            if _an is not None:
                                                _ax0, _ay0, _ax1, _ay1 = _an.rect
                                                _an.rect = (_ax0, _ay0 + _st, _ax1, _ay1 + _st)
                                        self._set_hits(_hs)
                            except Exception:
                                pass
                last_val = val
                if self._uia_scrolling and now - last_change > 0.12:
                    self._uia_scrolling = False
                    self._uia_resid = 0.0   # 停手清掉整数余量，避免下一次滚动起步时补跳
                    self._uia_vel = 0.0
                    if anchor_val is None or abs(val - anchor_val) > 2.0:
                        anchor_val = val
                        self._force_next_analyze = True
                        self._uia_pending_anchor = (val, dict(
                            (h.hit_id, (h.rect[1] + h.rect[3]) / 2.0) for h in self._current_hits()))
                        print(f"[uia-scroll] 滚动停止（{val:.0f}/{span:.0f}）→ 触发精确重定位", flush=True)
                # 2026-11-20 03:45：**学习"滚动条单位 → 像素"比例**。
                # 重定位落地后，框会回到真实文字位置；用（框位移 ÷ 滚动条位移）即为比例。
                _ref = getattr(self, "_uia_ref", None)
                if _ref is not None and not self._uia_scrolling:
                    _rv, _rc = _ref
                    _dv = val - _rv
                    _cur = {h.hit_id: (h.rect[1] + h.rect[3]) / 2.0 for h in self._current_hits()}
                    _ds = [abs(_cur[k] - _rc[k]) for k in _cur if k in _rc]
                    if abs(_dv) > 2.0 and _ds:
                        _ds.sort()
                        _med = _ds[len(_ds) // 2]
                        if _med > 5.0:
                            _u = _med / abs(_dv)
                            _old = getattr(self, "_uia_unit", None)
                            # 2026-11-20 08:05：学习值不可靠（框冲过头后自洽，越学越大）。
                            # 改按行距算：真比例 = 行距/439（100%≈44→0.1005，200%≈88→0.2005）。
                            _lp = float(getattr(self, "_ref_line_pitch", 0.0) or 0.0)
                            _pitch_u = (_lp / 459.0) if _lp > 10 else None
                            if _pitch_u is not None:
                                self._uia_unit = max(0.05, min(0.30, _pitch_u))
                                print(f"[uia-learn] 行距 {_lp:.1f}px → 比例 {self._uia_unit:.3f} px/单位（学习值 {_u:.3f} 已弃用）", flush=True)
                            else:
                                self._uia_unit = _u if _old is None else (0.7 * _old + 0.3 * _u)
                                print(f"[uia-learn] 比例 ≈ {self._uia_unit:.3f} px/单位（样本 {len(_ds)}，无行距基准）", flush=True)
                            self._uia_ref = None
                time.sleep(0.008)  # 125Hz 轮询：把"读滚动条"的固有延迟压到极限
            except Exception as _ue:
                _n = getattr(self, "_uia_err", 0) + 1
                self._uia_err = _n
                if _n <= 4 or _n % 20 == 0:
                    print(f"[uia-err] #{_n} {type(_ue).__name__}: {_ue}", flush=True)
                uia = None
                el = None
                self._uia_pat = None
                time.sleep(0.5)

    def _zoom_poll_loop(self) -> None:
        """2026-11-20：COM 直接读缩放百分比（比行距测量可靠 100 倍）。

        行距测量在缩放瞬间会测到非文字区域（实测 20.8→56.5、29.2→158.3），
        比例超界 → 跳过仿射 → 框错位。改用 app.ActiveWindow.View.Zoom.Percentage，
        值变化即按 new/old 做即时仿射，并顺带把滚动条比例 _uia_unit 校准好。
        """
        try:
            import comtypes.client as _cc
            import ctypes as _ct
        except Exception:
            return
        try:
            _ct.windll.ole32.CoInitializeEx(None, 0x2)
        except Exception:
            pass
        app = None
        last_zoom = None
        while getattr(self, "_uia_running", True):
            try:
                if app is None:
                    for _pid in ("kwps.Application", "KWps.Application", "Word.Application"):
                        try:
                            app = _cc.GetActiveObject(_pid)
                            break
                        except Exception:
                            continue
                    if app is None:
                        time.sleep(1.0)
                        continue
                try:
                    zoom = float(app.ActiveWindow.View.Zoom.Percentage)
                except Exception:
                    app = None
                    time.sleep(1.0)
                    continue
                self._zoom_com_ok = True
                if last_zoom is None:
                    last_zoom = zoom
                elif abs(zoom - last_zoom) > 0.5:
                    ratio = zoom / last_zoom
                    self._apply_zoom_ratio(ratio, zoom)
                    last_zoom = zoom
                time.sleep(0.25)
            except Exception:
                app = None
                time.sleep(1.0)

    def _apply_zoom_ratio(self, ratio, zoom_pct) -> None:
        """用 COM 缩放比例做即时仿射变换（绕页面角点），并校准滚动条比例。"""
        if ratio <= 0 or not (0.2 <= ratio <= 5.0):
            return
        # 滚动条比例 = scale/20 = 0.1005 * zoom/100
        self._uia_unit = max(0.03, min(0.70, 0.0959 * (zoom_pct / 100.0)))
        with self.lock:
            hits = self._current_hits()
            if not hits:
                return
            # 2026-11-20：原点用**页面左上角**（WPS 缩放锚点），从 100% 标定几何外推：
            #   页面左(client) = 307.6
            #   页面顶(client) = 17.2 - 滚动像素；滚动像素 = V * scale/20
            # V = UIA 滚动条值（twips），scale = 2.0046 * (缩放前百分比/100)
            _v = 0.0
            try:
                _p = getattr(self, "_uia_pat", None)
                if _p is not None:
                    _v = float(_p.CurrentValue)
            except Exception:
                _v = 0.0
            _prev_pct = float(zoom_pct) / max(ratio, 1e-6)
            _sc = 2.0046 * (_prev_pct / 100.0)
            cx = 307.6
            cy = 17.2 - _v * _sc / 20.0
            for h in hits:
                x0, y0, x1, y1 = h.rect
                h.rect = (int(round(cx + (x0 - cx) * ratio)),
                          int(round(cy + (y0 - cy) * ratio)),
                          int(round(cx + (x1 - cx) * ratio)),
                          int(round(cy + (y1 - cy) * ratio)))
            for a in self.anchors.anchors.values():
                x0, y0, x1, y1 = a.rect
                a.rect = (int(round(cx + (x0 - cx) * ratio)),
                          int(round(cy + (y0 - cy) * ratio)),
                          int(round(cx + (x1 - cx) * ratio)),
                          int(round(cy + (y1 - cy) * ratio)))
                a.state = "reprojected"
            n = len(hits)
            self._set_hits(hits)
        self._hf_prev_profile = None
        self._hf_prev_region = None
        self._hf_prev_col = None
        self._force_next_analyze = True
        self.tracker._last_analyzed_signature = None
        print(f"[zoom-com] zoom={zoom_pct:.0f}% ratio={ratio:.3f} 即时变换 {n} 条（原点 {cx:.0f},{cy:.0f}）", flush=True)

    def _probe_cap_loop(self) -> None:
        """2026-11-12：独立探针采集线程。

        GDI 读 DWM 合成桌面有 ~16ms 固定开销（与区域大小几乎无关，实测 100×100 也要 15ms），
        放在 HF 线程会把 16ms 节拍拖成 ~27ms（~37Hz）。这里专职抓帧（~50-55Hz），
        HF 循环只消费最新帧（剖面+相关 ~3ms）→ 跟随节拍回到真 60Hz。
        每 6 圈（~100ms）额外抓一帧遮挡检测区，_track_occlusion 同样只消费。
        """
        loop_n = 0
        while self._probe_cap_running:
            t0 = time.perf_counter()
            region = self._hf_probe_region_now()
            if region is not None:
                try:
                    # 2026-11-20 02:25：只用 DXGI。回退 GDI 会拿到"过期帧"，用它算位移
                    # 就是 0（框不动）——比跳过更糟。取不到新帧就跳过这一 tick。
                    # 2026-11-20 02:47：dxcam 在这个 Qt 进程内**始终失败**（906 次），
                    # 独立脚本却正常 —— 说明是进程内的 DXGI/COM 冲突（与 Qt 的 D3D 抢同一
                    # 复制接口）。正确解法是放到**独立进程**采集再共享内存传帧（明天做）。
                    # 现在先回到 GDI（稳定、有帧），保证演示可用。
                    frame = None
                    # 2026-11-20 03:05：子进程采集集成后应用会在几个 tick 内退出（无 Traceback），
                    # 先默认关闭，保证演示版本稳定。子进程本身已验证 62fps 可用（sentinel/dxgrab.py）。
                    if getattr(self, "_dxproc_enabled", False):
                        frame = self._grab_region_dxcam(region)
                    if frame is None:
                        frame = capture.capture_rect(*region)
                        # 2026-11-20 02:28：不能 continue——那会让探针彻底不产帧（实测 hf-dbg=0、
                        # 跟随完全停摆）。回退 GDI：虽然偶有旧画面，但至少帧流不断。
                        frame = capture.capture_rect(*region)
                    self._relabel_frame_client(frame)
                    with self._probe_cap_lock:
                        self._probe_cap = (frame, region, time.monotonic())
                    self._probe_ok = getattr(self, "_probe_ok", 0) + 1
                except Exception as _pe:
                    # 2026-11-20 01:15：探针抓帧失败**不再静默**——之前 except:pass 把问题全吞了，
                    # 结果 [hf-dbg] 一条都不出、跟随彻底停摆却查不到原因。
                    self._probe_err = getattr(self, "_probe_err", 0) + 1
                    _n = self._probe_err
                    if _n <= 3 or _n % 200 == 0:
                        print(f"[probe-cap] 抓帧失败#{_n}: {type(_pe).__name__}: {_pe}", flush=True)
            loop_n += 1
            # 2026-11-12 晚：自适应降频——GDI BitBlt 有 ~16ms 固定开销，50Hz 常驻吃满一个核
            # （用户机器上还跑着 OBS/抖音，体感「卡」的一部分在这）。
            # 2026-11-15 v34：判据从「有没有发生平移」改为「内容有没有变化」（_hf_last_activity_t
            # 由 _track_scroll 维护：score<0.98 或位移≥0.5px 即算活动）。旧判据的死循环：慢滚的
            # 每帧位移 <0.2px 噪声地板 → 不平移 → 判「静止」→ 降到 12.5Hz → 每帧位移更小 →
            # 框永远不动（用户 18:52「滚动跟不上」的根因，遥测 bcy 60s 恒定即此）。
            # 静止档从 12.5Hz 提到 25Hz：突发滚动的首帧延迟从 ~94ms 缩到 ~40ms，省 CPU 打折但
            # 跟手优先。
            _idle = (time.monotonic() - getattr(self, "_hf_last_activity_t", 0.0)) > 1.0
            _target_dt = 0.040 if _idle else 0.016
            if loop_n % 6 == 0:
                # 遮挡检测区：裁剪区中心（_track_occlusion 的区域逻辑）
                try:
                    rect = self.clip_rect()
                    if rect is not None:
                        oregion = self._occ_region(rect)
                        if oregion is not None:
                            oframe = capture.capture_rect(*oregion)
                            self._relabel_frame_client(oframe)
                            with self._probe_cap_lock:
                                self._occ_cap = (oframe, oregion, time.monotonic())
                except Exception:
                    pass
            time.sleep(max(0.004, _target_dt - (time.perf_counter() - t0)))

    def _update_clip_rect(self, ocr_result, frame_origin: tuple[int, int] | None = None) -> None:
        """2026-11-12：裁剪区 = 全部 OCR 行的并集 + 页边距余量。

        文字块是锚（OCR 行在实际渲染坐标里），余量覆盖页面空白；框滚出这个区域就被
        裁剪隐藏——和文字滚出应用显示边框是同一个边框位置。本机窗口报告矩形与实际
        渲染位置不符（DWM 偏移），直接用报告矩形会裁错，锚 OCR 行最稳。
        """
        try:
            # 2026-11-12 修复：TextLine 的属性是 bbox（截图内像素坐标），不是 rect；
            # 必须加 frame origin（ROI 在屏幕上的位置）换算成屏幕物理像素。
            ox, oy = (frame_origin or (0, 0))
            rects = [(int(ln.bbox[0]) + ox, int(ln.bbox[1]) + oy,
                      int(ln.bbox[2]) + ox, int(ln.bbox[3]) + oy)
                     for ln in (getattr(ocr_result, "lines", None) or [])
                     if getattr(ln, "bbox", None)]
            if not rects:
                return
            x0 = min(r[0] for r in rects)
            y0 = min(r[1] for r in rects)
            x1 = max(r[2] for r in rects)
            y1 = max(r[3] for r in rects)
            m = 80  # 页边距余量（WPS 页面边距约 50-100px）
            with self.lock:
                self._clip_rect = (x0 - m, y0 - m, x1 + m, y1 + m)
        except Exception:
            pass

    def _enable_child_mode(self, info) -> None:
        """2026-11-15：把覆盖层切成目标窗口的子窗口（物理跟随）。

        一次性空间迁移：已有锚点/框/裁剪区从屏幕空间平移到客户区空间（无闪烁）；
        锚点的 window_origin 恒 (0,0)（客户区空间里窗口原点不动）→ reproject 的
        "窗口位移"分支自然不触发，拖动时框不再被轮询平移（OS 让子窗口随窗走）。
        """
        wo = info.client_origin
        was = self.child_mode
        self.parent_hwnd = info.hwnd
        self.child_mode = True
        self._last_client_origin = wo
        # 2026-11-15 死锁修复：SetParent/setGeometry 是 Qt 调用，必须跑在 GUI 线程。
        # 这里只置一个待办标志，sync()（GUI 线程）取走后执行 attach。
        with self.lock:
            self._pending_child_attach = info.hwnd
            for a in self.anchors.anchors.values():
                x0, y0, x1, y1 = a.rect
                a.rect = (x0 - wo[0], y0 - wo[1], x1 - wo[0], y1 - wo[1])
            for h in self._current_hits():
                x0, y0, x1, y1 = h.rect
                h.rect = (x0 - wo[0], y0 - wo[1], x1 - wo[0], y1 - wo[1])
            if self._clip_rect is not None:
                cx0, cy0, cx1, cy1 = self._clip_rect
                self._clip_rect = (cx0 - wo[0], cy0 - wo[1], cx1 - wo[0], cy1 - wo[1])
            self.anchors._roi_origin = (self.anchors._roi_origin[0] - wo[0],
                                        self.anchors._roi_origin[1] - wo[1])
            self.anchors._window_origin = (0, 0)
            self._win_tween = []
            self._win_vel = [0.0, 0.0]
            self._win_lead = [0.0, 0.0]
            self._win_stop_n = 0
            self._set_hits(self._current_hits())
        print(f"[child] {'重锚' if was else '锚定'} 覆盖层到 {info.hwnd}（顶层 + wndproc 零延迟跟随），客户区原点 {wo}"
              f" → 物理跟随生效（拖动/改大小 1:1 同消息派发，滚动/缩放走 COM+OCR 重锚）", flush=True)

    def _relabel_frame_client(self, frame, origin=None) -> None:
        """2026-11-15 子窗口模式：把帧的原点标注从屏幕坐标改写为客户区坐标。

        下游（OCR/locate/refine/clip/mask/遥测）都以 frame.rect 为原点 → 自动落入
        客户区空间，与子窗口覆盖层、锚点、裁剪区同一空间，无需逐处换算。
        """
        if not self.child_mode or frame is None:
            return
        wo = origin if origin is not None else self._last_client_origin
        # 2026-11-15（v27）：传入的 origin 是 (0,0)（瞬时失败）→ 回退最后已知好原点；
        # 否则 relabel 空操作 → 帧停留屏幕坐标 → 命中/裁剪区空间错位 → 框消失。
        if wo is not None and wo[0] == 0 and wo[1] == 0:
            fb = self._last_client_origin
            if fb is not None and not (fb[0] == 0 and fb[1] == 0):
                wo = fb
        if not wo:
            return
        r = frame.rect
        if r:
            # 2026-11-15（v31）：frame.rect 是 bbox (x0,y0,x1,y1)（capture_rect 实证）——
            # 四个分量一起平移；以前只改原点、角点留在屏幕坐标 → 混合空间 bbox，
            # 下游按 bbox 求交的（_line_pitch_region 等）会量到越界区域。
            frame.rect = (r[0] - wo[0], r[1] - wo[1], r[2] - wo[0], r[3] - wo[1])

    def _track_window(self) -> tuple[int, int]:
        """高频窗口位移跟随：窗口客户区原点变了 → 文字跟着窗口走 → 按 delta 刚性平移所有框。

        只查窗口原点（Win32 GetClientRect，便宜），不抓帧、不做 NCC，所以可以 ~16ms 跑一次。
        窗口没动（delta=0）就直接返回，几乎零开销。文档滚动（窗口没动）由 _track_scroll
        高频 + _cycle 低频 reproject 处理，这里只管窗口位移。返回本次平移量 (dx, dy)。
        """
        hwnd = self._last_target[0] if self._last_target else 0
        if not hwnd:
            return (0, 0)
        # 2026-11-12 验收修复：排空大跳变缓动队列（每拍推进 1/4，跨屏拖窗不瞬移）
        if self._win_tween:
            tdx, tdy = self._win_tween.pop(0)
            rdx, rdy = int(round(tdx)), int(round(tdy))
            # 2026-11-15 子窗口模式：框在客户区空间（随窗口刚性移动），tween 增量是窗口位移，
            # 套用会双重平移（拖完框偏一半拖程）；child 下只排空队列不平移。
            if (rdx or rdy) and not self.child_mode:
                with self.lock:
                    for a in self.anchors.anchors.values():
                        ax0, ay0, ax1, ay1 = a.rect
                        a.rect = (ax0 + rdx, ay0 + rdy, ax1 + rdx, ay1 + rdy)
                    hits = self._current_hits()
                    for h in hits:
                        hx0, hy0, hx1, hy1 = h.rect
                        h.rect = (hx0 + rdx, hy0 + rdy, hx1 + rdx, hy1 + rdy)
                    if self._clip_rect is not None:
                        cx0, cy0, cx1, cy1 = self._clip_rect
                        self._clip_rect = (cx0 + rdx, cy0 + rdy, cx1 + rdx, cy1 + rdy)
                    self._set_hits(hits)
        # 2026-11-12：最小化/还原切换 → 隐藏/恢复框。直查 IsIconic——window_info 对
        # 空标题窗口（WPS 自定义标题栏经常空）返回 None，靠它会漏掉最小化切换。
        u32 = winapi.user32
        iconic = bool(u32.IsIconic(hwnd))
        if iconic:
            if not self._was_iconic:
                self._was_iconic = True
                self._hide_hits("最小化")
            return (0, 0)
        if self._was_iconic:
            self._was_iconic = False
            self._show_hits("已还原")
        # 2026-11-15：伪子窗口的可见性归 OS 管：WPS 最小化时 OS 连父带子一起藏，
        # WPS 还原时 OS/Qt 不一定把它恢复（实测 WS_VISIBLE=0 且没人再 show → 框永久消失）。
        # 引擎直接管原生可见性：未最小化且非隐藏态 → SW_SHOW；否则 SW_HIDE。
        if self.overlay_hwnd:
            _vis = bool(u32.IsWindowVisible(ctypes.c_void_p(self.overlay_hwnd)))
            _should_show = (not iconic) and (not self._hidden)
            # 2026-11-15：只补 SW_SHOW、不主动 SW_HIDE——隐藏态本身已清空框（窗口透明），
            # 主动 SW_HIDE 会引发 show/hide 循环：showEvent → Qt 把原生父重置回桌面 →
            # 自愈重挂 → 再 show → 再重置（实测 2s 周期的挂载风暴）。WPS 最小化时 OS
            # 会连父带子一起藏，还原后由这里的 SW_SHOW 补回来。
            if _should_show and not _vis:
                # 2026-11-15：最小化态用 SW_RESTORE（SW_SHOW 不清 WS_MINIMIZE → “可见但最小化”僵尸）
                _cmd = 9 if u32.IsIconic(ctypes.c_void_p(self.overlay_hwnd)) else 5  # SW_RESTORE / SW_SHOW
                u32.ShowWindow(ctypes.c_void_p(self.overlay_hwnd), _cmd)
                self._cycdbg("child-vis", f"SW_{'RESTORE' if _cmd == 9 else 'SHOW'}（补显）")
        # 2026-11-15 Option B：overlay 是顶层窗口（无原生父可漂移）；位置兜底由
        # overlay 的 100ms tick（_sync_follow_geometry）负责，零延迟由 wndproc subclass 负责。
        if not self._current_hits():
            return (0, 0)  # 没有框就不用跟
        if self.child_mode:
            # 2026-11-15 子窗口模式：OS 让覆盖层随 WPS 一起移动；框在客户区空间，
            # 不随窗口动 → 不刚性平移、不速度前导、不缓动队列；只更新原点记录
            # （遥测/屏幕换算用）。返回真实窗口 delta（仅记录，不作用于框）。
            info2 = winapi.window_info(hwnd)
            origin = info2.client_origin if info2 is not None else None
            if origin is None:
                try:
                    origin, _sz = winapi.client_rect_screen(hwnd)
                except Exception:
                    return (0, 0)
            prev = self._last_client_origin or origin
            # 2026-11-15（v27）：(0,0) = 瞬时失败（hwnd 短暂无效）或窗口真在桌面原点。
            # 连续 5 次（≈80ms）才采纳——瞬时失败 1-2 次，别把好 origin 冲掉
            # （v26 实测：一次 (0,0) → relabel 空操作 → 帧停留屏幕坐标 → 9 条命中
            # 全在屏幕坐标、子窗口里不可见，且指纹相同 → no-analyze 门不再纠正）。
            if origin[0] == 0 and origin[1] == 0:
                self._origin_zero_streak = getattr(self, "_origin_zero_streak", 0) + 1
                if self._origin_zero_streak >= 5:
                    self._last_client_origin = origin
            else:
                self._origin_zero_streak = 0
                self._last_client_origin = origin
            dx, dy = int(origin[0] - prev[0]), int(origin[1] - prev[1])
            self.anchors.shift_window((0, 0))  # 客户区空间里窗口原点恒 (0,0) → no-op，保持记账一致
            return (dx, dy)
        info = winapi.window_info(hwnd)
        if info is not None:
            origin = info.client_origin
        else:
            # 标题空 → 直接算客户区原点（window_info 内部也是这么取的）
            try:
                origin, _sz = winapi.client_rect_screen(hwnd)
            except Exception:
                return (0, 0)
        dx, dy = self.anchors.shift_window(origin)
        # 2026-11-12 深夜：速度前导——窗口在动时框额外前移「速度×60ms」（补偿轮询+渲染
        # 延迟；拖动实测峰值滞后 46px≈180ms，前导吃掉其中可补偿的部分）；窗口停后 3 拍
        # 内收回前导防过冲。前导量封顶 24px（前导过大会变成「框抢跑」，同样刺眼）。
        _now_t = time.perf_counter()
        _dt = max(0.005, _now_t - getattr(self, "_win_last_t", _now_t))
        self._win_last_t = _now_t
        _vel = getattr(self, "_win_vel", None)
        if _vel is None:
            _vel = [0.0, 0.0]
            self._win_vel = _vel
        _lead = getattr(self, "_win_lead", None)
        if _lead is None:
            _lead = [0.0, 0.0]
            self._win_lead = _lead
        _stop_n = getattr(self, "_win_stop_n", 0)
        if abs(dx) + abs(dy) >= 2:
            _vel[0] = 0.7 * _vel[0] + 0.3 * (dx / _dt)
            _vel[1] = 0.7 * _vel[1] + 0.3 * (dy / _dt)
            _stop_n = 0
        else:
            _stop_n += 1
        self._win_stop_n = _stop_n
        if _stop_n >= 3:
            _tgt = [0.0, 0.0]
        elif _stop_n > 0:
            _f = (3 - _stop_n) / 3.0
            _tgt = [_vel[0] * 0.06 * _f, _vel[1] * 0.06 * _f]
        else:
            _tgt = [_vel[0] * 0.06, _vel[1] * 0.06]
        _tlen = abs(_tgt[0]) + abs(_tgt[1])
        if _tlen > 24:
            _tgt[0] *= 24 / _tlen
            _tgt[1] *= 24 / _tlen
        _dlx = _tgt[0] - _lead[0]
        _dly = _tgt[1] - _lead[1]
        _lead[0], _lead[1] = _tgt[0], _tgt[1]
        adx, ady = dx + _dlx, dy + _dly
        if adx != 0 or ady != 0:
            mag = abs(adx) + abs(ady)
            if mag > 1200:
                # 2026-11-12 验收修复：单拍跳变 >1200px 不可能是人手拖动（快甩也就几百 px/拍），
                # 是跨屏拖窗/DWM 偏移翻转——一步跳会让框“瞬移”（用户录屏里的抽搐）。
                # 回退这一步，改按 4 拍缓动推进（~64ms 滑到新位置）。
                with self.lock:
                    for a in self.anchors.anchors.values():
                        ax0, ay0, ax1, ay1 = a.rect
                        a.rect = (ax0 - adx, ay0 - ady, ax1 - adx, ay1 - ady)
                    hits = self._current_hits()
                    for h in hits:
                        hx0, hy0, hx1, hy1 = h.rect
                        h.rect = (hx0 - adx, hy0 - ady, hx1 - adx, hy1 - ady)
                    if self._clip_rect is not None:
                        cx0, cy0, cx1, cy1 = self._clip_rect
                        self._clip_rect = (cx0 - adx, cy0 - ady, cx1 - adx, cy1 - ady)
                    self._win_tween = [(adx / 4.0, ady / 4.0)] * 4
                    self._set_hits(hits)
                print(f"[win-tween] 窗口原点大跳 ({adx:+d},{ady:+d})px → 4 拍缓动", flush=True)
                return (dx, dy)
            # 2026-11-12 延迟重构：与 cycle 线程的重锚互斥（RLock），
            # 避免遍历 anchors 的同时被 clear/替换（dict changed size during iteration）
            with self.lock:
                # 平移了锚点 → 同步平移 hits（overlay 画的是 hits，不是 anchors）→ 立刻刷新
                hits = self._current_hits()
                for h in hits:
                    x0, y0, x1, y1 = h.rect
                    h.rect = (x0 + adx, y0 + ady, x1 + adx, y1 + ady)
                # 2026-11-12：裁剪区随窗口刚性移动（可视边框长在窗口上）
                if self._clip_rect is not None:
                    cx0, cy0, cx1, cy1 = self._clip_rect
                    self._clip_rect = (cx0 + adx, cy0 + ady, cx1 + adx, cy1 + ady)
                self._set_hits(hits)
        return (dx, dy)

    def _hide_hits(self, reason: str) -> None:
        """2026-11-12：窗口最小化/被遮挡 → 隐藏框（内存留副本，回来时恢复）。

        验收反馈：WPS 最小化或被别的窗口（如全屏视频）盖住时，框还画在老位置、
        浮在遮挡物上面，看着怪。隐藏期间 LF 不分析（避免把遮挡内容读进来）。
        """
        with self.lock:
            if self._hidden:
                return
            self._hidden = True
            self._hidden_hits = list(self.hits)
            self.hits = []
            self._hidden_clip = self._clip_rect   # 2026-11-12：暂存裁剪区，框回来时还原
            self._clip_rect = None
            self._occ_state = "hidden"            # 2026-11-12：与 _hidden 同步（最小化/遮挡共用状态机，不同步会卡死）
            self._occ_pending = None
        self._hf_prev_profile = None
        self._hf_prev_region = None
        self._hf_low_streak = 0
        print(f"[occ] {reason} → 隐藏框（内存保留 {len(self._hidden_hits)} 条）", flush=True)

    def _show_hits(self, reason: str) -> None:
        """2026-11-12：窗口还原/露出 → 恢复框并强制重扫（隐藏期间内容可能变了）。"""
        with self.lock:
            if not self._hidden:
                return
            self._hidden = False
            self.hits = self._hidden_hits
            self._hidden_hits = []
            self._clip_rect = self._hidden_clip   # 2026-11-12：还原裁剪区（否则 _track_occlusion 直接 return）
            self._hidden_clip = None
            self._occ_state = "visible"           # 2026-11-12：与 _hidden 同步
            self._occ_pending = None
        self._hf_prev_profile = None
        self._hf_prev_region = None
        self._hf_low_streak = 0
        self._force_next_analyze = True
        print(f"[force] SET show-hits", flush=True)
        print(f"[occ] {reason} → 恢复框，强制重扫", flush=True)

    def _track_occlusion(self) -> None:
        """2026-11-12：遮挡检测（像素级：裁剪区行剖面 vs 上次分析基线，~200ms 一次）。

        本机每个窗口的 DWM 偏移各不相同，z 序"报告矩形交叠"不可靠（报告矩形重叠
        但渲染位置其实是并排的）。改用裁剪区（OCR 行并集，真实渲染坐标）的当前
        像素与上次成功分析时的基线做行剖面互相关（允许 ±96 行垂直位移，容忍滚动）：
        分数 <0.55 持续 0.5s → 文档被盖住 → 隐藏框；≥0.7 持续 0.5s → 露出 → 恢复框。
        每次全量分析成功后基线从当前屏幕重建（见 _cycle 里的失效逻辑）。
        """
        hwnd = self._last_target[0] if self._last_target else 0
        if not hwnd:
            return
        u32 = winapi.user32
        if not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return  # 最小化由 _track_window 处理
        rect = self.clip_rect()
        if rect is None:
            self._occ_dbg("clip_rect=None")
            return
        # 2026-11-12 延迟重构：遮挡检测帧由探针采集线程每 ~100ms 抓好存着，这里只消费
        # （GDI ~16ms 固定开销不在 HF 节拍里）；region 用帧上戳的那个（帧的真实来源区域）。
        with self._probe_cap_lock:
            cap = self._occ_cap
        if cap is None:
            return
        frame, region, _cap_ts = cap
        prof = self._hf_profile_masked(frame)
        if self._occ_baseline_prof is None or self._occ_baseline_region != region:
            # 无基线 / 区域变了（窗口移动过）→ 重建基线，本 tick 不改状态
            self._occ_dbg(f"baseline重建 region={region}")
            self._occ_baseline_prof = prof
            self._occ_baseline_region = region
            return
        _dy_rows, score = anchor_mod._estimate_shift_1d(self._occ_baseline_prof, prof, self._hf_max_steps)
        # 2026-11-12 验收修复：隐藏期“稳定 2 秒 → 重建基线”。
        # 死锁链（用户原话“滚动时框消失又回来”，且回来后不再滚动就再也不回来）：
        #   快滚 → HF 丢锁 → 重锚失效基线 → 基线在滚动中途重建 → 用户停下 →
        #   基线与现状差 >96 行（score≈0.33 恒定）→ 而隐藏时 cycle 不分析（L453 门控）
        #   → 基线永远不会被分析重建 → want_show 永远 False → 框卡死在隐藏。
        # 修复：隐藏期间若画面稳定（相邻两帧 occ 剖面相关 ≥0.9）累计 2 秒 → 用当前帧
        # 重建基线 → 分数回升 → want_show → 框回来。真遮挡（视频在放）帧间变化大 →
        # 不重建 → 保持隐藏。代价：隐藏期多一次 256 点 NCC（~0.2ms）。
        _ff_score = None
        if self._occ_last_prof is not None and self._occ_last_region == region:
            _ff_dy, _ff_score = anchor_mod._estimate_shift_1d(self._occ_last_prof, prof, self._hf_max_steps)
        if self._occ_state == "hidden" and _ff_score is not None:
            if _ff_score >= 0.9:
                if getattr(self, "_occ_stable_t", None) is None:
                    self._occ_stable_t = time.monotonic()
                elif time.monotonic() - self._occ_stable_t > 2.0:
                    self._occ_baseline_prof = prof
                    self._occ_baseline_region = region
                    self._occ_stable_t = None
                    self._occ_dbg("hidden稳定2s → 重建基线")
            else:
                self._occ_stable_t = None
        self._occ_last_prof = prof
        self._occ_last_region = region
        # 2026-11-12：组合判定（本机实测）：
        #   壁纸 vs 文档: score=0.646（落在 0.55-0.7 死区，单靠分数判不了）但白占比 0.038（文档 ~0.29）
        #   视频 vs 文档: score=0.355 但白占比 0.451（视频 UI 很白）
        #   计算机管理:   score=0.364、白占比 0.467
        # 2026-11-12 晚：再补一组（exp70 实测）：
        #   鼠标悬停高亮: score=0.482 但白占比 0.840（文档还是白的！WPS 对悬停行做浅色高亮，
        #   不是遮挡物）——旧规则「score<0.55 就藏」把悬停当遮挡 → 框闪一下藏一下。
        # 所以 隐藏 = (score<0.55 且 白<0.60) 或 白<0.15：真遮挡（视频/壁纸/深色应用）
        # 会同时拉低分数和白占比；悬停高亮只拉低分数。恢复 = score>=0.7 或 (白>=0.25 且 score>=0.50)。
        white = self._white_frac(frame)
        want_hide = (score < 0.55 and white < 0.60) or (white < 0.15)
        want_show = (score >= 0.7) or (white >= 0.25 and score >= 0.50)
        self._occ_dbg(f"score={score:.3f} white={white:.3f} hide={want_hide} show={want_show} st={'H' if self._hidden else 'V'} pend={self._occ_pending}")
        now = time.monotonic()
        # 2026-11-12 验收修复：HF 正在活跃跟踪（0.5s 内有成功平移）时，防抖从 0.5s 放宽到
        # 1.0s——滚动瞬间的分数抖动不值得藏框（藏了又出来 = 用户看到的“消失又回来”）。
        _tracking = (now - getattr(self, "_hf_last_track_t", 0.0)) < 0.5
        _deb = 1.0 if _tracking else 0.5
        if self._occ_state == "visible" and want_hide:
            if self._occ_pending != "hide":
                self._occ_pending = "hide"
                self._occ_pending_t = now
            elif now - self._occ_pending_t > _deb:
                self._occ_pending = None
                self._occ_state = "hidden"
                self._hide_hits("被遮挡")
        elif self._occ_state == "hidden" and want_show:
            if self._occ_pending != "show":
                self._occ_pending = "show"
                self._occ_pending_t = now
            elif now - self._occ_pending_t > _deb:
                self._occ_pending = None
                self._occ_state = "visible"
                self._show_hits("遮挡解除")
        else:
            self._occ_pending = None

    def _occ_region(self, rect) -> tuple[int, int, int, int] | None:
        """裁剪区 → 遮挡检测采样区：中心裁到 ≤800x800，夹进虚拟屏幕。"""
        x0, y0, x1, y1 = rect
        if self.child_mode:
            # 2026-11-15 子窗口模式：裁剪区是客户区坐标，采集要屏幕坐标 → 加客户区原点
            wo = self._last_client_origin
            if wo:
                x0 += wo[0]
                y0 += wo[1]
                x1 += wo[0]
                y1 += wo[1]
        w = x1 - x0
        h = y1 - y0
        if w < 80 or h < 80:
            return None
        if w > 800:
            x0 += (w - 800) // 2
            x1 = x0 + 800
        if h > 800:
            y0 += (h - 800) // 2
            y1 = y0 + 800
        u32 = winapi.user32
        vx = u32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        vy = u32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        vw = u32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        vh = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        nx0 = max(x0, vx)
        ny0 = max(y0, vy)
        nx1 = min(x1, vx + vw)
        ny1 = min(y1, vy + vh)
        if nx1 - nx0 < 80 or ny1 - ny0 < 80:
            return None
        return (nx0, ny0, nx1 - nx0, ny1 - ny0)

    def _hf_idle_check(self, window_moved: bool = False) -> None:
        """2026-11-12：0 命中时的内容级丢锁检测。

        没有框可跟，但仍要监视"视图是否发生了追踪不到的跳跃"：连续 8 tick（~130ms）
        剖面相关崩溃（score < 0.55，通常因为位移超出 ±211px 搜索窗）→ 置 _hf_lost_lock，
        下一轮低频分析强制重锚（OCR 会找出新视图里的命中）。静止时 score≈1.0 不置位。
        """
        if window_moved:
            self._hf_idle_profile = None
            self._hf_idle_region = None
            self._hf_idle_low_streak = 0
            return
        # 2026-11-12 延迟重构：消费探针采集线程的最新帧（region 戳在帧上）
        with self._probe_cap_lock:
            cap = self._probe_cap
        if cap is None:
            return
        frame, region, _cap_ts = cap
        prof = self._hf_profile_masked(frame)
        if self._hf_idle_profile is None or self._hf_idle_region != region:
            self._hf_idle_profile = prof
            self._hf_idle_region = region
            self._hf_idle_low_streak = 0
            return
        _dy_rows, score = anchor_mod._estimate_shift_1d(self._hf_idle_profile, prof, self._hf_max_steps)
        if score < self._hf_min_score:
            self._hf_idle_low_streak += 1
            if self._hf_idle_low_streak >= 8 and not self._hf_lost_lock:
                self._hf_lost_lock = True
                print("[hf] 0命中丢锁: 内容相关连续崩溃 → 强制重锚", flush=True)
        else:
            self._hf_idle_low_streak = 0
        # 2026-11-15 v34：0 命中时内容变化同样算活动（框滚出视野后也要全速率守着）。
        if score < 0.98:
            self._hf_last_activity_t = time.monotonic()
        self._hf_idle_profile = prof
        self._hf_idle_region = region

    def _track_scroll(self, window_moved: bool = False) -> None:
        """高频文档滚动跟随（~16ms）：窗口没动但文档在滚 → 框也要实时跟上。

        2026-11-20 03:20：**UIA 正在驱动滚动时，这里直接让路**。
        之前 UIA 平移 + 像素跟随同时作用于同一批框 → 位移被算了两次，
        框会比文字跑得快/来回摆（用户反馈"怪怪的"）。同一时刻只允许一个来源。

        做法：采阅读区中央一小块（~800x560，排除工具栏带与右侧滚动条），抹掉我们自己的
        框线/卡片，用**行均值剖面互相关**估出与上一 tick 的垂直位移，把 hits 与锚点刚性
        平移过去。小区域 BitBlt 只要 2-4ms，剖面是单次向量化均值，整个跟随 <5ms，
        塞得进 16ms 节拍。

        防遮盖（多探针）：中央区域被别的窗口挡住时剖面相关崩溃（score<0.8）、框会冻结；
        那时依次尝试左/右/底部条带候选，哪个还能采到就接管跟随；center 排在最前，
        不再被挡时会自然接管回来。

        与低频 _cycle 的分工：
          * 这里只做"全局刚性平移"（便宜、高频）；
          * 低频 reproject 拿到 pre_shift（我们已平移的量），剖面互相关量出的"总位移"
            减去它才是要补的量，再逐条模板精配把残差钉到像素级——不会二次平移。
        窗口在动（window_moved）时小区域跟着窗口走，剖面相关无意义 → 只重置基线不平移。
        """
        # 2026-11-20 03:22：UIA 正在按滚动条驱动时，像素跟随让路（避免位移被算两次 → 框比文字跑得快）
        if getattr(self, "_uia_scrolling", False) and getattr(self, "_uia_unit", None):
            return
        hits = self._current_hits()
        if not hits:
            # 2026-11-12：0 命中没有框可平移，但视图仍可能跳跃（翻页/跳选/快滚）——
            # 那种情况下下一轮 OCR 必须重锚（找出新内容的命中）。轻量内容级丢锁检查：
            # 连续 8 tick 相关崩溃 → 置丢锁标志，低频门强制重锚。
            self._hf_idle_check(window_moved)
            self._hf_prev_profile = None
            self._hf_prev_col = None
            self._hf_prev_region = None
            self._hf_base_time = 0.0
            self._hf_low_streak = 0
            return
        # 2026-11-19（用户需求：跟着滚轮同步翻滚）：滚轮一响就先把框推过去（≈0 延迟），
        # 下一帧的剖面相关只补残差（残差 = 实测量 − 已预测，见下方 _hf_pred_pending 扣除）。
        # 预测步长 = 学到的「一格像素数」× 格数；还没学到就先不动，只靠常规跟随。
        if self._wheel_delta_acc and hits:
            _d, self._wheel_delta_acc = self._wheel_delta_acc, 0
            # 2026-11-19（用户：不同缩放比例下滚动量不同，要自适应）：
            # 按「行距」分桶记忆每格的像素数——行距就是缩放级别的最佳代理（100%/150%/200%
            # 的行距各不相同）。命中桶就用桶里的值，没有就退回全局学习值。
            _pb = self._pitch_bucket()
            _n = self._notch_map.get(_pb, 0.0)
            if not _n:
                # 新缩放级别还没学：按「每格像素数与行距成正比」从旧值外推，第一串滚动就八九不离十
                _base = getattr(self, "_notch_px", 0.0)
                _ref = getattr(self, "_notch_ref_pitch", 0.0)
                _cur = float(getattr(self, "_ref_line_pitch", 0.0) or 0.0)
                _n = (_base * (_cur / _ref)) if (_base > 0 and _ref > 0 and _cur > 0) else _base
            if _n > 0:
                _pred = (_d / 120.0) * _n
                _pi = int(round(_pred))
                if _pi:
                    with self.lock:
                        self._hf_translate(hits, _pi, _pred, 0, 0.0)
                    self._hf_pred_pending += _pi
                    if os.path.exists(r"F:\fwwb\_hf_debug.flag"):
                        print(f"[wheel-pred] delta={_d} notch_px={_n:.0f} → 预平移 {_pi:+d}px（残差下一帧补）", flush=True)
        if window_moved:
            # 2026-11-15 v33：窗口位移由 _track_window 处理；但基线剖面是**内容特征**
            # （区域像素的行/列均值），与窗口的屏幕位置无关——区域跟着窗口走、内容不变时
            # 基线依然有效，相关量能测出**拖动期间发生的滚动**并让框实时补偿。
            # 旧逻辑每次窗口移动都重置基线 → 拖动期间的滚动永远不被补偿（用户 17:58 录屏：
            # 拖完窗框离文字 1-2 行，等 30 秒 OCR 重锚才归位）。区域**尺寸**变了（缩放/换探针）
            # 才在下方的 region 检查里重置；纯位置变化走正常相关路径。
            self._hf_low_streak = 0
            self._hf_lost_lock = False
        # 2026-11-12 延迟重构：消费探针采集线程的最新帧（region 戳在帧上，不用再查窗口）。
        # GDI ~16ms 固定开销在采集线程里，这里剖面+相关 ~3ms → HF 节拍真 60Hz。
        _s_t0 = time.perf_counter()
        with self._probe_cap_lock:
            cap = self._probe_cap
        _s_lock = time.perf_counter() - _s_t0
        if cap is None:
            return
        frame, region, _cap_ts = cap
        prof = self._hf_profile_masked(frame)
        col = self._hf_col_profile_masked(frame)  # 2026-11-12：水平轴
        # 2026-11-12 晚：缩放探测——每 5 tick 量一次行距，与上次全量分析的行距比，
        # 偏差 >3% 视为缩放 → 强制 OCR 重锚（刚性平移跟不了缩放），并重置基线。

        _s_prof = time.perf_counter() - _s_t0
        if self._hf_prev_profile is None:
            self._hf_prev_col = col
            # 注意：这里**不**清 _hf_lost_lock——drift-heal 清基线后 16ms 内就会走到这，
            # 若在此清标志，下一轮 cycle 的丢锁强制重锚就看不到了（exp45 实测）。
            self._hf_prev_profile = prof
            self._hf_prev_region = region
            self._hf_base_time = time.monotonic()
            return
        if self._hf_prev_region != region:
            # 观测区域变了。2026-11-15 v33：区分两种情况——
            #   * 尺寸变了（窗口缩放/探针切换）→ 内容尺度/位置关系变了，重置基线不平移；
            #   * 仅位置变了（窗口被拖动）→ 内容没变，保留基线，走下方相关路径
            #     （相关量测出拖动期间的滚动，框实时跟上；测不出时低分路径会兜底重置）。
            if (self._hf_prev_region[2], self._hf_prev_region[3]) == (region[2], region[3]):
                pass  # 纯位置变化 → 保留基线
            else:
                self._hf_prev_profile = prof
                self._hf_prev_col = col
                self._hf_prev_region = region
                self._hf_base_time = time.monotonic()
                return
        _s_c0 = time.perf_counter()
        dy_rows, score_y = anchor_mod._estimate_shift_1d(self._hf_prev_profile, prof, self._hf_max_steps)
        # 2026-11-12：快速滚动——窄窗（±96 行 ≈ ±211px）低分时，先用宽窗（±256 行 ≈ ±533px）
        # 重试一次再判“丢锁”：甩动/快滚的单 tick 位移可能超窄窗，宽窗能抓住（多付 0.2ms，
        # 只在低分 tick 付）。验收反馈“滚动不跟手”的一部分就是这个。
        if score_y < self._hf_min_score:
            dy_rows_w, score_y_w = anchor_mod._estimate_shift_1d(self._hf_prev_profile, prof, 256)
            if score_y_w > score_y + 0.05:
                dy_rows, score_y = dy_rows_w, score_y_w
        # 2026-11-12：水平轴（列剖面 NCC）——斜向拖窗/横向滚动时框不再只跟垂直分量。
        # 两轴分数取 min：任一轴对不上都不算“看得懂这次位移”。
        if self._hf_prev_col is not None and self._hf_prev_region == region:
            dx_rows, score_x = anchor_mod._estimate_shift_1d(self._hf_prev_col, col, self._hf_max_steps)
        else:
            dx_rows, score_x = 0, 1.0
        score = min(score_y, score_x)
        _s_corr = time.perf_counter() - _s_c0
        _sst = getattr(self, "_hf_scroll_stats", None)
        if _sst is None:
            _sst = [0.0, 0.0, 0.0, 0]
            self._hf_scroll_stats = _sst
        _sst[0] += _s_lock * 1000.0
        _sst[1] += _s_prof * 1000.0
        _sst[2] += _s_corr * 1000.0
        _sst[3] += 1
        row_px = region[3] / float(self._hf_rows)
        col_px = region[2] / float(self._hf_rows)
        dy_px = dy_rows * row_px
        dx_px = dx_rows * col_px
        now_t = time.monotonic()
        # 2026-11-20 02:25：大位移必须高置信才采纳——实测 score 0.53 时匹配出 -374px 的
        # 假位移（用户"乱跳"的直接来源）。一帧滚动的物理上限约 ±400px。
        if abs(dy_px) > 180.0 and score_y < 0.85:
            dy_px = 0.0
        if abs(dx_px) > 120.0 and score_x < 0.85:
            dx_px = 0.0
        # 扣掉刚才的滚轮预测：剖面量的是「内容真实位移」，框已经先走了一部分，
        # 只剩残差要补——不扣就会二次平移（过冲后又被 drift-heal 拉回，体感是"抖一下"）。
        # 注意：只在**新探针帧**上扣。同一帧重复处理时剖面没更新（dy≈0），
        # 若也去扣 pending，就会先弹回去再弹过来（一次可见抖动）。
        _new_frame = (_cap_ts != getattr(self, "_hf_frame_ts", 0.0))
        if _new_frame:
            self._hf_frame_ts = _cap_ts
        if _new_frame and self._hf_pred_pending:
            dy_px -= self._hf_pred_pending
            self._hf_pred_pending = 0.0
        # 学习「一格滚轮 ≈ 多少像素」：滚轮**发作期间累计**位移，停手 0.3s 后结算。
        # 2026-11-19：不能只看单帧——慢滚时一帧只动 1~2px，单帧阈值(3px)永远够不着，
        # 于是 notch_px 一直学不到、预测永远不启动。改成"累计整串滚轮的总位移 ÷ 总格数"。
        _wt = getattr(self, "_wheel_t", 0.0)
        _burst = (now_t - _wt) < 0.45
        if _burst and _new_frame:
            self._wheel_dy_acc = getattr(self, "_wheel_dy_acc", 0.0) + dy_px
        elif (not _burst) and getattr(self, "_wheel_notches", 0.0) and getattr(self, "_wheel_dy_acc", 0.0):
            _tot = -self._wheel_dy_acc
            _n_ = abs(self._wheel_notches)
            if _n_ >= 1 and abs(_tot) > 3.0:
                _est = abs(_tot) / _n_
                if 5.0 <= _est <= 260.0:
                    _prev_n = getattr(self, "_notch_px", 0.0)
                    self._notch_px = _est if _prev_n <= 0 else (0.6 * _prev_n + 0.4 * _est)
                    self._notch_ref_pitch = float(getattr(self, "_ref_line_pitch", 0.0) or 0.0)
                    # 按当前缩放的桶单独记一份（切换缩放级别立刻用对应的值）
                    _pb = self._pitch_bucket()
                    if not hasattr(self, "_notch_map"):
                        self._notch_map = {}
                    _pv = self._notch_map.get(_pb, 0.0)
                    self._notch_map[_pb] = _est if _pv <= 0 else (0.6 * _pv + 0.4 * _est)
                    if os.path.exists(r"F:\fwwb\_hf_debug.flag"):
                        print(f"[wheel-learn] 一格≈{self._notch_px:.0f}px（est={_est:.0f}, {_n_:.0f}格 {_tot:+.0f}px）", flush=True)
            self._wheel_notches = 0.0
            self._wheel_dy_acc = 0.0
            self._wheel_t = 0.0
        # 2026-11-12 漂移自愈①（扩到两轴）：微位移（|d|<2px）需更高置信（≥0.85）——探针区里
        # 光标闪烁/鼠标抖动会产生假的亚像素位移，0.55 阈值会把它们采纳并累积成慢漂移
        # （实测 ~2.5px/s，框缓缓下沉被裁剪区裁掉）；真滚动单 tick 位移大，仍按 0.55 采纳。
        dy_gate = self._hf_min_score if abs(dy_px) >= 2.0 else max(self._hf_min_score, 0.85)
        dx_gate = self._hf_min_score if abs(dx_px) >= 2.0 else max(self._hf_min_score, 0.85)
        eff_min = max(dy_gate, dx_gate)
        # 2026-11-19 动态定位修复①：**两轴分别判门**。
        # 旧逻辑 score=min(score_y,score_x) 一票否决——笔记本里正文列剖面几乎没有结构，
        # 纯纵向滚动时 score_x 常只有 0.4~0.7，把可信的纵向位移一起否掉 → hold → 框冻住，
        # 用户看到的正是「动态时定位不准/跟不上」。现在：纵向过门就吃纵向，横向过门才吃横向，
        # 只有两轴都不可信才 hold。横向天然难（文字是横排），门限保持高，宁可不跟也不错跟。
        dy_px_raw, dx_px_raw = dy_px, dx_px   # 未过门的原始位移（大跳跃检测要用）
        ok_y = score_y >= dy_gate
        ok_x = score_x >= dx_gate
        if not ok_y:
            dy_px = 0.0
        if not ok_x:
            dx_px = 0.0
        accept = ok_y or ok_x
        score_conf = score_y if ok_y else score_x
        # 2026-11-15 v34：内容活跃度检测（驱动采集线程速率，见 _probe_cap_loop）——
        # score<0.98 或位移≥0.5px 即算「内容变了」。替代旧的「发生平移才算活动」判据。
        if score < 0.98 or abs(dy_px) >= 0.5 or abs(dx_px) >= 0.5:
            self._hf_last_activity_t = now_t
        # 2026-11-15 v34 临时调试（F:\fwwb\_hf_debug.flag 存在时启用）：每到一个新探针帧
        # 打印位移/分数/决策，用于复现「滚动跟不上」时看相关到底在做什么。
        if _cap_ts != getattr(self, "_hf_last_seen_ts", 0.0):
            self._hf_last_seen_ts = _cap_ts
            if os.path.exists(r"F:\fwwb\_hf_debug.flag"):
                print(f"[hf-dbg] dy={dy_px:+.2f} dx={dx_px:+.2f} sy={score_y:.2f} sx={score_x:.2f} "
                      f"lead={getattr(self, '_hf_lead', 0)} frac={self._hf_frac:+.2f} "
                      f"{'trans' if accept else 'hold'}", flush=True)
        if accept:
            # 相关可信（内容在动或在静止）：位移进亚像素累加器（<0.5px 也先攒着，
            # 满了才平移框，消除整数量化的“回跳”），基线更新为本帧，低分计数清零。
            # 2026-11-12：阈值降到 0.55（_hf_min_score）——快速滚动时分数下降但方向仍可信，
            # 框刚性实时跟着动；低频 re-anchor 负责纠偏残差。
            if score_conf < 0.80:
                _now_log = time.monotonic()
                if _now_log - getattr(self, "_hf_med_log_t", 0.0) > 0.5:
                    self._hf_med_log_t = _now_log
                    print(f"[hf] 快速跟随: dy={dy_px:+.0f}px score={score:.2f}（中置信跟随）", flush=True)
            # 注意：静止时 dy≈0 也走这里（score≈1.0）——不能当“低分”处理，
            # 否则会在候选探针之间来回切（exp29 实测的抖动）。
            # 漂移自愈①续：亚像素位移噪声地板——2026-11-15 v34 按置信分级：
            #   score≥0.90（画面几乎没变、位移可信）→ 0.03px：慢滚的每帧位移（12.5Hz 下
            #   0.02-0.1px）得以进累加器，框能跟上慢速滚动（旧固定 0.2px 把它们全丢了 →
            #   「滚动跟不上」的另一半根因）；
            #   其余（0.55-0.90）→ 维持 0.2px：光标闪烁/鼠标抖动的假位移继续被拒。
            # 2026-11-20 01:30：微位移地板取消——慢滚每帧 0.02~0.1px，被 0.2px 地板全丢掉，
            # 就是"慢慢滚时不跟"的根因。噪声由抗漂移衰减（90 tick ×0.9）兜底。
            _floor = 0.05     # 2026-11-20 02:18：回到 0.05，抑制亚像素噪声累积成跳变
            if abs(dy_px) >= _floor:
                self._hf_frac += dy_px
            if abs(dx_px) >= _floor:
                self._hf_frac_x += dx_px
            # 2026-11-15 v34 防漂移：连续 90 tick（~1.5s）位移极小且分数极高（纯噪声态）时，
            # 累加器衰减一次（×0.9）——慢抖动不会攒成漂移；真慢滚持续补给累加器，不受影响。
            if score_conf >= 0.97 and abs(dy_px) < 0.03 and abs(dx_px) < 0.03:
                self._hf_quiet_n = getattr(self, "_hf_quiet_n", 0) + 1
                if self._hf_quiet_n >= 90 and self._hf_quiet_n % 90 == 0:
                    self._hf_frac *= 0.9
                    self._hf_frac_x *= 0.9
            else:
                self._hf_quiet_n = 0
            dy_i = int(round(self._hf_frac))
            dx_i = int(round(self._hf_frac_x))
            # 2026-11-19 动态定位修复②：延迟补偿（有限外推）。
            # 探针帧有 20~40ms 年龄（采集线程节奏 + 剖面/相关耗时），框只能跟到"上一帧的内容"；
            # 快速滚动时这段延迟就是几十像素的可见滞后（用户说的「动态时定位不准」）。
            # 用平滑速度 v 做外推：lead = v × 帧龄，夹在 ±10px；速度归零时 lead 归零
            # （停止滚动后不会有残留过冲）。lead 只叠加到这次平移上，不进漂移累加器。
            _lead_delta = 0
            try:
                _dt_f = max(0.004, now_t - getattr(self, "_hf_prev_cap_ts", now_t))
                _v_now = dy_px / _dt_f
                self._hf_vel_y = 0.65 * getattr(self, "_hf_vel_y", 0.0) + 0.35 * _v_now
                _age = max(0.0, now_t - _cap_ts)
                _lead_target = int(round(max(-10.0, min(10.0, self._hf_vel_y * min(_age, 0.05)))))
                _lead_delta = _lead_target - getattr(self, "_hf_lead", 0)
                self._hf_lead = _lead_target
            except Exception:
                _lead_delta = 0
            self._hf_prev_cap_ts = now_t
            if dy_i or dx_i or _lead_delta:
                self._hf_frac -= dy_i
                self._hf_frac_x -= dx_i
                self._hf_translate(hits, dy_i + _lead_delta, dy_px, dx_i, dx_px)
                self._hf_drift_accum += dy_i
                self._hf_drift_accum_x += dx_i
                # 2026-11-15 v34.3：记录本次被接受的位移（时刻/像素/置信）——drift-heal 的
                # 置信度门用它区分「真滚动」与「噪声攒漂移」（见 drift-heal 处注释）。
                _mh = getattr(self, "_hf_move_hist", None)
                if _mh is None:
                    _mh = []
                    self._hf_move_hist = _mh
                _mh.append((now_t, dy_i, score))
                if len(_mh) > 60:
                    _mh.pop(0)
                self._hf_lost_lock = False  # 框在动 → 锁是好的
                self._hf_last_track_t = now_t  # 2026-11-12：活跃跟踪时刻（遮挡防抖用）
                # 2026-11-12 验收修复：遮挡基线同步平移同样的量（滚动=刚性平移）。
                # 原来基线钉在上次分析的内容上，滚动时当前画面和基线失配 → 误判“被遮挡”
                # → 框消失又回来（用户原话：“滚动的时候框消失又回来”）。平移后：
                # 滚动=基线跟着走（分数保持高）；真遮挡=内容被换（分数掉）→ 判定不混淆。
                if self._occ_baseline_prof is not None and self._occ_baseline_region is not None:
                    _rh = self._occ_baseline_region[3] / float(self._hf_rows)
                    if _rh > 0:
                        _osh = int(round(dy_i / _rh))
                        if _osh:
                            import numpy as _np
                            self._occ_baseline_prof = _np.roll(self._occ_baseline_prof, _osh)
            self._hf_prev_profile = prof
            self._hf_prev_col = col
            self._hf_prev_region = region
            self._hf_base_time = now_t
            self._hf_low_streak = 0
        elif max(score_y, score_x) >= self._hf_min_score:
            # 漂移自愈①：分数尚可但微位移置信不足——只更新基线、不平移（也不算被遮盖）。
            self._hf_prev_profile = prof
            self._hf_prev_col = col
            self._hf_prev_region = region
            self._hf_base_time = now_t
            self._hf_low_streak = 0
        else:
            # score < 0.80：被遮盖（别的窗口盖住区域）或位移超出搜索窗。
            # 先保持旧基线（位移可能只是暂时低于门槛，下一 tick 相关会回来）；
            # 连续 8 个 tick（~130ms）仍低分 → 尝试其它候选，
            # 通过“文档可见性验证”的接管（基线用当前帧重建，下一 tick 起恢复跟随）。
            # 2026-11-15 v34.1：大跳跃采纳——滚轮单 notch/翻页是**多行位移**（≥60px/帧）。
            # 行均值剖面在多行位移下天然低分（各行文字墨迹图案不同，NCC 峰被行周期性
            # 稀释；实测 168px 跳跃 score 仅 0.37），0.55/0.85 门限对它全部太严 →
            # “hold” → 探针切换 → 基线用跳后帧重建 → 位移彻底丢失（用户「滚动跟不上」
            # 的根因：文字跳走了、框原地不动，直到下次 OCR 重锚才回来）。
            # 判据：基线冻结、跳后帧连续 4 tick 量出同一位移（偏差 ≤25% 且 ≤15px）→
            # 是真跳跃不是遮挡 → 采纳中位位移做一次平移、基线用当前帧重建；低频逐条
            # 精配（模板=文字本身）400ms 内精修残差。
            if abs(dy_px_raw) >= 60.0 and score_y >= 0.30:
                hist = getattr(self, "_hf_jump_hist", None)
                if hist is None:
                    hist = []
                hist.append(dy_px_raw)
                if len(hist) > 6:
                    hist = hist[-6:]
                if len(hist) >= 4:
                    ref = hist[0]
                    if all(abs(v - ref) <= max(15.0, 0.25 * abs(ref)) for v in hist):
                        med = sorted(hist)[len(hist) // 2]
                        dy_i = int(round(med))
                        self._hf_translate(hits, dy_i, med, 0, 0.0)
                        self._hf_jump_hist = []
                        # 2026-11-15 v34.3：大跳跃采纳后框已离开旧 OCR 位置——清零漂移累加器
                        # 与位移史，并给 drift-heal 2s 宽限（等 OCR 重锚更新参照位置），
                        # 防止它把刚采纳的跳跃又拉回旧位置。
                        self._hf_drift_accum = 0.0
                        self._hf_drift_accum_x = 0.0
                        self._hf_move_hist = []
                        self._hf_lead = 0
                        self._hf_vel_y = 0.0
                        self._drift_heal_cd = now_t + 2.0
                        self._hf_low_streak = 0
                        self._hf_last_activity_t = now_t
                        self._hf_last_track_t = now_t
                        print(f"[hf] 大跳跃: {med:+.0f}px 采纳（score {score:.2f}）— 一次性平移+基线重建", flush=True)
                        self._hf_prev_profile = prof
                        self._hf_prev_col = col
                        self._hf_prev_region = region
                        self._hf_base_time = now_t
                        return
                self._hf_jump_hist = hist
            else:
                self._hf_jump_hist = []
            self._hf_low_streak += 1
            if self._hf_low_streak >= 8:
                # 2026-11-12 延迟重构：探针帧来自采集线程，候选探针区域所需的窗口几何现场查
                hwnd2 = self._last_target[0] if self._last_target else 0
                info2 = winapi.window_info(hwnd2) if hwnd2 else None
                if info2 is not None and not info2.iconic:
                    cx, cy = info2.client_origin
                    cw, ch = info2.client_size
                    toolbar = roi_mod.toolbar_band_px(
                        info2,
                        self.settings.monitor.toolbar_band_ratio,
                        self.settings.monitor.toolbar_band_max_px,
                        self.settings.monitor.toolbar_band_min_px,
                    )
                    alt = self._hf_try_alt_probe(cx, cy, cw, ch, toolbar)
                else:
                    alt = None
                if alt is not None:
                    name, alt_prof, alt_region = alt
                    old_name = self._hf_probe
                    self._hf_probe = name
                    self._hf_prev_profile = alt_prof
                    self._hf_prev_col = None  # 2026-11-12：新区域的列基线下一 tick 重建
                    self._hf_prev_region = alt_region
                    self._hf_base_time = now_t
                    self._hf_low_streak = 0
                    self._hf_lost_lock = True  # 低分期间框没跟上 → 交给低频重锚
                    print(f"[hf] 探针: {old_name} → {name}（原探针 score {score:.2f}，疑似被遮盖；下一帧起恢复跟随）", flush=True)
                else:
                    # 都不可用 → 重建基线，不动框（与原来一致）
                    self._hf_prev_profile = prof
                    self._hf_prev_col = col
                    self._hf_prev_region = region
                    self._hf_base_time = now_t
                    self._hf_low_streak = 0
                    self._hf_lost_lock = True  # 丢锁：框停在旧位置，等低频重锚

    def _line_pitch(self, frame) -> float:
        """从全帧行剖面估文档行距（px）：暗段=文字行，**按厚度过滤**（≥3 带才算文字行，
        框线只有 1 带左右），取相邻行中心间距的中位数。

        2026-11-12 晚：缩放检测用（挂在低频 cycle 上，400ms 一次——缩放是慢操作，
        不需要 60Hz）。放大/缩小是**缩放变换**——文字位置非线性地变，刚性平移
        （窗口跟随/滚动跟随）表示不了它，唯一正确的响应是全量 OCR 重锚；但细缩放
        落在指纹「与上次分析一致」容差里不触发重扫 → 框与文字越漂越远（用户报
        「放大缩小都会错位」）。行距对缩放一阶敏感，拿它当探测器。

        为什么用全帧而不是探针小区域：探针区（560px）里文字行太少，遮罩后更稀疏，
        中位数在 3-5 个样本上抖动 ±19%（exp86 实测 39→31.5 误触发）；全帧 1200px 有
        30+ 个行间距样本，中位数稳定 ±2%。厚度过滤解决框线混入（31px 量出 8px 的坑）。
        """
        if frame is None:
            return 0.0
        import numpy as np
        try:
            src = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 4)
        except (ValueError, AttributeError):
            return 0.0
        lum = (0.114 * src[:, :, 0] + 0.587 * src[:, :, 1] + 0.299 * src[:, :, 2]).mean(axis=1)
        rows = 256
        band = max(1, frame.height // rows)
        h2 = band * rows
        if h2 > frame.height:
            rows, band, h2 = frame.height, 1, frame.height
        if h2 <= 0:
            return 0.0
        p = lum[:h2].reshape(rows, band).mean(axis=1).astype(np.float32)
        if p.size < 64:
            return 0.0
        med = float(np.median(p))
        dark = p < (med - 8.0)
        # 暗段（start, end）：不预筛厚度——框线（1-2 带）和它紧贴的文字行（3-6 带）
        # 是同一个「行+装饰」簇，先全收进来再合并（exp87 实测：预筛厚度会把行距
        # 中位数拉到 9px——行与框线的间距）
        segs = []
        start = None
        for i, d in enumerate(dark):
            if d and start is None:
                start = i
            elif not d and start is not None:
                segs.append((start, i))
                start = None
        if start is not None:
            segs.append((start, len(p)))
        if len(segs) < 3:
            return 0.0
        # 合并：相邻暗段间隔 < 8 带（≈37px）视为同一簇（文字行+它的框线/底色装饰）
        merged = []
        for s, e in segs:
            if merged and s - merged[-1][1] < 8:
                merged[-1][1] = e
            else:
                merged.append([s, e])
        centers = [(s + e) / 2.0 for s, e in merged]
        diffs = np.diff(centers)
        diffs = diffs[(diffs > 4.0) & (diffs < 200.0)]
        if diffs.size < 3:
            return 0.0
        return float(np.median(diffs))

    def _line_pitch_region(self, frame, region) -> float:
        """2026-11-15（v24）：在帧的子区域上测行距（region 与 frame.rect 同坐标系）。

        行距基准与重锚时的「编辑 vs 缩放」判定必须**同一区域**测量：分析帧可能是
        整页（含 ribbon/样式面板），常规轮是裁剪区——整页帧行距（37px）与裁剪区
        （25.5px）直接比会误判缩放 → 清框（闪烁）。基准统一测「阅读区」（OCR 行
        并集），现值统一测存储裁剪区——同区域才可比。交集太小返回 0.0（不定，
        调用方按稳定处理）。
        """
        if frame is None or region is None:
            return 0.0
        fx0, fy0 = frame.rect[0], frame.rect[1]
        ix0 = max(fx0, int(region[0])); iy0 = max(fy0, int(region[1]))
        ix1 = min(fx0 + frame.width, int(region[2])); iy1 = min(fy0 + frame.height, int(region[3]))
        if ix1 - ix0 < 300 or iy1 - iy0 < 300:
            return 0.0
        import numpy as np
        try:
            src = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 4)
        except (ValueError, AttributeError):
            return 0.0
        sx0, sy0 = ix0 - fx0, iy0 - fy0
        crop = src[sy0:sy0 + (iy1 - iy0), sx0:sx0 + (ix1 - ix0)]
        sub = capture.Frame(crop.tobytes(), crop.shape[1], crop.shape[0], (ix0, iy0, ix1, iy1), 0.0)
        return self._line_pitch(sub)

    def _page_corner(self, frame):
        """缩放变换原点（frame 坐标）：(帧中心 x, 页面顶边 y)。返回 (x, y) 或 None。

        2026-11-12 深夜 v2：原来取「页面左上角」，但 ROI 是窗口中央裁剪——
        页面左边/顶边常常在 ROI 之外（全屏时页面居中，ROI 只盖到页面中段），
        角点永远不可见。改用**帧中心 x**（ROI 在页面水平范围内，中心必在页面上）
        + **页面顶边 y**（首个白色占比>0.5 的行）。相似变换以页面上任一定点为
        原点都对——只需两帧的原点是同一物理点：页面顶边在页面坐标系里固定，
        满足条件。页面顶边滚出画面（深度滚动）时 y 退化为 0（frame 顶边，仍在
        页面上），误差=滚动偏移×(ratio-1)，随后 OCR 精修兜底。
        找不到白色行（整帧都不是页面）→ None。
        """
        if frame is None:
            return None
        import numpy as np
        try:
            src = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 4)
        except (ValueError, AttributeError):
            return None
        white = (src[:, :, 0] >= 250) & (src[:, :, 1] >= 250) & (src[:, :, 2] >= 250)
        row_frac = white.mean(axis=1)
        cand = np.where(row_frac > 0.5)[0]
        if cand.size == 0:
            return None
        top = int(cand[0])
        return (frame.width // 2, top)

    def _zoom_transform_or_reanchor(self, frame, rx, ry, ref_pitch, cur_pitch) -> None:
        """缩放响应（2026-11-12 深夜）：先做**即时仿射变换**（毫秒级），再派 OCR 精修。

        缩放是相似变换，页面上任一定点都可当原点；WPS 缩放锚定页面左上角，
        它是跨帧最稳定的定点。公式：new = C_new + (old - C_ref) × ratio，
        ratio = cur_pitch / ref_pitch（行距对缩放一阶敏感，当缩放比用）。

        变换立即作用到所有框（用户看到框跟着缩放走，不再有 3-5 秒漂移瞬态）；
        随后强制一轮 OCR 做像素级精修（变换有量化误差+角点检测 ±2px 误差）。
        原点不可见（深度滚动把页面顶边滚出画面）时退回传统 OCR 重锚。
        """
        # 2026-11-20：COM 缩放轮询已接管（见 _zoom_poll_loop / _apply_zoom_ratio）。
        # 行距比例在缩放瞬间会测到非文字区域（实测 20.8→56.5、29.2→158.3），
        # 不可信；此路径只保留给 COM 不可用时的兜底。
        if getattr(self, "_zoom_com_ok", False):
            return
        ratio = cur_pitch / ref_pitch
        # 2026-11-13 v12：ratio 钳制——pitch 基线损坏时（实测 5300px 垃圾值）ratio 会爆炸
        # （770 倍），把框坐标乘上去直接甩出屏幕。合法缩放最大 100%→500%=5 倍，
        # 考虑 pitch 测量误差取 0.4..2.5 足够；超界就跳过变换、退回 OCR 重锚（安全兜底）。
        if not (0.4 <= ratio <= 2.5):
            print(f"[zoom-xform] ratio={ratio:.3f} 超出 0.4..2.5（pitch {ref_pitch:.1f}->{cur_pitch:.1f}）"
                  f"→ 跳过即时变换，直接 OCR 重锚", flush=True)
            self._force_next_analyze = True
            self.tracker._last_analyzed_signature = None
            return
        ref_corner = getattr(self, "_ref_page_corner", None)   # 客户端坐标
        cur_corner = self._page_corner(frame)                  # frame 坐标
        if ref_corner is not None and cur_corner is not None:
            cx0, cy0 = ref_corner
            cx1, cy1 = cur_corner[0] + rx, cur_corner[1] + ry
            with self.lock:
                hits = self._current_hits()
                for h in hits:
                    x0, y0, x1, y1 = h.rect
                    h.rect = (int(round(cx1 + (x0 - cx0) * ratio)),
                              int(round(cy1 + (y0 - cy0) * ratio)),
                              int(round(cx1 + (x1 - cx0) * ratio)),
                              int(round(cy1 + (y1 - cy0) * ratio)))
                for a in self.anchors.anchors.values():
                    x0, y0, x1, y1 = a.rect
                    a.rect = (int(round(cx1 + (x0 - cx0) * ratio)),
                              int(round(cy1 + (y0 - cy0) * ratio)),
                              int(round(cx1 + (x1 - cx0) * ratio)),
                              int(round(cy1 + (y1 - cy0) * ratio)))
                    a.state = "reprojected"
                self._set_hits(hits)
            self._ref_line_pitch = cur_pitch
            self._ref_page_corner = (cx1, cy1)
            # 内容版面变了 → HF 基线作废；位置绝对重设 → 速度前导作废
            self._hf_prev_profile = None
            self._hf_prev_region = None
            self._hf_prev_col = None
            self._hf_pre_dx = 0.0
            self._hf_pre_dy = 0.0
            self._win_vel = [0.0, 0.0]
            self._win_lead = [0.0, 0.0]
            self._win_stop_n = 0
            print(f"[zoom-xform] 即时变换 ratio={ratio:.3f} 原点({cx0},{cy0})->({cx1},{cy1}) "
                  f"{len(hits)} 条 → 下一轮 OCR 精修", flush=True)
            self._last_zoom_xform_t = time.monotonic()
            self._force_next_analyze = True
            self.tracker._last_analyzed_signature = None
        else:
            self._force_next_analyze = True
            self.tracker._last_analyzed_signature = None
            print(f"[zoom-xform] 行距 {ref_pitch:.1f}->{cur_pitch:.1f}px 但页面角点不可见 "
                  f"→ 直接 OCR 重锚", flush=True)

    def _ncc_reposition_all(self, frame) -> int:
        """2026-11-15 v33：「全局平移说不清」时的逐框 NCC 重定位。

        滚动/重排/拖动残量让单条文字行离开原位几十到几百 px：全局剖面相关解释不了
        （平移说不清），±32px 精配窗也抓不住 → 框停在旧位置，离文字 1-2 行，只能干等
        7-30 秒的 OCR 重锚（用户 17:58 录屏的核心抱怨）。

        这里对每个有模板的锚点做两级 NCC 搜索（粗 ±150px 步长 8 → 细 ±12px 步长 2），
        把每条框钉回它自己的文字行：分数 ≥0.72 采纳；模板对不上（换文档/文字被编辑）
        则保持原位，等 OCR 替换。全量 12 条约 0.6s，只在「说不清」的罕见时刻付。
        返回重定位的框数。
        """
        if frame is None or not self.anchors.anchors:
            return 0
        try:
            gray = anchor_mod.to_gray(frame)
            gray_ds = anchor_mod.downsample2(gray)
        except Exception:
            return 0
        # 锚点 rect 与 frame 同坐标系（child 模式=客户区，普通=屏幕）→ 原点取 frame 自身
        try:
            roi = (frame.rect[0], frame.rect[1])
        except (AttributeError, IndexError, TypeError):
            roi = (0, 0)
        moved = 0
        with self.lock:
            hits = self._current_hits()
            for h in hits:
                anchor = self.anchors.anchors.get(h.hit_id)
                if anchor is None or anchor.template is None:
                    continue
                x0, y0, x1, y1 = anchor.rect
                w, hh = x1 - x0, y1 - y0
                if w < 8 or hh < 8:
                    continue
                cx = (x0 + x1) / 2.0 - roi[0]
                cy = (y0 + y1) / 2.0 - roi[1]
                mx, my, ms = anchor_mod.ncc_two_stage(
                    gray_ds, anchor_mod.downsample2(anchor.template),
                    cx, cy, margin=150, threshold=0.72)
                if ms >= 0.72:
                    anchor.rect = (mx + roi[0], my + roi[1],
                                   mx + roi[0] + w, my + roi[1] + hh)
                    anchor.state = "reprojected"
                    anchor.score = max(anchor.score, ms)
                    h.rect = anchor.rect
                    moved += 1
            if moved:
                self._set_hits(hits)
        if moved:
            print(f"[ncc-reanchor] 全局平移说不清 → 逐框 NCC 把 {moved} 条钉回自己的文字行", flush=True)
        return moved

    # ------------------------------------------------------------------ 对齐遥测（2026-11-13 新方法）
    def _tel_flush(self) -> None:
        if not self._tel_buf:
            return
        try:
            with open(self._tel_file, "a", encoding="utf-8") as fh:
                for ln in self._tel_buf:
                    fh.write(ln + "\n")
            self._tel_buf = []
            self._tel_last_flush = time.monotonic()
        except Exception:
            pass

    def _telemetry_tick(self, win_dx, win_dy) -> None:
        """60Hz 对齐遥测：量「框中心 vs 它应当包住的文本行中心」的**同帧静态偏移**。

        与旧方法（外部 49fps 录像 + 帧间差分）的区别：
          * 在覆盖层自己的 HF 线程里、用它自己的采集帧——采样率=渲染率，无混叠；
          * 量的是**位置**不是**速度差**——静止错位、渐进错位、滞后全都能抓到；
          * 对每个框：在当帧里找框中心 ±25px 内最暗的一行（= 该行文字的中心行），
            offset = 框中心行 − 文字行中心行。>8px 即肉眼可见错位。
        只测落在探针区域内的框（探针是中央 800x560，覆盖文档中部——用户看的主战场）。
        """
        with self._probe_cap_lock:
            cap = self._probe_cap
        if cap is None:
            return
        frame, region, ts = cap
        if self.child_mode:
            # 2026-11-15 子窗口模式：region 是屏幕坐标，框中心是客户区坐标 → 先转同一空间
            wo = self._last_client_origin
            if wo:
                region = (region[0] - wo[0], region[1] - wo[1], region[2], region[3])
        rx, ry, rw, rh = region
        try:
            import numpy as np
            src = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 4)
            lum = src[:, :, :3].astype(np.float32).mean(axis=2)
        except Exception:
            return
        with self.lock:
            hits = self._current_hits()
        now = time.monotonic()
        for h in hits:
            bx0, by0, bx1, by1 = h.rect
            bcx = (bx0 + bx1) / 2.0
            bcy = (by0 + by1) / 2.0
            px = bcx - rx
            py = bcy - ry
            if px < 4 or py < 4 or px > rw - 4 or py > rh - 4:
                continue
            half_w = max(60, (bx1 - bx0) // 2 + 20)
            x0 = int(max(0, px - half_w))
            x1 = int(min(rw, px + half_w))
            y0 = int(max(0, py - 30))
            y1 = int(min(rh, py + 30))
            strip = lum[y0:y1, x0:x1]
            if strip.size == 0:
                continue
            # 2026-11-13 改进：用「墨水重心」代替「最暗行」——最暗行在相邻行间来回跳
            # （静止时实测 off 在 -24..+25 摆动），重心是加权平均，稳定得多。
            # 框若正确包住它的文字（单行或跨行），框中心 ≈ 框内全部墨水的质心 → off≈0；
            # 框偏上 N px → 墨水质心在框中心下方 N px → off=-N。
            row_dark = 255.0 - strip.mean(axis=1)
            ys = np.arange(len(row_dark), dtype=np.float32)
            # 2026-11-13 v5：质心也改用「框内墨水」（框矩形 ±4px），与 tm/bm 同源。
            # 旧版质心用整个 ±30px strip 的墨水——单行框（bh~23）上下各多 ~17px 会捞到
            # 相邻行墨水，把质心拉偏（实测 保密范围/自动续约 恒定 +9px 假象）；多行框自占满 strip 不受影响。
            # 框内质心不受邻行干扰，off 回归真实框-文对齐。
            bh_half = (by1 - by0) / 2.0
            box_lo_t = max(0, int(py - bh_half) - y0 - 4)
            box_hi_t = min(len(row_dark), int(py + bh_half) - y0 + 4)
            in_box_mask = (ys >= box_lo_t) & (ys < box_hi_t)
            ink = np.where((row_dark > 8.0) & in_box_mask, row_dark, 0.0)
            mass = float(ink.sum())
            if mass < 40.0:
                continue  # 框内几乎没有文字
            centroid = float((ys * ink).sum() / mass)
            c = int(py) - y0
            offset = c - centroid
            # 2026-11-13 改进③：框-文本边距不对称（用户能直接感知的「一边贴字一边空」）。
            # 框正确包住文字时：上边距≈下边距≈3-5px（padding）；框偏上 N px → 上边距+N、下边距-N。
            # 2026-11-13 v4：用「框内墨水」（框矩形 ±4px 内的墨行）而非整个 strip 的 min/max——
            # strip ±30 会捞到相邻行（标题/下一段），把边距测成负的假象。
            row_frac_t = (strip < 150.0).mean(axis=1)
            in_box_rows = np.where(in_box_mask & (row_frac_t > 0.008))[0]
            if in_box_rows.size:
                top_m = (y0 + float(in_box_rows.min())) - (py - bh_half)
                bot_m = (py + bh_half) - (y0 + float(in_box_rows.max()))
            else:
                ink_rows = np.where(row_dark > 10.0)[0]
                if ink_rows.size:
                    top_m = (y0 + float(ink_rows.min())) - (py - bh_half)
                    bot_m = (py + bh_half) - (y0 + float(ink_rows.max()))
                else:
                    top_m = bot_m = -99.0
            # 2026-11-19：补上**水平**对齐量——旧版只测纵向质心，横向偏移（框整体偏左/偏右，
            # 用户截图里「框从文字左缘外面开始、右端又切在句子中间」就是这个）完全测不到。
            # 做法：框内列投影的墨水重心 vs 框中心，xoff>0 表示框比文字偏左。
            xoff = 0.0
            try:
                bx_half = (bx1 - bx0) / 2.0
                # 只用框自身覆盖的行做列投影（in_box_mask）——否则 ±30px 的条带会把相邻段落
                # 的墨水也算进去，横向重心被拉偏上百像素（实测 xoff=-188 的假值）。
                rows_sel = strip[in_box_mask] if in_box_mask.any() else strip
                cols = 255.0 - rows_sel.mean(axis=0)
                xs = np.arange(len(cols), dtype=np.float32)
                c_lo = max(0, int(px - bx_half) - x0 - 4)
                c_hi = min(len(cols), int(px + bx_half) - x0 + 4)
                col_mask = (xs >= c_lo) & (xs < c_hi)
                col_ink = np.where((cols > 8.0) & col_mask, cols, 0.0)
                c_mass = float(col_ink.sum())
                if c_mass > 40.0:
                    _xo = (px - x0) - float((xs * col_ink).sum() / c_mass)
                    # 只信「小偏移」：|xoff| 过大说明框根本不在它的文字上（或列投影被污染），
                    # 交给 OCR 重锚，绝不拿它去横向推框。
                    xoff = _xo if abs(_xo) <= 60.0 else 0.0
            except Exception:
                xoff = 0.0
            self._tel_buf.append(json.dumps({
                "t": round(now, 4), "ts": ts, "wd": win_dx, "wy": win_dy,
                "fa": round((now - ts) * 1000.0, 1),
                "hit": h.risk_name, "bcy": round(bcy, 1),
                "bh": int(by1 - by0), "mass": round(mass, 0),
                "off": round(offset, 1), "xoff": round(xoff, 1),
                "tm": round(top_m, 1), "bm": round(bot_m, 1),
            }, ensure_ascii=False))
            # 2026-11-15 v34：缓存每框最新对齐（_static_align_fix 静止自校正消费）。
            if getattr(self, "_tel_latest", None) is None:
                self._tel_latest = {}
            self._tel_latest[h.risk_name] = (offset, mass, now, xoff)
            # v34.2 调试：nudge 目标 vs 实测（定位“nudge 被还原”问题）
            _nl = getattr(self, "_nudge_last", None)
            if _nl and os.path.exists(r"F:\\fwwb\\_hf_debug.flag"):
                _t = _nl.get(h.risk_name, 0.0)
                if now - _t < 3.0:
                    print(f"[nudge-chk] {h.risk_name}: 实测bcy={bcy:.1f} off={offset:+.1f} (nudge 后 {now - _t:.1f}s)", flush=True)
        if len(self._tel_buf) >= 60 or (now - self._tel_last_flush) > 1.0:
            self._tel_flush()

    def _geom_watch(self) -> None:
        """窗口客户区**尺寸**变化 → 旧框作废并强制重扫（2026-11-20 00:45）。

        最大化/还原/拖拽改大小会让文档重新排版（行宽、折行位置全变），
        此时任何"平移跟随"都是错的。实测：全屏 7900 框像素 → 只剩 3084，且位置错。
        处理：尺寸差 >8px → 清框（宁缺勿错）+ 强制重分析，3 秒内不叠加纠偏。
        """
        now = time.monotonic()
        if now - getattr(self, "_gw_t", 0.0) < 0.3:
            return
        self._gw_t = now
        tgt = getattr(self, "_last_target", None)
        if not tgt:
            return
        try:
            info = winapi.window_info(tgt[0])
        except Exception:
            return
        if info is None:
            return
        cur = (int(info.client_size[0]), int(info.client_size[1]))
        prev = getattr(self, "_gw_size", None)
        self._gw_size = cur
        if prev is None or cur == prev:
            return
        if abs(cur[0] - prev[0]) <= 8 and abs(cur[1] - prev[1]) <= 8:
            return
        print(f"[geom] 客户区尺寸 {prev} → {cur}（重排版）→ 保留旧框（等比缩放），强制重扫替换", flush=True)
        self._geom_dirty_until = now + 3.0
        try:
            hits = self._current_hits()
            if hits and prev[0] > 0 and prev[1] > 0:
                # 2026-11-20：不再立即清框（v26 哲学：位置/尺寸略有偏差也好过消失）。
                # 重排版近似布局的等比变换：先按客户区比例缩放所有框（含关键词标注），
                # 保持可见；强制重扫的结果（~2.5s）到达后整体替换。
                sx = cur[0] / prev[0]
                sy = cur[1] / prev[1]
                for hh in hits:
                    _x, _y, _w, _ht = hh.rect
                    hh.rect = (int(_x * sx), int(_y * sy), int(_w * sx), int(_ht * sy))
                    for _mk in hh.marks:
                        _mr = _mk.get("rect")
                        if _mr:
                            _mk["rect"] = (int(_mr[0] * sx), int(_mr[1] * sy), int(_mr[2] * sx), int(_mr[3] * sy))
                self._set_hits(hits)
            else:
                self._set_hits([])
            self._last_ocr_hits = []
            self._doc_cal = None if hasattr(self, "_doc_cal") else None
        except Exception:
            self._set_hits([])
        self._force_next_analyze = True

    def _box_size_guard(self) -> None:
        """2026-11-20 03:50：**防止框越缩越小**。

        实测：滚动/重定位若干轮后，框高度会逐轮缩水（仿射/重配把缩放因子一点点累积）。
        这里用上一次 OCR 的框高作基准：当前中位高与基准偏离超过 25% 就整体恢复高度，
        只改高度不动位置（位置由 UIA/跟随负责）。
        """
        try:
            now = time.monotonic()
            if now - getattr(self, "_bsg_t", 0.0) < 2.0:
                return
            hits = self._current_hits()
            base = getattr(self, "_last_ocr_hits", None)
            if not hits or not base:
                return
            cur_h = sorted(max(4, h.rect[3] - h.rect[1]) for h in hits)
            ref_h = sorted(max(4, h.rect[3] - h.rect[1]) for h in base)
            ch = cur_h[len(cur_h) // 2]
            rh = ref_h[len(ref_h) // 2]
            if rh <= 0:
                return
            ratio = ch / rh
            if 0.75 <= ratio <= 1.35:
                return
            self._bsg_t = now
            with self.lock:
                for h in hits:
                    x0, y0, x1, y1 = h.rect
                    cy = (y0 + y1) // 2
                    nh = max(8, int(round(rh)))
                    h.rect = (x0, cy - nh // 2, x1, cy + nh // 2)
                self._set_hits(hits)
            print(f"[size-guard] 框高 {ch}px vs 基准 {rh}px（比值 {ratio:.2f}）→ 恢复高度", flush=True)
        except Exception:
            pass

    def _global_y_bias_fix(self) -> None:
        """全页统一纵向偏置修正（2026-11-20 00:20）。

        探针区外的框拿不到遥测，"恒定高出半行"（实测 ~15px）永远消不掉。
        用探针实测 off 的中位数当"全页偏置"，温和地整体挪框：
        只动位置不动尺寸，单次 ≤8px，2 秒冷却。
        """
        now = time.monotonic()
        if now - getattr(self, "_gy_t", 0.0) < 2.0:
            return
        latest = getattr(self, "_tel_latest", None)
        if not latest:
            return
        vals = [v[0] for v in latest.values()
                if isinstance(v, tuple) and len(v) >= 3 and now - v[2] < 1.5]
        if not vals:
            return
        vals.sort()
        med = vals[len(vals) // 2]
        if abs(med) < 4.0:
            return
        hits = self._current_hits()
        if not hits:
            return
        self._gy_t = now
        step = int(round(max(-14.0, min(14.0, -med * 1.0))))   # 0.6→1.0：修偏更快，避免残留半行
        if step == 0:
            return
        moved = 0
        with self.lock:
            for h in hits:
                bx0, by0, bx1, by1 = h.rect
                h.rect = (bx0, by0 + step, bx1, by1 + step)
                an = self.anchors.anchors.get(h.hit_id)
                if an is not None:
                    ax0, ay0, ax1, ay1 = an.rect
                    an.rect = (ax0, ay0 + step, ax1, ay1 + step)
                moved += 1
            if moved:
                self._set_hits(hits)
        if moved:
            # 2026-11-20 03:50：**比例自校准**——偏置方向持续为正说明框偏低（跟得不够），
            # 把 UIA 的 px/单位 比例往上推一点；相反则往下收。每次 ±2%，夹在 [0.06, 0.20]。
            try:
                _u = getattr(self, "_uia_unit", 0.115)
                if abs(med) >= 6.0:
                    _u *= (1.0 + (0.02 if med > 0 else -0.02))
                    self._uia_unit = max(0.06, min(0.20, _u))
                    print(f"[uia-tune] 比例 → {self._uia_unit:.3f} px/单位", flush=True)
            except Exception:
                pass
            print(f"[gy-fix] 全页纵向偏置 {med:+.1f}px → 全部框移动 {step:+d}px（{moved} 条）", flush=True)

    def _static_align_fix(self) -> None:
        """2026-11-15 v34：静止自校正。

        HF 跟随只补偿「帧间位移」；静态错位（如换文档+保活 OCR 留下的 9.4px 偏差，
        遥测 off 恒定不为 0）会一直留到下次 OCR 重锚（最长 5 分钟）。这里：文档静止
        ≥2s（HF 2 秒没平移过）且某框明显偏离文字（|off|≥8px、框内墨水量足够）时，
        把框和锚点向墨水质心挪 50%（单次 ≤6px，2-3 拍收敛，肉眼无跳变）。低频逐条
        精配（模板=文字本身）随后仲裁：挪对了钉住，质心偏了拉回。
        频率：每框最多 2s 一次；仅在静止时做（运动中交给 HF 跟随）。
        """
        now = time.monotonic()
        if now - getattr(self, "_hf_last_track_t", 0.0) < 2.0:
            return  # 还在动——HF 跟随管
        latest = getattr(self, "_tel_latest", None)
        if not latest:
            return
        with self._probe_cap_lock:
            cap = self._probe_cap
        if cap is None:
            return
        _, _, ts = cap
        if now - ts > 0.5:
            return  # 帧太旧
        # 清理过期条目（框已消失）
        for k in [k for k, (_, _, t) in latest.items() if now - t > 5.0]:
            del latest[k]
        nudge_last = getattr(self, "_nudge_last", None)
        if nudge_last is None:
            nudge_last = {}
            self._nudge_last = nudge_last
        moved_any = False
        with self.lock:
            hits = self._current_hits()
            for h in hits:
                rec = latest.get(h.risk_name)
                if rec is None:
                    continue
                if len(rec) >= 4:
                    off, mass, t, xoff = rec[0], rec[1], rec[2], rec[3]
                else:
                    off, mass, t, xoff = rec[0], rec[1], rec[2], 0.0
                # 2026-11-19：阈值 8→5px、步长 0.5→0.65、节流 2s→1.2s——用户反馈"时不时漂移"，
                # 实测遥测 off 常态 5~15px：旧参数下 5~8px 的偏移永远不修、8px+ 也要 4~6s 才收敛。
                # 2026-11-19（用户反馈「总是爱修正、又总是修正错误」）：自校正之前太激进，
                # 而且对**多行框**用了有偏的质心——多行框（框高 > 1.6 行距）的墨水质心天然
                # 偏向字多的那行，实测恒定 off≈+9px；5px 阈值下它会每 1.2s 把框往上推 6px，
                # 越推越偏（正是用户看到的"修正错误"）。规则：
                #   ① 多行框不修（测量有偏），交给 OCR 重锚；
                #   ② 横向不修（列投影噪声大，xoff 实测出现过 -188 的假值）；
                #   ③ 必须连续两次测量同号且幅度接近（±6px 内）才动手；
                #   ④ 修完要看疗效：下一拍若没变小就回滚并冷却 10s。
                bx0, by0, bx1, by1 = h.rect
                _pitch = getattr(self, "_ref_line_pitch", 0.0) or 30.0
                if (by1 - by0) > 1.6 * _pitch:
                    continue                      # ① 多行框：质心偏差不可信
                if abs(off) < 6.0 or mass < 200.0 or (now - t) > 1.0:
                    continue
                _hist = self._nudge_hist.get(h.hit_id) if hasattr(self, "_nudge_hist") else None
                if _hist is None:
                    self._nudge_hist = getattr(self, "_nudge_hist", {})
                    _hist = []
                    self._nudge_hist[h.hit_id] = _hist
                _hist.append((off, now))
                if len(_hist) > 3:
                    _hist.pop(0)
                # ③ 连续两次同号、幅度接近才算可信
                if len(_hist) < 2:
                    continue
                _a, _b = _hist[-2][0], _hist[-1][0]
                if (_a > 0) != (_b > 0) or abs(_a - _b) > 6.0:
                    continue
                # ④ 疗效检查：上一拍修过，这一拍偏移没变小 → 回滚并冷却
                _last_fix = self._nudge_fix_log.get(h.hit_id) if hasattr(self, "_nudge_fix_log") else None
                if _last_fix is not None:
                    _prev_off, _applied, _t_fix = _last_fix
                    if now - _t_fix < 4.0:
                        if abs(off) >= abs(_prev_off) - 1.0:
                            # 没效果 → 回滚这次平移，该框 10 秒内不再自校正
                            h.rect = (bx0, int(by0 - _applied), bx1, int(by1 - _applied))
                            _an = self.anchors.anchors.get(h.hit_id)
                            if _an is not None:
                                _ax0, _ay0, _ax1, _ay1 = _an.rect
                                _an.rect = (_ax0, int(_ay0 - _applied), _ax1, int(_ay1 - _applied))
                            nudge_last[h.risk_name] = now + 10.0
                            self._nudge_fix_log.pop(h.hit_id, None)
                            self._nudge_hist.pop(h.hit_id, None)
                            moved_any = True
                            print(f"[nudge-revert] {h.risk_name}: 修正无效（off {_prev_off:+.1f}→{off:+.1f}）→ 已回滚，10s 内不再动", flush=True)
                            continue
                    self._nudge_fix_log.pop(h.hit_id, None)
                if now - nudge_last.get(h.risk_name, 0.0) < 1.5:
                    continue
                nudge = max(-6.0, min(6.0, -off * 0.5))
                nudge_x = 0.0                        # ② 横向不动
                if not hasattr(self, "_nudge_fix_log"):
                    self._nudge_fix_log = {}
                self._nudge_fix_log[h.hit_id] = (off, nudge, now)
                self._nudge_hist[h.hit_id] = []
                h.rect = (int(bx0 + nudge_x), int(by0 + nudge), int(bx1 + nudge_x), int(by1 + nudge))
                a = self.anchors.anchors.get(h.hit_id)
                if a is not None:
                    ax0, ay0, ax1, ay1 = a.rect
                    a.rect = (int(ax0 + nudge_x), int(ay0 + nudge), int(ax1 + nudge_x), int(ay1 + nudge))
                    a.state = "reprojected"
                    a.shifts += 1
                nudge_last[h.risk_name] = now
                moved_any = True
                if os.path.exists(r"F:\\fwwb\\_hf_debug.flag"):
                    print(f"[nudge-dbg] {h.risk_name}: off={off:+.1f} nudge={nudge:+.1f} "
                          f"h.rect {h.rect} anchor={'Y' if a is not None else 'N'} "
                          f"target_bcy={(by0 + nudge + by1 + nudge) / 2:.1f}", flush=True)
            if moved_any:
                self._set_hits(hits)
        if moved_any and os.path.exists(r"F:\\fwwb\\_hf_debug.flag"):
            print(f"[nudge-dbg] 静止自校正: {[k for k in nudge_last if now - nudge_last[k] < 2.5]}", flush=True)

    def _hf_probe_region(self, cx, cy, cw, ch, toolbar, name):
        """探针区域（屏幕坐标）。center=现中央区域；left/right/bottom=正文上的条带，防遮盖用。"""
        body_top = cy + toolbar
        body_h = ch - toolbar
        if body_h < 200:
            return None
        if name == "center":
            rw = min(800, max(200, cw - 40))
            rh = min(560, max(160, body_h - 40))
            return (cx + (cw - rw) // 2, body_top + (body_h - rh) // 2, rw, rh)
        if name == "left":
            x0, x1 = int(cw * 0.18), int(cw * 0.40)
            y0, y1 = body_top + int(body_h * 0.30), body_top + int(body_h * 0.80)
        elif name == "right":
            x0, x1 = int(cw * 0.45), min(cw - 60, int(cw * 0.67))
            y0, y1 = body_top + int(body_h * 0.30), body_top + int(body_h * 0.80)
        else:  # bottom
            x0, x1 = int(cw * 0.20), int(cw * 0.70)
            y0, y1 = body_top + int(body_h * 0.60), body_top + body_h - 30
        w, h = x1 - x0, y1 - y0
        if w < 120 or h < 100:
            return None
        return (cx + x0, cy + y0, w, h)

    def _hf_try_alt_probe(self, cx, cy, cw, ch, toolbar):
        """依次尝试其它候选（center 排最前——质量最高的探针，排最前意味着不再被挡时自然接管回来）。
        候选必须通过“文档可见性验证”才能接管：框的位置上拿锚点原文模板做匹配。
        被遮盖窗口挡住时模板对不上（那个位置显示的是遮盖窗口的像素），就换下一个。
        返回第一个验证通过的 (name, 剖面, 区域)；调用方用它重建基线。"""
        for name in ("center", "left", "right", "bottom"):
            if name == self._hf_probe:
                continue
            region = self._hf_probe_region(cx, cy, cw, ch, toolbar, name)
            if region is None:
                continue
            try:
                frame = capture.capture_rect(*region)
                self._relabel_frame_client(frame)
            except Exception:
                continue
            if not self._hf_probe_sees_document(frame, region):
                continue
            prof = self._hf_row_profile(capture.mask_regions(frame, self._mask_rects()))
            return (name, prof, region)
        return None

    def _hf_probe_sees_document(self, frame, region) -> bool:
        """验证探针区域是否看得到文档：框的位置上拿锚点原文模板做匹配。
        框此前一直在正常跟随，框的位置=文字的位置；模板匹配上（NCC>=0.6）说明这个区域
        看得到文档；被别的窗口盖住时对不上。没有框落在这个区域内就无法验证，按可见处理。"""
        hits = self._current_hits()
        if not hits:
            return True
        if self.child_mode:
            # 2026-11-15 子窗口模式：框在客户区空间，region 先转到客户区空间再换算帧内坐标
            wo = self._last_client_origin
            if wo:
                region = (region[0] - wo[0], region[1] - wo[1], region[2], region[3])
        gray = anchor_mod.to_gray(frame)
        gh, gw = gray.shape
        checked = 0
        for h in hits:
            a = self.anchors.anchors.get(h.hit_id)
            if a is None or a.template is None:
                continue
            t = a.template
            th, tw = t.shape
            if th < 16 or tw < 16:
                continue
            # 取模板中央一块（控制匹配成本）
            t = t[th // 4:(th + 1) // 4, tw // 4:(tw + 1) // 4]
            th, tw = t.shape
            if th < 8 or tw < 8:
                continue
            hx0, hy0, hx1, hy1 = h.rect
            fx0 = hx0 - region[0]
            fy0 = hy0 - region[1]
            fx1 = hx1 - region[0]
            fy1 = hy1 - region[1]
            if fx0 < 0 or fy0 < 0 or fx1 > gw or fy1 > gh:
                continue
            checked += 1
            ecx = (fx0 + fx1) // 2
            ecy = (fy0 + fy1) // 2
            tn = t - float(t.mean())
            t_denom = float(np.sqrt((tn ** 2).sum()))
            if t_denom < 1e-6:
                continue
            best = 0.0
            for dy in range(-16, 17, 2):
                for dx in range(-16, 17, 2):
                    sx = ecx - tw // 2 + dx
                    sy = ecy - th // 2 + dy
                    if sx < 0 or sy < 0 or sx + tw > gw or sy + th > gh:
                        continue
                    p = gray[sy:sy + th, sx:sx + tw]
                    pn = p - float(p.mean())
                    p_denom = float(np.sqrt((pn ** 2).sum()))
                    if p_denom < 1e-6:
                        continue
                    sc = float((tn * pn).sum()) / (t_denom * p_denom)
                    if sc > best:
                        best = sc
            if best >= 0.60:
                return True
        return checked == 0

    def _hf_translate(self, hits, dy_i, dy_px, dx_i: int = 0, dx_px: float = 0.0) -> None:
        """把所有框刚性平移（整数 px），并记录已平移量（供低频 reproject 扣除）。
        2026-11-12：加水平轴（dx）——斜向拖窗/横向滚动时框不再只跟垂直分量。"""
        # 2026-11-12 延迟重构：与 cycle 线程的重锚互斥（RLock）
        with self.lock:
            for h in hits:
                x0, y0, x1, y1 = h.rect
                h.rect = (x0 + dx_i, y0 + dy_i, x1 + dx_i, y1 + dy_i)
            for a in self.anchors.anchors.values():
                x0, y0, x1, y1 = a.rect
                a.rect = (x0 + dx_i, y0 + dy_i, x1 + dx_i, y1 + dy_i)
                a.state = "reprojected"
                a.shifts += 1
            self._hf_pre_dy += dy_px
            self._hf_pre_dx += dx_px
            self._set_hits(hits)

    def _ocr_worker(self, job: dict) -> None:
        """worker 线程：跑重的 OCR 识别（1.5–9 s），结果写回 job（主线程用 done 事件取）。
        只碰 job 与 OCR 引擎，不碰 hits/anchors（那些归主线程）。"""
        try:
            # 2026-11-19（用户反馈「每次异步的时候都卡卡的」）：把 OCR 线程降到
            # 「低于正常」优先级。识别是 2 线程 × 5~12 秒的重 CPU 活，和 GUI 线程/跟随循环
            # 同优先级时会抢时间片 → 重绘被推迟 → 体感"一识别就卡"。
            # 降一级后跟随和重绘永远先拿到 CPU，OCR 只吃剩下的（识别慢 10~20%，交互顺滑）。
            try:
                import ctypes as _ct
                _k32 = _ct.windll.kernel32
                _k32.SetThreadPriority(_k32.GetCurrentThread(), -1)   # THREAD_PRIORITY_BELOW_NORMAL
            except Exception:
                pass
            job["result"] = ocr_vision.recognize(
                job["frame"], min_confidence=self.settings.analysis.ocr_min_confidence)
        except Exception as exc:
            job["error"] = exc
        finally:
            job["done"].set()

    def _discard_ocr_job(self) -> None:
        """丢弃进行中的 OCR（目标变了/内容不在屏幕了）：worker 继续跑完，但结果按 gen 作废。"""
        if self._ocr_job is not None:
            self._ocr_gen += 1
            self._ocr_job = None
            self._ocr_align = False

    def _hf_row_profile(self, frame) -> "np.ndarray":
        """小区域的行均值剖面（256 行，向量化）。

        与 anchor.frame_profile 的语义一致（纵向分带取均值）。
        2026-11-12 延迟优化：先做分通道行均值（uint8 归约）再按 BT.601 加权——
        数学上与旧版"整幅 float32 灰度再取均值"相同，但省掉 5.4MB float32 中间量
        （实测 6.2ms → ~1.1ms）。
        """
        import numpy as _np
        arr = _np.frombuffer(frame.data, dtype=_np.uint8)
        try:
            arr = arr.reshape((frame.height, frame.width, 4))
        except ValueError:
            return _np.zeros(self._hf_rows, dtype=_np.float32)
        lum = (0.114 * arr[:, :, 0].mean(axis=1)
               + 0.587 * arr[:, :, 1].mean(axis=1)
               + 0.299 * arr[:, :, 2].mean(axis=1))
        rows = self._hf_rows
        band = max(1, frame.height // rows)
        h2 = band * rows
        if h2 > frame.height:
            # 区域比 256 行还矮（小窗口/弹窗）：退化为 band=1 的全高行剖面
            rows, band, h2 = frame.height, 1, frame.height
        if h2 <= 0:
            return _np.zeros(self._hf_rows, dtype=_np.float32)
        return lum[:h2].reshape(rows, band).mean(axis=1).astype(_np.float32)

    def _hf_profile_masked(self, frame) -> "np.ndarray":
        """2026-11-12 延迟重构：掩膜（自己画的框/卡）+ 行剖面，一次 numpy 拷贝完成。

        替代 capture.mask_regions（bytearray 拷贝 + Python 逐行填充 + bytes 拷贝）
        + _hf_row_profile：这里只在 numpy 数组上做一次 .copy() 和向量化矩形填充（~0.5ms），
        剖面直接从同一数组算（~1ms）。填充色（纸面色）按区域缓存 2 秒，避免每 tick 重算中值。
        """
        import numpy as _np
        _p_t0 = time.perf_counter()
        src = _np.frombuffer(frame.data, dtype=_np.uint8)
        try:
            src = src.reshape((frame.height, frame.width, 4))
        except ValueError:
            return _np.zeros(self._hf_rows, dtype=_np.float32)
        # 2026-11-12：复用掩膜缓冲（避免每 tick 分配 1.8-2.5MB → GC/分配器把 tick 拖到 15ms）
        shape = (frame.height, frame.width, 4)
        buf = getattr(self, "_hf_mask_buf", None)
        if buf is None or buf.shape != shape:
            buf = _np.empty(shape, dtype=_np.uint8)
            self._hf_mask_buf = buf
        buf[...] = src
        _p_t1 = time.perf_counter()
        arr = buf
        rects = self._mask_rects()
        if rects:
            fx0, fy0 = frame.rect[0], frame.rect[1]
            now = time.monotonic()
            cached = getattr(self, "_hf_fill_cache", None)
            if cached is not None and cached[0] == frame.rect and now - cached[1] < 2.0:
                fill = cached[2]
            else:
                step = max(6, min(frame.width, frame.height) // 60)
                fill = frame.sample_region_median(0, 0, frame.width, frame.height, step=step)
                self._hf_fill_cache = (frame.rect, now, fill)
            b, g, r = fill
            for rx0, ry0, rx1, ry1 in rects:
                x0 = max(0, min(frame.width, rx0 - fx0))
                x1 = max(0, min(frame.width, rx1 - fx0))
                y0 = max(0, min(frame.height, ry0 - fy0))
                y1 = max(0, min(frame.height, ry1 - fy0))
                if x1 > x0 and y1 > y0:
                    arr[y0:y1, x0:x1] = (b, g, r, 255)
        _p_t2 = time.perf_counter()
        lum = (0.114 * arr[:, :, 0].mean(axis=1)
               + 0.587 * arr[:, :, 1].mean(axis=1)
               + 0.299 * arr[:, :, 2].mean(axis=1))
        rows = self._hf_rows
        band = max(1, frame.height // rows)
        h2 = band * rows
        if h2 > frame.height:
            rows, band, h2 = frame.height, 1, frame.height
        if h2 <= 0:
            return _np.zeros(self._hf_rows, dtype=_np.float32)
        out = lum[:h2].reshape(rows, band).mean(axis=1).astype(_np.float32)
        _p_t3 = time.perf_counter()
        _st = getattr(self, "_hf_prof_stats", None)
        if _st is None:
            _st = [0.0, 0.0, 0.0, 0]
            self._hf_prof_stats = _st
        _st[0] += (_p_t1 - _p_t0) * 1000.0
        _st[1] += (_p_t2 - _p_t1) * 1000.0
        _st[2] += (_p_t3 - _p_t2) * 1000.0
        _st[3] += 1
        return out

    def _hf_col_profile_masked(self, frame) -> "np.ndarray":
        """2026-11-12：列均值剖面（256 列，水平轴跟踪用）。

        与 _hf_profile_masked 对称：同样的掩膜（自己画的框/卡），但沿水平方向分带取均值。
        行剖面只能量出垂直位移；斜向拖窗/横向滚动时水平分量没人跟 → 框漂移 →
        drift-heal 硬跳（用户看到的“跟丢”）。列剖面补上这一轴，两轴各自 NCC。
        代价：每 tick 多一次掩膜拷贝+均值（~0.3-0.5ms），60Hz 节拍仍有余量。
        """
        import numpy as _np
        src = _np.frombuffer(frame.data, dtype=_np.uint8)
        try:
            src = src.reshape((frame.height, frame.width, 4))
        except ValueError:
            return _np.zeros(self._hf_rows, dtype=_np.float32)
        shape = (frame.height, frame.width, 4)
        buf = getattr(self, "_hf_col_mask_buf", None)
        if buf is None or buf.shape != shape:
            buf = _np.empty(shape, dtype=_np.uint8)
            self._hf_col_mask_buf = buf
        buf[...] = src
        arr = buf
        rects = self._mask_rects()
        if rects:
            fx0, fy0 = frame.rect[0], frame.rect[1]
            now = time.monotonic()
            cached = getattr(self, "_hf_fill_cache", None)
            if cached is not None and cached[0] == frame.rect and now - cached[1] < 2.0:
                fill = cached[2]
            else:
                step = max(6, min(frame.width, frame.height) // 60)
                fill = frame.sample_region_median(0, 0, frame.width, frame.height, step=step)
                self._hf_fill_cache = (frame.rect, now, fill)
            b, g, r = fill
            for rx0, ry0, rx1, ry1 in rects:
                x0 = max(0, min(frame.width, rx0 - fx0))
                x1 = max(0, min(frame.width, rx1 - fx0))
                y0 = max(0, min(frame.height, ry0 - fy0))
                y1 = max(0, min(frame.height, ry1 - fy0))
                if x1 > x0 and y1 > y0:
                    arr[y0:y1, x0:x1] = (b, g, r, 255)
        # 列均值（沿行方向归约）→ 水平分带
        col = (0.114 * arr[:, :, 0].mean(axis=0)
               + 0.587 * arr[:, :, 1].mean(axis=0)
               + 0.299 * arr[:, :, 2].mean(axis=0))
        cols = self._hf_rows
        band = max(1, frame.width // cols)
        w2 = band * cols
        if w2 > frame.width:
            cols, band, w2 = frame.width, 1, frame.width
        if w2 <= 0:
            return _np.zeros(self._hf_rows, dtype=_np.float32)
        return col[:w2].reshape(cols, band).mean(axis=1).astype(_np.float32)

    def _cycdbg(self, tag: str, msg: str = "") -> None:
        """_cycle 静默早退诊断（临时：按 tag 各自限频 2s，排查 exp62/63 不分析）。"""
        _t = time.monotonic()
        _key = "_cycdbg_t_" + tag
        if _t - getattr(self, _key, 0.0) > 2.0:
            setattr(self, _key, _t)
            print(f"[cycdbg] {tag} {msg}", flush=True)

    def _occ_dbg(self, msg: str) -> None:
        """遮挡检测内部状态（2026-11-12 验收后变 no-op，调用点保留）。"""
        # 临时诊断（2026-11-12 晚）：限频 2s 打印，查“隐藏后不回来”
        _t = time.monotonic()
        if _t - getattr(self, "_occ_dbg_t", 0.0) > 2.0:
            self._occ_dbg_t = _t
            print(f"[occ-dbg] {msg}", flush=True)

    def _white_frac(self, frame) -> float:
        """2026-11-12：近白像素占比（0-1）。合同纸面多白（~0.3-0.5），
        壁纸低（0.04），视频/计算机管理中高（0.45+）。与剖面分数一起判遮挡（见 _track_occlusion）。"""
        import numpy as _np
        arr = _np.frombuffer(frame.data, dtype=_np.uint8)
        try:
            arr = arr.reshape((frame.height, frame.width, 4))
        except ValueError:
            return 0.0
        rgb = arr[:, :, :3][:, :, ::-1]
        m = (rgb[:, :, 0] > 230) & (rgb[:, :, 1] > 230) & (rgb[:, :, 2] > 230)
        return float(m.mean())

    def _ignore_now(self) -> set:
        """2026-11-19：遮挡判定用的"自家窗口"集合——每次现取，别缓存。

        覆盖层/悬浮图标在重锚、切子窗口模式时句柄会变；用启动时缓存的旧句柄会导致
        is_partially_visible 把自家覆盖层当成"遮挡物"→ 误判完全遮挡 → 清框 + OCR 风暴。
        """
        s = set(self.ignore_hwnds)
        for attr in ("overlay", "control"):
            obj = getattr(self, attr, None)
            if obj is None:
                continue
            try:
                if attr == "control":
                    s.add(int(obj.icon.winId()))
                else:
                    s.add(int(obj.winId()))
            except Exception:
                pass
        return s

    def _pitch_bucket(self) -> int:
        """行距分桶（缩放比例代理）：1 桶 ≈ 8px 行距。0 = 还没测到行距。"""
        try:
            _p = float(getattr(self, "_ref_line_pitch", 0.0) or 0.0)
            return int(round(_p / 8.0)) if _p > 0 else 0
        except Exception:
            return 0

    def _on_mouse_wheel(self, x: int, y: int, delta: int) -> None:
        """2026-11-19（用户需求「监测鼠标滚动，让框和文本同步翻滚」）：滚轮观察回调。

        跑在低级钩子线程里，必须极快返回——这里只做点命中 + 累加，绝不采集/绘图。
        真正"按预测平移"在下一拍 _track_scroll 里做（主循环线程，能安全动 hits）。
        """
        try:
            r = getattr(self, "_tgt_rect", None)
            if r is None:
                return
            rx, ry, rw, rh = r
            if not (rx <= x <= rx + rw and ry <= y <= ry + rh):
                return                       # 滚轮不在文档窗口上：与我们无关
            self._wheel_delta_acc += int(delta)
            self._wheel_notches += delta / 120.0
            self._wheel_t = time.monotonic()

        except Exception:
            pass

    def _is_ancestor(self, anc: int, desc: int) -> bool:
        """2026-11-20：anc 是 desc 的祖先（沿 GetParent 链上溯，深度 ≤16）。

        用于判定「同一个 WPS 窗口树」：外壳窗与内层文档窗是多层嵌套的祖孙关系，
        前台在两者之间来回切换时不应反复重锚（见 _resolve_target 的抖动修复）。
        """
        h = desc
        for _ in range(16):
            h = winapi.user32.GetParent(h)
            if not h:
                return False
            if h == anc:
                return True
        return False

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
            # 过滤弹窗：白名单应用的模态对话框（如 WPS"是否保存文档？"）客户区小、
            # 标题不带文档扩展名，盯它会乱采乱框（实测曾把对话框当目标，HF 剖面直接崩掉）。
            w, h = fg.client_size
            _doc_ext = (".docx", ".doc", ".wps", ".xlsx", ".xls", ".pptx", ".ppt", ".pdf", ".txt")
            min_wh = (600, 400) if self.any_window else (900, 700)
            if (w >= min_wh[0] and h >= min_wh[1]) or any(e in fg.title.lower() for e in _doc_ext):
                # 2026-11-20（抖动修复）：WPS 外壳窗与内层文档窗都在白名单（标题都带 .docx），
                # 点一下正文前台就在两者间切换 → 目标来回换 → 每次重锚触发几何变化 →
                # 框被立即清空 → 用户看到「框没了又乱跳」。同窗口树时：当前 sticky 是外层
                # （新前台是它的后代）就保持外层（覆盖层锚在外层，覆盖整个窗口，无视觉差异）；
                # 只有新前台是外层（覆盖更大）或完全不同的窗口才切换。
                _cur = self._sticky_target
                if _cur is not None and _cur[0] != fg.hwnd and self._is_ancestor(_cur[0], fg.hwnd):
                    _keep = winapi.window_info(_cur[0])
                    if _keep is not None and not _keep.iconic:
                        return _keep
                self._sticky_target = (fg.hwnd, fg.title)
                return fg

        # 前台不是监控目标：粘住上一次的文档窗口（只要它还有一部分露在屏幕上）
        if self._sticky_target:
            hwnd, title = self._sticky_target
            info = winapi.window_info(hwnd)
            if info is not None and not info.iconic:
                # 2026-11-19（用户报「胶囊闪一下『文档窗口被完全遮挡·0 条』然后很卡」）：
                # 判定必须用**实时**的自身窗口句柄——重锚/重建后覆盖层句柄会变，旧句柄没被 ignore
                # 时，is_partially_visible 的 5 个采样点会被我们自己的覆盖层全挡住 → 误判"完全遮挡"
                # → 清框 + 强制 OCR → 每轮一次 5 秒 OCR 的请求风暴（这就是"一打开就卡"）。
                _ign = self._ignore_now()
                if winapi.is_partially_visible(hwnd, _ign):
                    self._cover_since = 0.0
                    return info
                # 再补一道时间去抖：真遮挡会持续存在，瞬时的采样误判不该立刻撤框。
                _now_c = time.monotonic()
                if not self._cover_since:
                    self._cover_since = _now_c
                if _now_c - self._cover_since < 0.4:
                    return info
                self._set_status(f"{info.process} · 文档窗口被完全遮挡，暂停标注")
                self._set_hits([])
                # 2026-11-12：框被清掉后要强制重扫——否则 tracker 认为"画面没变"一直 skip，
                # 露出来后框永远不回来（实测死锁：遮盖→露出后框消失）
                self._force_next_analyze = True
                print("[force] SET sticky-cover", flush=True)
                return None
        self._sticky_target = None
        # 2026-11-12：无 sticky 目标、前台又不是白名单（比如用户在刷视频）：
        # 主动找一个"可见且足够大"的白名单文档窗口（WPS/Word 等）接管，
        # 否则新实例会一直干瞪眼前台那个非白名单 app（实测盯住 douyin.exe 不动）。
        # 每秒最多扫一次，避免每 16ms 都全量枚举窗口。
        # 2026-11-12 晚：前台若是受监控 app 的**小工具窗**（WPS 的 Qt 弹窗 Qt5QWindowToolSaveBits，
        # 点工具栏就会蹦出来抢前台，且会一直霸占前台不放），上面 monitored-fg 分支因尺寸/标题
        # 不够而放过它，但旧条件「前台不受监控才 adopt」会让 adopt 永远不跑 → target=None → 框全没了。
        # 小工具窗视同「前台不是文档」，放行 adopt 去捡真正的文档窗口。
        _chk_exts = (".docx", ".doc", ".wps", ".xlsx", ".xls", ".pptx", ".ppt", ".pdf", ".txt")
        _fg_is_small_tool = (fg is not None and self.settings.is_monitored(fg.process)
                             and not ((fg.client_size[0] >= (600 if self.any_window else 900)
                                       and fg.client_size[1] >= (400 if self.any_window else 700))
                                      or any(e in (fg.title or "").lower() for e in _chk_exts)))
        self._cycdbg("resolve", f"fg={getattr(fg, 'process', None)}:{(getattr(fg, 'title', '') or '?')[:18]} "
                                f"client={getattr(fg, 'client_size', '-')} small_tool={_fg_is_small_tool} "
                                f"monitored={self.settings.is_monitored(fg.process) if fg else '-'}")
        # 2026-11-12 晚：fg 为 None（前台是幽灵小窗，foreground_info 取不到可用信息，
        # 实测 WPS 的 Qt5QWindowToolSaveBits 就会这样）也必须放行 adopt——
        # 否则新实例/重启后 target 永远 None，框画不出来（用户看到的"突然就没了"）。
        if ((fg is None)
                or (not self.any_window
                    and (not self.settings.is_monitored(fg.process) or _fg_is_small_tool))
                and time.monotonic() - getattr(self, "_adopt_scan_t", 0.0) >= 1.0):
            self._adopt_scan_t = time.monotonic()
            cands = []
            _doc_exts = (".docx", ".doc", ".wps", ".xlsx", ".xls", ".pptx", ".ppt", ".pdf", ".txt")
            for w in winapi.enum_windows(include_minimized=False):
                if not self.settings.is_monitored(w.process):
                    continue
                cw, ch = w.client_size
                if cw < 600 or ch < 400:
                    continue
                vis = winapi.is_partially_visible(w.hwnd, self._ignore_now())
                cands.append((vis, cw * ch, w))
            self._cycdbg("adopt", f"cands={[(w.process, (w.title or '')[:14], vis, cw * ch) for vis, cw_ch, w in [(v, a, ww) for v, a, ww in cands]]}")
            if cands:
                # 2026-11-12 晚：排序加「文档相」第一优先级——标题带文档扩展名的排最前。
                # 实测事故：用户在看 WPS 合同，前台切到 DSH 聊天窗口，adopt 按面积选了
                # 更大的 Chrome 页面（"用量·计费"），框全画到计费页上，用户看 WPS 就「框没了」。
                # 文档相 > 可见 > 面积：文档窗口（WPS/Word 的 .docx 标题）永远赢过普通网页。
                def _doc_like(w):
                    tl = w.title.lower()
                    return any(e in tl for e in _doc_exts)
                cands.sort(key=lambda c: (_doc_like(c[2]), c[0], c[1]), reverse=True)
                vis, _, w = cands[0]
                self._sticky_target = (w.hwnd, w.title)
                _fg_desc = f"前台是 {fg.process}" if fg is not None else "前台不可用"
                self._set_status(f"{w.process} · 自动接管文档窗口（{_fg_desc}）"
                                 + ("" if vis else "（暂时被遮挡）"))
                return w
        return fg

    def remote_updated(self) -> None:
        """后台评审结论已就绪（由 ControlCenter 的通知线程调用）。

        只置一个标志——真正清缓存放在 `_cycle` 自己的线程里做，避免跨线程动状态。
        """
        self._remote_dirty = True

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
        info = self._last_target[0] if self._last_target else 0
        print(f"[rescan] {reason}：已请求立刻重扫（窗口 {info or '未识别'}）", flush=True)
        return "正在重新识别并框选…"

    def _feed_agent(self, outcome, info) -> None:
        """把本轮 findings 喂给 agent（docs/18）：高置信自动回传/归档，低置信问用户。

        agent 跑在自己的线程里，这里只交接数据，绝不阻塞分析循环；
        没挂钩子（--no-icon）或本轮没有命中就静默跳过。"""
        if self.agent_feed is None or not outcome.hits:
            return
        try:
            from sentinel.agent import Finding
            findings = []
            for h in outcome.hits:
                conf = h.risk_confidence or h.confidence
                findings.append(Finding(risk_type=h.risk_type, risk_name=h.risk_name,
                                        evidence=h.evidence, reason=h.reason,
                                        confidence=conf, action="feedback",
                                        match_score=conf, hit_id=h.hit_id,
                                        doc_hash=self.docscan.last_fingerprint))
            local = [{"hit_id": h.hit_id, "risk_type": h.risk_type, "risk_name": h.risk_name}
                     for h in outcome.hits]
            cid = getattr(self.docscan, "last_remote_contract", 0) or None
            if not cid:
                # 库缓存路径不设置 last_remote_contract → 问库要归档号（2026-11-11 修：
                # 没有 cid，agent 回传前建不了 hit→risk 映射，反馈全部被跳过）
                try:
                    cid = self.docscan.library.archived_id(
                        self.docscan.last_fingerprint, str(self.docscan.version or "")) or None
                except Exception:
                    pass
            self.agent_feed(findings, self.docscan.last_fingerprint, info.title or "",
                            contract_id=cid, local=local)
        except Exception as exc:
            print(f"[agent] 喂入失败（不影响标注）：{type(exc).__name__}: {exc}", flush=True)

    def _rescan_fallback(self, outcome) -> bool:
        """手动刷新这一帧没定位到结论时，把**原来的框**还回去（返回是否还了）。

        用户按"重新框选"是想补框、不是想清空；所以只有"这一轮真的定位到了"才替换结果。
        顺手把变化检测的"已分析"标记清掉，让下一轮尽快自己再试一次。
        """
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
        print(f"[force] SET rescan({reason})", flush=True)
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
        self._cycdbg("enter")
        info = self._resolve_target()
        if info is None:
            fg = winapi.foreground_info()
            self._cycdbg("target=None",
                         f"sticky={self._sticky_target} fg={getattr(fg, 'process', '?')}")
            return
        # 目标文档换了吗（换了窗口，或窗口标题变了 = 另存为/改名/切了另一份合同）？
        # 换成新文档就跳过冷却立刻扫一次——否则用户"打开一份合同"最多要等一整个冷却周期
        # （耗时 × 2，实测 5–10 秒）才看到框，观感就是"没反应"。
        target_now = (info.hwnd, info.title or "")
        self._doc_changed = target_now != self._last_target
        self._last_target = target_now
        # 2026-11-15 物理跟随：目标窗口确定后，把覆盖层挂成它的子窗口（一次性空间迁移，无闪烁）
        if self.child_follow_wanted and info.hwnd != self.overlay_hwnd:
            if not self.child_mode or self.parent_hwnd != info.hwnd:
                self._enable_child_mode(info)
        if self._doc_changed:
            self._next_scan_allowed = 0.0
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
            self._doc_mode_windows.clear()
            self.tracker._last_analyzed_signature = None
            print("[后台] 已切换为 ContractMind 评审结论，重新按原文定位", flush=True)
        if info is None or info.hwnd == self.overlay_hwnd:
            self._cycdbg("is-overlay", f"hwnd={info.hwnd} overlay={self.overlay_hwnd}")
            self._discard_ocr_job()
            return
        if info.client_size[0] < 120 or info.client_size[1] < 120:
            self._cycdbg("too-small", f"{info.client_size}")
            self._discard_ocr_job()
            return

        if not self.any_window and not self.settings.is_monitored(info.process) and not self.pin_title:
            self._cycdbg("not-monitored", f"{info.process}")
            self._set_status(f"未监控：{info.process}")
            self._set_hits([])
            self._discard_ocr_job()
            return

        # 实时监测：这份合同内容**是否还在屏幕上**？
        #   * 最小化 / 被别的窗口完全盖住 / 文档已关闭 → 立刻收起标注与弹窗
        #     （修掉"Word 页面都看不到了，弹窗还挂着"）
        #   * 只是切到别的应用、文档仍然露在屏幕上 → 标注保留，但不重新分析
        #     （避免屏幕采集抓到压在上面那个窗口的内容）
        is_fg = info.hwnd == winapi.foreground_hwnd()
        visible_on_screen = (not info.iconic) and winapi.is_partially_visible(info.hwnd, self._ignore_now())
        if not visible_on_screen:
            # 临时诊断（2026-11-12 晚）：dump 5 个采样点各自的覆盖者，定位 not-visible 到底被谁挡
            _diag = []
            try:
                import ctypes as _ct
                _cx, _cy = info.client_origin
                _cw, _ch = info.client_size
                for _px, _py in [(_cx + _cw // 2, _cy + _ch // 2), (_cx + _cw // 4, _cy + _ch // 4),
                                 (_cx + _cw * 3 // 4, _cy + _ch // 4), (_cx + _cw // 4, _cy + _ch * 3 // 4),
                                 (_cx + _cw * 3 // 4, _cy + _ch * 3 // 4)]:
                    _top = winapi.first_covering_window(_px, _py, self._ignore_now())
                    _t = ""
                    if _top:
                        _tb = _ct.create_unicode_buffer(128)
                        winapi.user32.GetWindowTextW(_top, _tb, 128)
                        _t = _tb.value[:24]
                    _diag.append(f"({_px},{_py})→{_top}:{_t}")
            except Exception as _e:
                _diag.append(f"diag-err:{_e}")
            self._cycdbg("not-visible", f"iconic={info.iconic} ignore={sorted(self.ignore_hwnds)} pts={_diag}")
            if self._current_hits():
                print(f"[hide] {info.process} · 内容已不在屏幕上，收起标注", flush=True)
            # 2026-11-12 延迟重构：与 HF 线程的锚点遍历互斥（RLock）
            with self.lock:
                self.anchors.clear()
                self._set_hits([])
            self._set_status(f"{info.process} · 内容不在屏幕上，已收起标注")
            self._discard_ocr_job()
            self._force_next_analyze = True   # 2026-11-12：露出后强制重扫，框才回得来
            return
        if not is_fg and not self.any_fg:
            # 2026-11-12 晚：强制重扫（F9）不能被这个提前返回吞掉——否则「已丢弃旧框」
            # 之后永远等不到重扫，框直接消失（用户实测：按 F9 后框没了）。
            # 保活重锚（>5 分钟）同样放行：WPS 在后台时（用户在 DSH GUI 里看我回话）
            # 这个提前返回会让 tracker 完全不跑，缩放/编辑等变化全部漏检，
            # 等 WPS 回前台时若净变化小于阈值就永远不重锚（用户报的"错位"）。
            # 2026-11-12 晚：这个门的目的是「有框可保持就别浪费 OCR」——**没有框时（首次分析）**
            # 必须放行，否则 adopt 到的目标永远画不出第一条框（实测：重启后框一直 0 条）。
            _has_box = bool(self._current_hits())
            # 2026-11-13 凌晨：zoomsim 文件触发器在后台也要能穿透这个提前返回，
            # 否则 WPS 非前台时写文件永远等不到消费（keep 分支在 zoomsim 检查之前 return）。
            if not self._force_next_analyze and _has_box and self.tracker.seconds_since_analyze() <= 300 and not os.path.exists(r"F:\fwwb\_zoomsim"):
                self._set_status(f"{info.process} · 内容仍在屏幕上，保持标注（{len(self._current_hits())} 条）")
                self._cycdbg("not-fg-keep", f"hits={len(self._current_hits())}")
                # 2026-11-20 01:02：**不再提前 return**——旧逻辑在"目标非前台"时直接跳过整个周期，
                # 连 reproject/跟随都不跑（实测 [follow]=0、not-fg=47），于是 WPS 在后台时
                # 滚动/缩放完全不被跟随，用户看到"框停在原地"。
                # 现在：继续往下走（跟随照跑），只是不派发新 OCR（派发已在别处限制为强制/换文档）。
            self._cycdbg("not-fg-pass", f"hits={len(self._current_hits())} force={self._force_next_analyze} 距上次分析 {self.tracker.seconds_since_analyze():.0f}s")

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

        # ── "就着系统来"：判断这一屏是不是 ContractMind 自己的合同页 ──────────────
        # 用户的硬要求：与"合同管理里打开的内容"匹配。所以在这种页面上，组件不再自己按规则猜，
        # 而是直接取该合同在后台的评审结论（几号合同 = 地址栏 URL / 标题 / 正文比对）。
        page_text = self.screen_text_for(info.hwnd)
        self._cm_page_now = syspage.looks_like_contractmind_page(page_text, info.title or "")
        self._cm_page_cid = None
        if self._cm_page_now:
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
            self._cycdbg("bad-roi", f"{placement.rect}")
            return
        self._mask_rects()                             # 采集前先记一次"我们画在哪"（含卡片历史）
        frame_raw = capture.capture_rect(x, y, w, h)
        self._relabel_frame_client(frame_raw, info.client_origin)
        # 2026-11-20 03:10：**整页行吸附**——解决"滚动后重定位整体偏一行 + 空框"。
        # 做法：取 ROI 的墨迹行剖面 → 找文字行中心 → 每个框吸到最近的行中心（±30px 内）
        # → 取位移中位数，>6px 时整体平移所有框。只动位置，不动尺寸，单次 ≤14px。
        try:
            # 1.5s 冷却：实测连续几轮会 +14 / +6 / -8 反复推，冷却后只做一次收敛
            # 2026-11-20 04:12：**关闭行吸附**——它和 OCR 后的逐框精配互相推翻
            # （用户"先对了一下又乱跳"，日志里 snap 5 次）。精度交给 ncc-refine 一处负责。
            if False and self._current_hits() and time.monotonic() - getattr(self, "_snap_t", 0.0) > 3.0:
                self._snap_t = time.monotonic()
                _hits_now = self._current_hits()
                import numpy as _np
                _raw = _np.frombuffer(frame_raw.data, dtype=_np.uint8).reshape(
                    frame_raw.height, frame_raw.width, 4)
                _gray = _raw[:, :, :3].mean(axis=2)          # BGRA → 灰度
                _prof = (255.0 - _gray).mean(axis=1)
                if True:
                    if _prof.size > 20 and _prof.max() > 8:
                        _thr = _prof.mean() + 0.35 * (_prof.max() - _prof.mean())
                        _in = _prof > _thr
                        _bands = []
                        _s = None
                        for _i, _v in enumerate(_in):
                            if _v and _s is None:
                                _s = _i
                            elif not _v and _s is not None:
                                if _i - _s >= 3:
                                    _bands.append((_s + _i) // 2)
                                _s = None
                        _bx, _by = frame_raw.rect[0], frame_raw.rect[1]
                        _deltas = []
                        for _h in _hits_now:
                            _cy = (_h.rect[1] + _h.rect[3]) // 2 - _by
                            _best = None
                            for _c in _bands:
                                _d = _c - _cy
                                if _best is None or abs(_d) < abs(_best):
                                    _best = _d
                            if _best is not None and abs(_best) <= 30:
                                _deltas.append(_best)
                        if len(_deltas) >= 2:
                            _deltas.sort()
                            _med = _deltas[len(_deltas) // 2]
                            # 2026-11-20 03:20：阈值 6→12px、冷却 1.5→3s。
                            # 实测 6px 门限会 -14/+14 来回推（框在屏幕上抖），必须提高。
                            if 12 <= abs(_med) <= 30:
                                _step = int(max(-14, min(14, _med)))
                                with self.lock:
                                    for _h in _hits_now:
                                        _x0, _y0, _x1, _y1 = _h.rect
                                        _h.rect = (_x0, _y0 + _step, _x1, _y1 + _step)
                                        _an = self.anchors.anchors.get(_h.hit_id)
                                        if _an is not None:
                                            _ax0, _ay0, _ax1, _ay1 = _an.rect
                                            _an.rect = (_ax0, _ay0 + _step, _ax1, _ay1 + _step)
                                    self._set_hits(_hits_now)
                                print(f"[snap] 行吸附 {len(_deltas)} 框，中位 {_med:+.0f}px → 整体 {_step:+d}px", flush=True)
        except Exception as _se:
            print(f"[snap] 跳过 {type(_se).__name__}: {_se}", flush=True)
        # 2026-11-20 01:20：**滚动后快速归位**（用户反馈要等 15 秒，就是等 OCR）。
        # 逐框 NCC 归位只要 ~0.6s：有框、且距上次 OCR >2s 时每 1.2s 做一次，
        # 滚动停手后最迟 1.2s 框就贴回文字，不必等 8~12 秒的 OCR。
        try:
            _now_g = time.monotonic()
            # 2026-11-20 01:27：**关闭**——实测每 1.2s 跑一次逐框 NCC 太贵（CPU 被吃满、
            # 用户反馈"特别卡"），且归位效果未达预期。改为默认关闭，仅保留开关。
            if (getattr(self, "_ncc_fast_enabled", False)
                    and self._current_hits()
                    and self._ocr_job is None
                    and _now_g - getattr(self, "_ncc_fast_t", 0.0) > 1.2):
                self._ncc_fast_t = _now_g
                _n = self._ncc_reposition_all(frame_raw)
                if _n:
                    print(f"[ncc-fast] 归位 {_n} 条（免 OCR）", flush=True)
        except Exception as _e:
            print(f"[ncc-fast] 失败 {type(_e).__name__}: {_e}", flush=True)
        # 2026-11-19：给滚轮钩子用「目标窗口客户区屏幕矩形」（钩子线程只读，不做 Win32 调用）
        try:
            _co = info.client_origin
            self._tgt_rect = (_co[0], _co[1], info.client_size[0], info.client_size[1])
        except Exception:
            self._tgt_rect = None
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
            # 2026-11-12 关键修复：强制轮把"上次分析指纹"清空——否则派发 OCR 后，
            # 下一轮 tracker 认为"画面没变"（dist=0）在 no-analyze 闸就 return，
            # 永远到不了下面的 apply 段，进行中的 OCR 结果就成了孤儿（实测：
            # 遮盖→露出后框永远不回来）。清空后 tracker 持续报"有变化"，
            # 每轮都能走到 apply 段轮询 job，结果落地时 mark_analyzed 恢复稳态。
            self.tracker._last_analyzed_signature = None
            print(f"[force] CONSUME dist={state.distance_analyzed:.3f} ocr_job={self._ocr_job is not None}", flush=True)
        # 演示用：分析 N 轮后停止分析，但**继续跟随**（用于单独验证跟随是否准确）
        frozen = bool(self.freeze_after and self.cycles >= self.freeze_after)

        # 每一轮先做一次轻量跟随（ROI 原点位移 + 内容滚动），保证标注不滞后于窗口移动/滚动
        follow_note = ""
        if self.anchors.anchors:
            if self.child_mode:
                # 2026-11-15 子窗口模式：ROI 原点用客户区坐标，窗口原点恒 (0,0)
                # → reproject 的"窗口位移"分支不触发（框不随窗动），滚动分支照常。
                _co3 = info.client_origin
                # 2026-11-15（v30）：(0,0)=瞬时失败 → 回退最后已知好原点
                if _co3 is not None and _co3[0] == 0 and _co3[1] == 0:
                    _co3 = self._last_client_origin
                _roi_o = (x - (_co3[0] if _co3 else 0), y - (_co3[1] if _co3 else 0))
                _win_o = (0, 0)
            else:
                _roi_o = (x, y)
                _win_o = info.client_origin
            dy, score = self.anchors.reproject(
                frame_raw, roi_origin=_roi_o, window_origin=_win_o, hwnd=info.hwnd,
                exclude_rects=self_rects,
                pre_shift=(self._hf_pre_dx, self._hf_pre_dy),
            )
            self._hf_pre_dx = 0.0
            self._hf_pre_dy = 0.0
            if self.anchors.last_mode == "stale":
                # 内容大变（翻页/换文档）：小区域基线作废
                self._hf_prev_profile = None
                self._hf_prev_region = None
                self._hf_low_streak = 0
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
            # 2026-11-19：状态栏别给用户看内部模式码（uncertain/stale），翻成人话
            _mode_cn = {"window": "窗口跟随", "scroll": "内容跟随", "roi-retarget": "视窗跟随",
                        "stale": "内容已变", "uncertain": "正在校准", "idle": "静止"}.get(mode, mode)
            follow_note = f" · {_mode_cn}"
            self._dump_follow_qa(info, visible, dx_o, dy_o, dy, score)

        # ── 关键顺序：**跟随之后**才计算要抹掉的区域 ─────────────────────────
        # 滚动/拖动窗口会把文字整体挪走，框也跟着挪（上一段的 reproject）。
        # 如果拿"跟随前"的旧位置去抹平画面，就会把**别的行**抹掉、却把真正的框留在
        # 画面里给 OCR 读到——实测表现就是"上下滑动翻页后框的大小/位置/数量都变了"。
        self_rects = self._mask_rects()

        # 2026-11-12 丢锁自愈：HF 跟随丢锁（大跳跃/换页/快滚失锁）后，指纹距离可能≈0
        # （文档前后都是"黑底白字"，均值指纹分不出来）→ no-analyze 闸会永远跳过 OCR，
        # 框停在旧位置。丢锁标志置位时强制一轮分析，把框重新锚定到当前内容。
        if (not frozen) and not state.should_analyze and self._hf_lost_lock:
            self._hf_lost_lock = False
            state.should_analyze = True
            state.reason = "高频跟随丢锁，强制重锚"
            self.tracker._last_analyzed_signature = None
            print("[force] hf-lost-lock → 强制 OCR 重锚", flush=True)

        # 2026-11-12 晚：保活重锚——画面"完全没变"时也每 5 分钟强制重锚一次。
        # 实测：1% 这种细缩放落在 doc_same_threshold(0.015) 容差内被判"与上次分析一致"，
        # 框不更新 → 与文字越漂越远（用户报的"框和内容错位"就是它）。5 分钟一次 5 秒的
        # OCR 成本可忽略，换来框永远贴着当前版面。
        if (not frozen) and not state.should_analyze and self.tracker.seconds_since_analyze() > 300:
            state.should_analyze = True
            state.reason = "保活重锚（5 分钟定期重新定位）"
            self._cycdbg("keepalive", f"距上次分析 {self.tracker.seconds_since_analyze():.0f}s，强制重锚")

        # 2026-11-12 晚测试用：文件触发器——强制一轮重锚（验证 F9 同款管线：
        # 强制→OCR→重锚→框归位）。必须在 gate 之前设（gate 同轮求值），且清签名
        # 让后续轮次保持「有变化」（与 force 同套路），否则下一轮 state 重建标志就丢。
        # 写 F:\fwwb\_zoomsim 即触发，验完即删。
        _zs = r"F:\fwwb\_zoomsim"
        # 2026-11-13 凌晨：去掉 not state.should_analyze——保活（上方）可能已置位，
        # 但文件触发器仍要消费掉并清签名，保证强制重锚真正发生。
        if (not frozen) and os.path.exists(_zs):
            try:
                _mode = open(_zs, "r", encoding="utf-8").read().strip()
            except Exception:
                _mode = "?"
            try:
                os.remove(_zs)
            except Exception:
                pass
            state.should_analyze = True
            state.reason = f"测试触发（{_mode}），强制重锚"
            self.tracker._last_analyzed_signature = None
            self._force_next_analyze = True  # 与 F9 同套路：inflight 期间标志保持，防结果孤儿
            print(f"[zoomsim] 文件触发器（{_mode}）→ 强制 OCR 重锚", flush=True)

        if frozen or not state.should_analyze:
            self._cycdbg("no-analyze", f"frozen={frozen} dist={state.distance:.3f} reason={state.reason}")
            self.skipped += 1
            # 2026-11-12 晚：行距观察（观察模式）——行距测量被自己的框线污染（行+框线
            # 间距 8-15px 混入，中位数不稳 ±10%），暂不拿它触发重锚；缩放主力靠
            # 64×36 指纹（≥5% 缩放 dist 超阈值）+ 5 分钟保活。这里只打印供夜间观察。
            # 注意：某些路径（隐藏/无目标）不采帧，frame 可能未绑定——先查 locals。
            # 2026-11-12 深夜：缩放检测升级为主动响应——行距变化 >3% 时先做即时仿射
            # 变换（框毫秒级跟上缩放），再派 OCR 精修；原点不可见才纯 OCR 重锚。
            _ref_pitch = getattr(self, "_ref_line_pitch", 0.0)
            # 2026-11-12 深夜修：帧变量是 frame_raw（不是 frame）——原来 locals().get("frame")
            # 恒为 None，这段观察代码从未真正运行过。
            _fr = frame_raw
            if _ref_pitch > 0 and _fr is not None and not frozen:
                _cur_pitch = self._line_pitch(_fr)
                if _cur_pitch > 0:
                    # 2026-11-13 累积乘积触发：行距测量有 ±10-25% 噪声（行进出探针区、
                    # 框线污染），单次/同方向触发都被骗（exp101 实测 ratio 1.24/0.91/1.24/
                    # 0.79 来回振荡，框高跟着呼吸）。真缩放是**持续单向**的：最近 5 次
                    # 测量比值（相对各自当时基准）的累积乘积偏离 1.0 超 12% 才变换，
                    # 一次变换用累积比值（一步到位），振荡在乘积里相互抵消。
                    _ratio = _cur_pitch / _ref_pitch
                    _zh = getattr(self, "_zoom_hist", [])
                    _zh.append(_ratio)
                    if len(_zh) > 5:
                        _zh.pop(0)
                    self._zoom_hist = _zh
                    if len(_zh) >= 5:
                        _cum = 1.0
                        for _r in _zh:
                            _cum *= _r
                        if abs(_cum - 1.0) > 0.12:
                            self._zoom_hist = []
                            # 2026-11-15 v33：累积行距比很大，但画面与上次分析**完全不同**
                            # （dist≥0.5）→ 变的是**内容**（换文档/大改），不是缩放——缩放是同一
                            # 内容的相似变换，dist 只会中等变化。此时对旧框做仿射 = 朝错误方向
                            # 拉伸（用户 17:58 录屏：换文档被误判 1.688× 缩放，11 条框被拉伸 69%，
                            # 离新文档的文字 1-2 行，直到 30 秒后 OCR 重锚才纠正）。
                            # 跳过即时变换，直接 OCR 重锚（旧框原地保留，等结果替换）。
                            _dist_an = getattr(state, "distance_analyzed", 0.0)
                            if _dist_an >= 0.5:
                                print(f"[zoom-xform] 行距比 {_cum:.2f} 但画面与上次分析差 {_dist_an:.2f}"
                                      f"（内容变了，非缩放）→ 跳过即时变换，直接 OCR 重锚", flush=True)
                                self._force_next_analyze = True
                                self.tracker._last_analyzed_signature = None
                            elif self.child_mode:
                                # 2026-11-15 子窗口模式：_fr 已重标为客户区空间 → 原点用客户区坐标
                                self._zoom_transform_or_reanchor(_fr, _fr.rect[0], _fr.rect[1],
                                                                 _ref_pitch, _ref_pitch * _cum)
                            else:
                                self._zoom_transform_or_reanchor(_fr, x, y, _ref_pitch, _ref_pitch * _cum)
            # 2026-11-12 漂移自愈②：内容与上次分析相同（dist≈0）但高频跟随已把框累积平移
            # 超 30px（假微位移攒出来的）——OCR 位置才是真相：把框恢复到 OCR 位置、
            # 清零累积、弃掉基线（下一 tick 重建，防止立刻再攒）。
            # 2026-11-12：漂移判断扩到两轴（垂直或水平任一超 30px 都算丢锁）
            _drift_total = abs(self._hf_drift_accum) + abs(getattr(self, "_hf_drift_accum_x", 0.0))
            # 2026-11-12 晚：30→10px——12-15px 的残留（窗口拖动后的滚动残量）肉眼可见
            # （用户报「一移动就错位」），30px 阈值下它永远自愈不了，只能等下次全量分析。
            # 加 2s 冷却：exp81 实测 10px 阈值下噪声漂移（-6px 级别）会在 1s 内重新攒够，
            # heal 完立刻再 heal，形成每秒一次的复位循环（框轻微抖动+日志刷屏）。
            _now_h = time.monotonic()
            # 2026-11-15 v34.3：置信度门——旧逻辑只要漂移超 10px 就「治愈」，但真的小滚动
            # （单次 -13px 步长、score 0.74，20:06:23 实测）同样超 10px，会被立刻拉回旧
            # OCR 位置 → 用户看到框「追上去又退回来」。现在只在近期（2s 内）被接受的位移
            # 呈「低置信蠕变」时才治：所有步长 ≤2px 且均分 <0.90（噪声抖动），或均分
            # <0.65（低置信）；真滚动（任一步长 ≥3px，或高置信 ≥0.90 的蠕变）不治——
            # 等 OCR 重锚更新参照位置（内容真没变时 OCR 只会把框放回原位，无害）。
            _moves = [m for m in getattr(self, "_hf_move_hist", []) if _now_h - m[0] <= 2.0]
            if _moves:
                _max_step = max(abs(m[1]) for m in _moves)
                _avg_score = sum(m[2] for m in _moves) / len(_moves)
                _noise_like = (_max_step <= 2 and _avg_score < 0.90) or _avg_score < 0.65
            else:
                _noise_like = True
            if (not frozen) and self._last_ocr_hits and _drift_total > 10 and _now_h >= getattr(self, "_drift_heal_cd", 0.0) and _noise_like:
                drifted = self._hf_drift_accum
                self._drift_heal_cd = _now_h + 2.0
                self._set_hits(list(self._last_ocr_hits))
                self._hf_drift_accum = 0.0
                self._hf_drift_accum_x = 0.0
                self._hf_move_hist = []
                self._hf_frac = 0.0
                self._hf_frac_x = 0.0
                self._hf_lead = 0          # 2026-11-19：外推量随基线一起清
                self._hf_vel_y = 0.0
                self._hf_pred_pending = 0.0
                self._hf_prev_profile = None
                self._hf_prev_col = None
                self._hf_prev_region = None
                # 2026-11-12：大漂移（≥100px）几乎必是真跳跃（快滚/换页/跳选）而非假微位移
                # 的慢漂移（几 px/s）——置丢锁标志，下一轮强制 OCR 重锚（内容真没变时
                # OCR 只会把框放回原位，无害）。
                if abs(drifted) >= 100:
                    self._hf_lost_lock = True
                print(f"[drift-heal] 内容未变但框漂移 {drifted:+.0f}px → 已恢复 OCR 位置"
                      + ("（丢锁→强制重锚）" if abs(drifted) >= 100 else ""), flush=True)
            self._set_status(f"{info.process}{follow_note or ' · ' + state.reason}")
            return

        # 鼠标正悬停在提示卡上时**不做 OCR**：卡片跟着鼠标走，采集瞬间与"询问它画在哪"之间
        # 会移动，抹不干净就会把卡片自己的文字读成新条款（实测会冒出近 1000px 宽的错位框）。
        # 这时用户在看卡片，不分析也不会漏——鼠标一离开卡片，下一轮立刻补上。
        if self.overlay_window is not None and self.overlay_window.hover_card_active():
            self._cycdbg("hover-card")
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
            self._cycdbg("budget")
            self.skipped += 1
            self._set_status(f"{info.process} · 本分钟扫描已达上限（{self.scan_budget_per_min} 次），稍后再扫")
            return
        if now_mono < self._next_scan_allowed and not force_now:
            # 「换文档了就该立刻扫」：目标文档变了就不再等冷却（见 _doc_changed）
            if not self._doc_changed:
                self._cycdbg("cooldown", f"{self._next_scan_allowed - now_mono:.1f}s")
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
            # 2026-11-15 v33：不等 OCR（7-30s）——先逐框 NCC 把框钉回自己的文字行。
            # 同一文档（滚动/重排/拖动残量）→ 约 0.6s 归位；换文档 → 模板对不上，
            # 框原地保留（keep-until-replaced），等下面的 OCR 结果替换。
            # 2026-11-15 v34.3：缩放甄别——行距变化 >12% 说明是缩放而非平移：逐框 NCC
            # 模板是旧尺度的 → 假匹配把框甩到屏幕边缘（20:06 实测：缩放+最大化，8 条框
            # 飞到屏幕左缘，4 秒后 OCR 才拉回）。改走即时仿射变换（毫秒级跟随）+ OCR
            # 精修；页面角点不可见时方法自身退回纯 OCR 重锚（框原地保留，不再乱飞）。
            _zp = self._line_pitch(frame_raw)
            _refp = getattr(self, "_ref_line_pitch", 0.0)
            # 2026-11-19：行距要连续两次测量一致才认定真缩放——启动/拖窗口时剖面容错率回落，
            # 单帧噪声就会触发仿射变换（日志里的 ratio=0.756 假缩放），框被按错误比例缩放。
            _zp_prev = getattr(self, "_zp_prev", 0.0)
            self._zp_prev = _zp
            _zp_stable = (_zp_prev > 0 and _zp > 0 and abs(_zp / _zp_prev - 1.0) <= 0.06)
            if _refp > 0 and _zp > 0 and _zp_stable and abs(_zp / _refp - 1.0) > 0.12:
                if self.child_mode:
                    self._zoom_transform_or_reanchor(frame_raw, frame_raw.rect[0], frame_raw.rect[1], _refp, _zp)
                else:
                    self._zoom_transform_or_reanchor(frame_raw, x, y, _refp, _zp)
            else:
                self._ncc_reposition_all(frame_raw)
            self_rects = []
            skip_merge = True
            self.changes_detected += 1

            if state.distance_analyzed >= self.wide_change_distance:
                # 2026-11-12 验收修复：画面变化若是**刚性平移**且拟合度高（≥0.90），说明只是
                # 窗口被拖走/大幅滚动，HF 跟随早已把框挪到了正确位置——此时**不清空**，
                # 只把当前帧登记为"已分析基线"（distance_analyzed 归零），让后面的常规分析
                # 悄悄刷新模板即可。旧逻辑一律"撤标注+整页重析"（为缩放/翻页设计），在
                # 拖窗/快滚上误触发 → 框消失 6 秒再弹回（用户录屏："用着用着突然就没了"）。
                # 真缩放/翻页的拟合度低（文字尺寸/布局变了，平移模型解释不了）→ 仍走清空。
                if self.anchors.last_score >= 0.90:
                    if self.tracker._last_analyzed_signature is None:
                        # 2026-11-12 晚：签名刚被强制路径（F9/测试触发）清空——inflight OCR
                        # 马上落地，apply 段会自然登记新基线。这里若抢先 mark_analyzed，
                        # 下一轮 dist 归零、no-analyze 闸吞掉 inflight job，结果成孤儿
                        # （exp89 实测：zoomsim 触发后 [003] 永不落地）。
                        print("[reanchor-translate] 签名已清空（强制重锚进行中）→ 保留框，等 OCR 结果登记基线", flush=True)
                    else:
                        print(f"[reanchor-translate] 画面变化=刚性平移（拟合 {self.anchors.last_score:.2f}）"
                              f"→ 保留框、更新分析基线，不清空不整页重析", flush=True)
                        self.tracker.mark_analyzed(state)
                        # 2026-11-19：刚性平移 = 内容没变（只是窗口被拖走/大幅滚动，框已被跟随挪到位），
                        # 再跑一次 5 秒 OCR 纯属浪费——拖窗口时每轮一次 → 用户体感"一打开就卡"。
                        self._skip_ocr_this_cycle = True
                else:
                    # 2026-11-15（v21 修）：先分清「用户在编辑」和「缩放/翻页/换文档」：
                    #   * 行距稳定（与基准偏差 ≤5%）→ 不是缩放；
                    #   * 同一文档（COM 文档名没变）→ 不是翻页/换文档；
                    #   → 只剩「内容编辑」一种可能：条款位置没动，旧框仍有效。
                    #     不撤——把当前帧登记为分析基线，让下一次常规分析悄悄刷新。
                    #   旧逻辑把编辑当「画面整体变了」→ 撤框 → 等下一次保活才恢复
                    #   = 用户看到的闪烁（12 条瞬间消失、5 分钟后才回来）。
                    _keep_as_edit = False
                    _cur_pitch = 0.0
                    _cur_name = None
                    _prev_name = getattr(self, "_last_analyzed_doc_name", None)
                    try:
                        # 现值与基准**同一区域**测量（基准区域 = 上次分析的 OCR 行并集）
                        _region = getattr(self, "_ref_line_pitch_region", None) or self.clip_rect()
                        _cur_pitch = self._line_pitch_region(frame_raw, _region)
                        _ref_pitch = getattr(self, "_ref_line_pitch", 0.0)
                        # 同一文档：COM 文档名为准；COM 偶发失败 → 退回窗口标题
                        _cur_ref = self.resolver.resolve(info)
                        _cur_name = (_cur_ref.name if _cur_ref is not None and _cur_ref.name else None)
                        if not _cur_name:
                            _cur_name = (info.title or "").split(" - ")[0].strip() or None
                        _norm = lambda s: (s or "").replace("*", "").strip()
                        _same_doc = bool(_prev_name) and bool(_cur_name) and _norm(_cur_name) == _norm(_prev_name)
                        # 明确缩放：两个行距都有效且偏差 >15%（真实缩放步长 ≥25% 能抓住；
                        # 同区域测量的噪声 ≤10% 放过；10% 细缩放保留框，等保活精修）
                        _zoom = (_ref_pitch > 0 and _cur_pitch > 0
                                 and abs(_cur_pitch - _ref_pitch) / _ref_pitch > 0.15)
                        _keep_as_edit = _same_doc and not _zoom
                        # 2026-11-20 02:15：**强制保留旧框**——实测 [reset] 24 次把框集合反复
                        # 重排，用户看到的就是"框乱跳/还是不行"。reset 的收益（换页面后重排）
                        # 远小于代价；换文档仍走 doc_changed 分支重新分析。
                        _keep_as_edit = True
                    except Exception:
                        pass
                    if _keep_as_edit:
                        print(f"[reanchor-edit] 行距稳定({_cur_pitch:.1f}/{self._ref_line_pitch:.1f}px) + 同一文档({_cur_name})"
                              f" → 判定为用户编辑，保留旧框、登记基线", flush=True)
                        if self.tracker._last_analyzed_signature is not None:
                            self.tracker.mark_analyzed(state)
                            # 2026-11-19：同一文档 + 行距稳定 = 位置没变，旧框仍准；跳过本轮冗余 OCR。
                            self._skip_ocr_this_cycle = True
                    else:
                        # 整体变了（缩放 / 翻页 / 换文档）：旧框的尺寸也没意义了，先撤掉，
                        # 并按"整个可见页面"重新分析——只看阅读区的话屏幕上其它条款会没标注，
                        # 用户看到的正是"数量变了"。
                        print("[reset] 画面整体变了（缩放/翻页）→ 按整个可见页面重新分析（新结果到达前保留旧框）", flush=True)
                        self.anchors.clear()
                        # 2026-11-15（v26）：不再立即清框——整页分析要 ~10s，立即清零 =
                        # 用户看到 10 秒空白（「框没了」）。保留旧框直到新分析到达替换：
                        # 位置/尺寸略有偏差也好过消失（真缩放/翻页的偏差在下一轮精修收敛）。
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
                            self._relabel_frame_client(frame_raw, info.client_origin)

        # 防自污染：只有"旧框位置可信"时才抹平
        frame = frame_raw
        if self_rects:
            frame = capture.mask_regions(frame_raw, self_rects)

        # ── OCR 异步化：识别本身（1.5–9 s）交给 worker 线程。
        #    以前它在主循环里同步跑：OCR 期间高频跟随整个冻结，
        #    那时你滚动/拖窗口，框要等好几秒才追上（录屏里"不能实时反应过来"）。
        #    现在：主循环继续高频跟随；下一轮结果就绪时在这里应用，
        #    并用 reproject 把结果对齐到"当前帧"（补偿 OCR 期间的窗口移动/滚动）。
        # 2026-11-19：上一段已判定「框位置可信、内容没变」时跳过本轮 OCR（省 5 秒 CPU/每次拖窗）；
        # 只有没有在途任务时才跳过——在途结果该收还是要收。
        if self._skip_ocr_this_cycle and self._ocr_job is None:
            self._skip_ocr_this_cycle = False
            return    # 框已对齐，不打扰用户看状态栏
        self._skip_ocr_this_cycle = False
        # 2026-11-20 01:10：**关闭自动重扫**（用户实测：滚动中框被反复重排/乱跳）。
        # 只在两种情况下允许发起新的 OCR：①用户强制（F9 / 点悬浮岛）②换了文档。
        # 其余时候：滚动交给像素跟随，框的对应关系保持不变。
        if (self._ocr_job is None and not force_now
                and not getattr(self, "_doc_changed", False)
                and self._current_hits()):
            self._cycdbg("no-auto-rescan", "有框且非强制 → 跳过自动重扫")
            self.skipped += 1
            return
        if self._ocr_job is None or force_now:
            if self._ocr_job is not None:
                # F9 强制重扫：顶掉进行中的 OCR（其结果按 gen 作废）
                self._discard_ocr_job()
            job = {
                "frame": frame,
                "placement": (x, y, w, h),
                "placement_obj": placement,
                "info": info,
                "self_rects": self_rects,
                "state": state,
                "result": None,
                "error": None,
                "done": threading.Event(),
                "gen": self._ocr_gen,
            }
            job["t0"] = time.monotonic()
            self._ocr_job = job
            t = threading.Thread(target=self._ocr_worker, args=(job,), name="sentinel-ocr", daemon=True)
            job["thread"] = t
            t.start()
            print(f"[dispatch] OCR 发起 gen={job['gen']} roi=({x},{y},{w}x{h}) reason={state.reason}", flush=True)
            # 发起即消费"换文档要用大窗"挂起标记（取窗决策在发起时已做）
            self._pending_wide_roi = False
            self._set_status(f"{info.process} · 后台识别中，框实时跟随")
            return
        job = self._ocr_job
        if job["done"].wait(0):
            self._ocr_job = None
            if job["gen"] != self._ocr_gen:
                self._set_status(f"{info.process} · 过期 OCR 结果已丢弃")
                return
            ocr_result = job["result"]
            if ocr_result is None:
                print(f"[ocr] worker 异常: {type(job['error']).__name__}: {job['error']}", flush=True)
                self._set_status(f"{info.process} · OCR 失败，下一轮重试")
                return
            # 当前轮现场（最终对齐用）；随后切到发起 OCR 时的现场
            cur_frame_raw = frame_raw
            cur_info = info
            cur_self_rects = self_rects
            frame = job["frame"]
            x, y, w, h = job["placement"]
            placement = job["placement_obj"]
            info = job["info"]
            self_rects = job["self_rects"]
            state = job["state"]
            self._ocr_align = True
            self._pending_wide_roi = False
        else:
            # 2026-11-12 晚：OCR 挂起保护（BUG B 实测：PaddleOCR 偶发卡死，job 永不完成，
            # 框被丢弃后永远回不来，用户只能反复按 F9）。超过 15s 未完成 → 丢弃 + 强制重扫。
            if time.monotonic() - job.get("t0", time.monotonic()) > 15:
                print(f"[ocr] 超时丢弃 gen={job['gen']}（>15s 未完成），重建引擎并强制重扫", flush=True)
                self._set_status(f"{info.process} · OCR 超时，重建引擎重新识别中")
                try:
                    ocr_vision.reset_engine(f"OCR 超时 gen={job['gen']}")
                except Exception as _e:
                    print(f"[ocr] 引擎重建异常: {_e}", flush=True)
                self._discard_ocr_job()
                self._force_next_analyze = True
                return
            # OCR 还在跑：上面的轻量跟随已把框实时挪好了，这一轮让路
            self._cycdbg("ocr-inflight", f"gen={job['gen']}")
            self.skipped += 1
            self._set_status(f"{info.process} · 后台识别中，框实时跟随")
            return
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
        # 2026-11-15（v21）：记住最近分析的文档名，供「编辑 vs 换文档」判定用
        if ref is not None and ref.name:
            self._last_analyzed_doc_name = ref.name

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
            self._set_status(f"{info.process} · 非合同内容")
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
                print(f"[无风险] {doc_title_now or doc_path_now or '未命名'}：逐条筛过，"
                      f"未发现可标的问题条款（已入库）｜{src_note}", flush=True)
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
        # 2026-11-15（v19 修）：文档清单模式下，新结论 0 条但旧结论还在屏上 →
        # 多半是 locator 的瞬时失配（OCR 行切分噪声，同屏内容一会儿 70 行一会儿 58 行），
        # 不是「条款消失了」。清零好框再等 5 分钟保活恢复 = 用户看到的闪烁。
        # 这种情况放宽合并：保留旧结论（后面 refine 会把位置重新钉回墨水缘）。
        if skip_merge and outcome.hits:
            kept_covered = 0
        else:
            outcome.hits, kept_covered = self._keep_covered_hits(
                outcome.hits, self_rects, info, trust_old=(not content_moved) or confident)
        if kept_covered:
            print(f"[merge] 保留 {kept_covered} 条仍在画面上的既有结论", flush=True)

        # 手动"重新框选"的兜底：按下去那一瞬间画面可能正好被别的窗口挡住 / 正在重排 /
        # 自己的卡片盖着正文，这一帧就一条都定位不到。**绝不能因此把好框弄丢**——
        # 用户按这个键是想"补框"，不是想清空。
        self._rescan_fallback(outcome)

        # 位置先验（2026-11-12 深夜）：重锚后的新位置必须贴近「旧位置+本轮位移」，
        # 防文本匹配器把命中绑到相似行（滚动时实测跳一行、框悬在空档）。
        self._apply_positional_prior(outcome.hits, frame)
        # 2026-11-13：最终像素级精化——无论框来自新 OCR 还是保留的旧位，都把 Y 重锚到
        # 本帧真实墨水缘（OCR bbox 抖动 10-15px 的根治；保留旧位漂离文字时也能自愈回贴）。
        for _h in outcome.hits:
            _h.rect = self._refine_rect_to_ink(frame, _h.rect)

        self.tracker.mark_analyzed(state)
        self.cycles += 1
        # 记账并设冷却：默认**固定 3 秒**（用户要求）；机器很忙时按 _cooldown_scale 拉长。
        scan_seconds = max(0.2, (getattr(ocr_result, "elapsed_ms", 0.0) or 0.0) / 1000.0)
        self._scan_times.append(time.monotonic())
        base_cooldown = self.scan_cooldown_s if self.scan_cooldown_s else scan_seconds * self.cooldown_factor
        self._next_scan_allowed = time.monotonic() + base_cooldown * self._cooldown_scale
        # 屏幕文本已在 OCR 之后立刻累积过（见上，浏览器页面靠它攒出整份正文），这里不再重复
        self._decorate_hits(outcome.hits, frame)
        # 保留展开/决策状态，再把新结论登记为锚点
        # 2026-11-12 延迟重构：重锚拆两段——
        #   ① prepare（重活：整帧灰度 + 模板 + 全帧剖面，~40-70ms）在锁外；
        #   ② commit（轻）+ 状态写入在锁内，与 HF 线程的跟随平移互斥（RLock）。
        # 原来整块（含重活）都在锁里 → HF tick 最长被卡 188ms、Qt snapshot 等锁 42-64ms。
        if self.child_mode:
            _co = info.client_origin
            # 2026-11-15（v30）：(0,0)=瞬时失败 → 回退最后已知好原点（同 _relabel_frame_client）
            if _co is not None and _co[0] == 0 and _co[1] == 0:
                _co = self._last_client_origin
            _roi_o = (x - (_co[0] if _co else 0), y - (_co[1] if _co else 0))
            _win_o = (0, 0)
        else:
            _roi_o = (x, y)
            _win_o = info.client_origin
        reanchor_data = self.anchors.prepare_reanchor(
            outcome.hits, frame, roi_origin=_roi_o,
            window_origin=_win_o, hwnd=info.hwnd)
        with self.lock:
            self.anchors.remember_ui_state(self._current_hits())
            self.anchors.restore_ui_state(outcome.hits)
            self.anchors.commit_reanchor(reanchor_data)
            # 2026-11-12 晚：0 可见抖动保护——画面与上次分析几乎相同（dist≈0）但这次
            # OCR 少读了几行、一条都没定位到（PaddleOCR 非确定性，实测 41→30 行、12→0 可见）。
            # 文档清单模式下 outcome.hits 可能有十几条（含屏外的），不能只看列表是否为空，
            # 要看「本次 ROI 内可见几条」。可见 0 条且画面没动 → 保留上次的好框；
            # 画面真变了（翻页/滚动/缩放）才允许清空。否则用户看到「框没了」，
            # 且隐藏期不分析 → 框永远回不来（死锁，用户被迫反复按 F9）。
            _new_hits = outcome.hits
            # 2026-11-15 子窗口模式：ROI 是屏幕坐标、框是客户区坐标 → ROI 先换算到客户区再比
            if self.child_mode:
                _co2 = info.client_origin
                if _co2 is not None and _co2[0] == 0 and _co2[1] == 0:
                    _co2 = self._last_client_origin
                _rx0, _ry0 = x - (_co2[0] if _co2 else 0), y - (_co2[1] if _co2 else 0)
            else:
                _rx0, _ry0 = x, y
            _rx1, _ry1 = _rx0 + w, _ry0 + h
            def _in_roi(h):
                hx0, hy0, hx1, hy1 = h.rect
                return not (hx1 < _rx0 or hx0 > _rx1 or hy1 < _ry0 or hy0 > _ry1)
            _nvis = sum(1 for h in _new_hits if _in_roi(h))
            if _nvis == 0 and not content_moved:
                _prev = getattr(self, "_last_good_ocr_hits", None) or []
                _prev_vis = sum(1 for h in _prev if _in_roi(h))
                if _prev_vis > 0:
                    print(f"[0hits] 可见 0 条但画面未变（与上次分析 {state.distance_analyzed:.4f}），保留上次 {len(_prev)} 条（{_prev_vis} 可见）", flush=True)
                    _new_hits = list(_prev)
                    _nvis = _prev_vis
            if _nvis > 0:
                self._last_good_ocr_hits = list(_new_hits)
            # 2026-11-20 01:02：**内容没变就不许换框集合**。
            # 实测：画面逐帧完全一致（dy=0、相关 1.00），框数量却在 22.9s/25.9s 各骤降一次，
            # 用户看到的就是"滚动时框乱跳"。规则：画面与上次分析差异 < big_change_distance
            # 且当前已有框时，保留现有框，只补充新出现的（不删除、不替换）。
            try:
                _unchanged = (state.distance_analyzed < self.big_change_distance)
                _cur = self._current_hits()
                if _unchanged and _cur:
                    _cur_ids = {h.hit_id for h in _cur}
                    _add = [h for h in _new_hits if h.hit_id not in _cur_ids]
                    if _add:
                        _new_hits = list(_cur) + _add
                        print(f"[keep-hits] 画面未变 → 保留 {len(_cur)} 条，补充 {len(_add)} 条", flush=True)
                    else:
                        _new_hits = list(_cur)
            except Exception:
                pass
            # 2026-11-20 03:50：过滤退化框（高度/宽度异常 = 空框，用户看到"框住空气"）。
            try:
                _clean = []
                for _h in _new_hits:
                    _x0, _y0, _x1, _y1 = _h.rect
                    if (_y1 - _y0) >= 10 and (_x1 - _x0) >= 40:
                        _clean.append(_h)
                if len(_clean) != len(_new_hits):
                    print(f"[clean] 过滤退化框 {len(_new_hits) - len(_clean)} 条", flush=True)
                    _new_hits = _clean
            except Exception:
                pass
            self._set_hits(_new_hits)
            # 2026-11-20 04:05：**每次 OCR 落地后做一次逐框精配**（只跑一次，~0.6s）。
            # OCR 的行框本身有半行误差，用刚抓的帧做模板匹配把每个框钉回自己的文字行，
            # 精度从"半行"收敛到 1~3px。用户要求"准确度再高一点"。
            try:
                _nfix = self._ncc_reposition_all(frame_raw)
                if _nfix:
                    print(f"[ncc-refine] 逐框精配 {_nfix} 条", flush=True)
            except Exception as _ne:
                print(f"[ncc-refine] 跳过 {type(_ne).__name__}", flush=True)
            # 2026-11-12 晚：行距基准 = 本次分析帧的行距（缩放探测的参照系）
            # 2026-11-13 v11 共识门：全帧剖面是双峰的——文档正文行距 31.2px 与
            # 头部/其他文本块的 23px 交替胜出（实测 23↔31.2 每 4-5s 翻转，文档
            # 根本没缩放！）。基准跟着翻 → 累积乘积触发器收到 1.356/0.737 的伪
            # 缩放比 → zoom-xform 以 4.63/0.216 极端比例反复拉伸/清除框（用户
            # 看到框闪烁消失）。
            # 规则：新测量偏离现基准 >10% → 记为候选，不采纳；下一测量与候选
            # 一致（±10%）→ 采纳为新基准（真实缩放会持续，双峰翻转不会连续
            # 两次相同）。否则照常更新。
            # 2026-11-15（v24）：基准统一在「阅读区」（OCR 行并集）上测——无论分析帧
            # 是整页还是裁剪区，基准与重锚现值同区域可比（旧：整页 37px 对裁剪区
            # 25.5px → 误判缩放 → 清框闪烁）。
            _u0, _u1 = frame.rect[0], frame.rect[1]
            _u2, _u3 = frame.rect[0], frame.rect[1]
            for _ln in ocr_result.lines:
                _b = _ln.bbox
                _u0 = min(_u0, frame.rect[0] + _b[0])
                _u1 = min(_u1, frame.rect[1] + _b[1])
                _u2 = max(_u2, frame.rect[0] + _b[2])
                _u3 = max(_u3, frame.rect[1] + _b[3])
            _lp = self._line_pitch_region(frame, (_u0, _u1, _u2, _u3))
            # 2026-11-15（v25）：记住基准的测量区域——重锚判定时现值用**同一区域**测，
            # 彻底消除「整页 37px vs 裁剪区 25.5px」的区域失配（同一画面两种配方
            # 差 45% → 误判缩放 → 清框闪烁）。
            self._ref_line_pitch_region = (_u0, _u1, _u2, _u3)
            if _lp > 0:
                _old_pitch = getattr(self, "_ref_line_pitch", 0.0)
                _cand = getattr(self, "_pitch_candidate", 0.0)
                if _old_pitch > 0 and abs(_lp - _old_pitch) / _old_pitch > 0.10:
                    if _cand > 0 and abs(_lp - _cand) / _cand <= 0.10:
                        self._ref_line_pitch = _lp
                        self._pitch_candidate = 0.0
                        print(f"[pitch] 基准变更 {_old_pitch:.1f}->{_lp:.1f}（连续两次一致，判定真实缩放）", flush=True)
                    else:
                        self._pitch_candidate = _lp
                        print(f"[pitch] 测量 {_lp:.1f} 偏离基准 {_old_pitch:.1f} 超10%，暂列候选（等第二次一致）", flush=True)
                else:
                    self._ref_line_pitch = _lp
                    self._pitch_candidate = 0.0
                _pc = self._page_corner(frame)
                if _pc is not None:
                    # 2026-11-15 子窗口模式：页角基准须与客户区同空间（zoom 变换与框同空间）；
                    # 旧代码加的是屏幕原点 → child 模式下偏差一个客户区原点
                    if self.child_mode:
                        self._ref_page_corner = (_pc[0] + x - info.client_origin[0], _pc[1] + y - info.client_origin[1])
                    else:
                        self._ref_page_corner = (_pc[0] + x, _pc[1] + y)  # frame→屏幕（顶层模式）
                print(f"[pitch] 行距基准 {self._ref_line_pitch:.1f}px（全帧剖面）", flush=True)
            # 2026-11-15 子窗口模式：裁剪区须客户区坐标（覆盖层/遮挡探针同空间）；
            # 旧代码传屏幕原点 → child 下裁剪区成屏幕坐标 → _occ_region 再加客户区原点 →
            # 探针右飞 3000px 采到桌面 → white=0 → 误判遮挡 → 框隐藏/恢复 1s 周期振荡（实测）
            if self.child_mode:
                self._update_clip_rect(ocr_result, (x - info.client_origin[0], y - info.client_origin[1]))
            else:
                self._update_clip_rect(ocr_result, (x, y))   # 2026-11-12：重算裁剪区（全量分析 = 重新锚定）
            # 2026-11-12：全量分析刚成功 → 失效遮挡检测基线，下个 _track_occlusion tick
            # 从当前屏幕重建。隐藏期间保留文档基线（遮挡物撤掉后靠它判"露出"；
            # 隐藏期的分析读到的是遮挡物，若失效会让框刚隐藏又被判恢复）。
            if not self._hidden:
                self._occ_baseline_prof = None
                self._occ_baseline_region = None
            # 全量分析刚把锚点钉到准确位置：高频跟随的基线与预平移量清零
            self._hf_prev_profile = None
            self._hf_prev_region = None
            self._hf_pre_dx = 0.0
            self._hf_pre_dy = 0.0
            self._hf_low_streak = 0
            # 位置是绝对重设的 → 速度前导/速度估计作废（否则旧前导叠在新位置上）
            self._win_vel = [0.0, 0.0]
            self._win_lead = [0.0, 0.0]
            self._win_stop_n = 0
            # 2026-11-12 漂移自愈：记录 OCR 位置（真相基准）并清零漂移累积
            self._last_ocr_hits = list(outcome.hits)
            self._hf_drift_accum = 0.0
            self._hf_drift_accum_x = 0.0
            self._hf_frac = 0.0
            self._hf_frac_x = 0.0
            self._hf_lead = 0            # 2026-11-19：外推量随重锚清零
            self._hf_vel_y = 0.0
            self._hf_pred_pending = 0.0
            self._hf_prev_col = None  # 2026-11-12：重锚后列基线重建
            self._hf_lost_lock = False  # 重新锚定完成
        # ── 对齐（仅异步 OCR 需要）：结果是"发起 OCR 时那帧"上算的（可能已是几秒前）。
        #    OCR 期间窗口移动过/文档滚过 → 框还在旧位置。
        #    复用 reproject：锚点基线是旧帧剖面，与当前帧相关出总位移（窗口+内容），
        #    把框挪到位并把基线更新到当前帧。
        if self._ocr_align:
            self._ocr_align = False
            saved_rows, saved_cols = self.anchors.max_shift_rows, self.anchors.max_shift_cols
            self.anchors.max_shift_rows = max(saved_rows, 60)
            self.anchors.max_shift_cols = max(saved_cols, 60)
            try:
                # 2026-11-15（v31）：子窗口模式窗口原点恒 (0,0)（客户区空间）——
                # 以前这里传 cur_info.client_origin（屏幕坐标 3000,150）→ reproject 算出
                # dx_win=(3000,150) → 判"窗口移动" → 所有锚点整体 +（3000,150）→ 框跳到
                # 屏幕坐标、子窗口里不可见；下次重锚又归 (0,0) → 框在两套坐标间振荡
                # （v26-v30 实测：h0 在 (201,235) 与 (3199,385) 之间来回跳）。
                _wo_a = (0, 0) if self.child_mode else cur_info.client_origin
                dy_a, score_a = self.anchors.reproject(
                    cur_frame_raw, roi_origin=self.anchors._roi_origin,
                    window_origin=_wo_a, hwnd=cur_info.hwnd,
                    exclude_rects=cur_self_rects, pre_shift=(0.0, 0.0))
            finally:
                self.anchors.max_shift_rows = saved_rows
                self.anchors.max_shift_cols = saved_cols
            visible, dropped = self.anchors.apply_to_hits(self._current_hits())
            self._set_hits(visible)
            wx, wy = self.anchors.last_window_delta
            if abs(dy_a) >= 3 or abs(wx) + abs(wy) >= 2:
                print(f"[align] OCR 耗时 {ocr_result.elapsed_ms / 1000.0:.1f}s，期间画面移动 {dy_a:+.0f}px"
                      f"（score {score_a:.2f}）→ 框已对齐", flush=True)
        self._feed_agent(outcome, info)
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
        # 2026-11-12 延迟重构：边线 2px→4px。滚动时框在动，采集有 16-30ms 滞后，
        # 上一帧的旧边线离新位置几像素——加宽后一并盖住，省得靠历史堆矩形。
        band = 4
        out: list[tuple[int, int, int, int]] = []
        # 2026-11-12 晚：隐藏时也按「最后一批框的边线位置」抹——让遮挡剖面在带框/不带框
        # 两种状态下保持一致。否则边线行在「抹掉(纸面)」与「彩色实线」之间交替，
        # NCC 在 1.000/0.23 之间振荡 → 框 闪一下藏一下（用户视频里的闪烁）。
        _hits = self._current_hits()
        if _hits:
            self._last_mask_hits = list(_hits)
        else:
            _hits = getattr(self, "_last_mask_hits", [])
        for hit in _hits:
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
                stamped = [(r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad) for r in fresh]
                # 2026-11-12 延迟重构：去重——卡片/胶囊不动就不重复入历史（原来每 16ms 都入，
                # 0.7s 窗口堆 40+ 项 × 2-3 矩形 ≈ 150 个矩形，逐个 numpy 填充要 10ms）。
                if stamped != getattr(self, "_drawn_last", None):
                    self._drawn_last = stamped
                    self._drawn_recent.append((now, stamped))
        self._drawn_recent = [item for item in self._drawn_recent if now - item[0] <= memory_s]
        # 2026-11-12 延迟重构：历史上限 12 项（≈0.2s，足够覆盖采集滞后；防鼠标狂动时堆爆）
        if len(self._drawn_recent) > 12:
            del self._drawn_recent[:-12]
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

    def _com_fallback_rects(self, findings, got, frame) -> dict:
        """2026-11-20：OCR 定位失败时（缩放重排），用 WPS COM 段落坐标补框。

        校准：用本轮已定位成功的条款（OCR 区域 + 段落 Information 坐标）拟合
        「文档坐标 → 屏幕像素」的线性映射；再对失败条款用同一映射投影。
        """
        try:
            import comtypes.client as _cc
            import numpy as np
            import re as _re
        except Exception:
            return {}
        _punct = _re.compile(r"[\s，。、；：！？“”‘’（）()《》【】\[\]…·,.;:!?\"'<>|/\\—_\-]+")
        def _nrm(s):
            return _punct.sub("", (s or "")).lower()
        app = getattr(self, "_com_app", None)
        if app is None:
            for pid in ("kwps.Application", "KWps.Application", "Word.Application"):
                try:
                    app = _cc.GetActiveObject(pid)
                    break
                except Exception:
                    continue
            if app is None:
                return {}
            self._com_app = app
        try:
            doc = app.ActiveDocument
            n = doc.Paragraphs.Count
        except Exception:
            self._com_app = None
            return {}
        paras = []
        try:
            for i in range(1, n + 1):
                r = doc.Paragraphs.Item(i).Range
                t = _nrm(r.Text)
                if not t:
                    continue
                paras.append((t, float(r.Information(5)), float(r.Information(6))))
        except Exception:
            return {}
        if not paras:
            return {}
        from difflib import SequenceMatcher as _SM
        _ev_cache = {}

        def _lcs_ratio(nt, pt):
            """最长公共子串长度 / evidence 长度（抗重排/抗拼接顺序变化的并行匹配）。"""
            if not nt or not pt:
                return 0.0
            if pt in nt:
                return 1.0
            sm = _SM(None, nt, pt)
            m = sm.find_longest_match(0, len(nt), 0, len(pt))
            return m.size / max(1, len(nt))

        def best_para(text):
            nt = _nrm(text)
            if not nt:
                return None
            if nt in _ev_cache:
                return _ev_cache[nt]
            best = None
            for (pt, hx, vy) in paras:
                frac = _lcs_ratio(nt, pt)
                if frac > 0.5 and (best is None or frac > best[0]):
                    best = (frac, hx, vy)
            _ev_cache[nt] = best
            return best
        pairs = []
        for f in findings:
            reg = got.get(f.finding_id)
            if reg is None:
                continue
            bp = best_para(f.evidence)
            if bp is None:
                continue
            pairs.append((bp[1], bp[2], reg.rect[0], reg.rect[1]))
        if len(pairs) < 3:
            return {}
        hx_arr = np.array([p[0] for p in pairs], float)
        vy_arr = np.array([p[1] for p in pairs], float)
        sx_arr = np.array([p[2] for p in pairs], float)
        sy_arr = np.array([p[3] for p in pairs], float)
        # 2026-11-20 08:20：缩放重排时 OCR 行是碎片，"多行拟合"会被错误配对拉偏
        # （实测 200% 拟合残差 0.0 但整体偏 96px）。改用**单点标定**：
        #   * scale 用理论值 2.0*zoom/100（由 100% 标定外推，稳定）；
        #   * 取命中框最靠上的一条（其 OCR 区域 y 最可信）当锚，y0 = 该点 OCR y - scale*vy。
        # 不依赖多行配对 → 重排不会把整体带偏。
        try:
            _zoom = float(app.ActiveWindow.View.Zoom.Percentage)
        except Exception:
            _zoom = 100.0
        scale = 2.0 * (_zoom / 100.0)
        if not (0.5 <= scale <= 12.0):
            return {}
        _top = None
        for f in findings:
            reg = got.get(f.finding_id)
            if reg is None:
                continue
            bp = best_para(f.evidence)
            if bp is None:
                continue
            if _top is None or reg.rect[1] < _top[3]:
                _top = (bp[1], bp[2], reg.rect[0], reg.rect[1])
        if _top is None:
            return {}
        _hx_t, _vy_t, _rx_t, _ry_t = _top
        y0 = _ry_t - scale * _vy_t
        _xs = []
        for f in findings:
            reg = got.get(f.finding_id)
            if reg is None:
                continue
            bp = best_para(f.evidence)
            if bp is None:
                continue
            _xs.append(reg.rect[0] - scale * bp[1])
        x0 = float(np.median(_xs)) if _xs else (_rx_t - scale * _hx_t)
        out = {}
        for f in findings:
            bp = best_para(f.evidence)
            if bp is None:
                continue
            hx, vy = bp[1], bp[2]
            x = scale * hx + x0
            y = scale * vy + y0
            reg = got.get(f.finding_id)
            if reg is not None:
                w = float(reg.rect[2] - reg.rect[0])
                h = float(reg.rect[3] - reg.rect[1])
            else:
                a = self.anchors.anchors.get(f.finding_id)
                if a is None:
                    continue
                w = float(a.rect[2] - a.rect[0])
                h = float(a.rect[3] - a.rect[1])
            out[f.finding_id] = (int(round(x)), int(round(y)),
                                 int(round(x + w)), int(round(y + h)))
        if out:
            print(f"[com-anchor] {len(out)} 条权威定位（scale={scale:.3f} x0={x0:.0f} y0={y0:.0f} 锚 vy={_vy_t:.1f}@y={_ry_t:.0f}）", flush=True)
        return out

    def _locate_findings(self, findings, ocr, frame) -> list[Hit]:
        """把"文档级结论清单"投影到当前画面：找得到就画框，找不到就画。

        2026-11-20：新增 COM 兜底——OCR 因缩放重排定位失败时，用段落 Information
        坐标 + 本轮成功条款校准的线性映射补框（文档坐标不随重排改变）。
        """
        lines = self._original_panel_lines(ocr)
        if lines is not ocr.lines:
            import copy as _copy
            ocr = _copy.copy(ocr)
            ocr.lines = lines
        got = {}
        for f in findings:
            regions = locate_mod.find_evidence_regions(f.evidence, ocr, frame)
            if regions:
                got[f.finding_id] = regions[0]
        com_rects = {}
        try:
            com_rects = self._com_fallback_rects(findings, got, frame)
        except Exception as e:
            print(f"[com-anchor] {type(e).__name__}: {e}", flush=True)
        hits: list[Hit] = []
        for f in findings:
            best = got.get(f.finding_id)
            rect = None
            score = 1.0
            if f.finding_id in com_rects:
                rect = com_rects[f.finding_id]
                score = float(getattr(best, "score", 0.9)) if best is not None else 0.85
            elif best is not None:
                bx0, by0, bx1, by1 = best.rect
                pad = 3
                rect = (bx0 - pad, by0 - pad, bx1 + pad, by1 + pad)
                rect = self._refine_rect_to_ink(frame, rect)
                score = float(getattr(best, "score", 1.0))
            if rect is None:
                continue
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
                confidence=round(0.5 + 0.5 * score, 3),
                source=f.source,
                marks=[],
                reference_name=getattr(f, "reference_name", ""),
                reference_text=getattr(f, "reference_text", ""),
                reference_code=getattr(f, "reference_code", ""),
                page_number=getattr(f, "page_number", 0) or 0,
                clause_number=str(getattr(f, "clause_number", "") or ""),
                category=str(getattr(f, "category", "") or ""),
                potential_impact=getattr(f, "potential_impact", "") or "",
                source_label=getattr(f, "source_label", "") or "",
                risk_confidence=float(getattr(f, "confidence", 0.0) or 0.0),
                risk_id=int(getattr(f, "risk_id", 0) or 0),
                contract_id=int(getattr(f, "contract_id", 0) or 0),
                variants=self._variants_for(f),
                ai_variant=self._ai_variant_for(f),
                decision=self._decision_for(f.finding_id),
            ))
        return hits
    def _refine_rect_to_ink(self, frame, rect) -> tuple:
        """像素级精化：把框的 Y 重锚到框内文字的真实墨水上下缘（2026-11-13）。

        OCR 给的是检测器输出的几何 bbox——同一行文字，bbox 的高/位置在不同轮次之间
        会漂 10-15px（本机遥测实测：框高 26/27/31/32/33/34/38 七种取值，对应 off
        -20..+15px）。框直接吃 bbox 就跟着漂——用户看到「有时贴字、有时悬空」。
        墨水的上下缘由像素决定，同一行是稳定的：取框邻域内暗像素行的 min/max，
        框的 y0/y1 重设为 墨水缘 ±3px。水平方向不动（文字的左右范围稳定，且框宽
        要包住整句）。

        保守条件（不满足就原样返回，绝不让框变差）：
          * 邻域内墨水行 ≥4 行（有足够墨量）；
          * 墨水跨度 ≥6px（不是一点噪点）；
          * 墨水上下缘与原框边缘距离 ≤18px（没抓到相邻行的墨）。
        """
        try:
            import numpy as np
            src = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 4)
            lum = src[:, :, :3].astype(np.float32).mean(axis=2)
        except Exception:
            return rect
        x0, y0, x1, y1 = (int(v) for v in rect)
        # 2026-11-13 v5 关键修复：rect 是**屏幕坐标**，frame 是 ROI 裁剪帧——
        # 之前直接混用导致 X1-X0 恒为负、函数静默早退（[inkrefine] 从未打过，
        # 历次实验的框其实都是裸 OCR bbox）。现在用 frame.rect 做原点转换。
        fr = getattr(frame, "rect", None)
        ox, oy = (int(fr[0]), int(fr[1])) if fr else (0, 0)
        fx0, fy0, fx1, fy1 = x0 - ox, y0 - oy, x1 - ox, y1 - oy
        X0 = max(0, fx0 - 4)
        X1 = min(frame.width, fx1 + 4)
        Y0 = max(0, fy0 - 50)
        Y1 = min(frame.height, fy1 + 50)
        if X1 - X0 < 20 or Y1 - Y0 < 10:
            return rect
        strip = lum[Y0:Y1, X0:X1]
        row_dark = 255.0 - strip.mean(axis=1)
        # 2026-11-13 v7：墨水行判定用「深暗像素占比」（<150）。双阈值：
        #   * 框内选墨用 0.008（松）——WGC 抓取的空白行 frac ≤0.001，干净；
        #     换行末尾的短行（「验收。」2 字）实测 frac ≈0.01，只有松阈值够得着，
        #     框内窗口又限在本框矩形里，松了也不会吞到框外的标题/邻段。
        #   * 邻域回退（框内没墨、框整体偏了）用 0.03（严）——邻域 ±50px 里有
        #     标题等弱墨行（实测 frac 0.01-0.02），严阈值防误吞。
        # 全行平均会被行宽稀释（短行漏检）；0.02/<180 太松会把晕圈行吞进来
        # （实测框高 47..95 膨胀振荡）。
        row_frac = (strip < 150.0).mean(axis=1)

        def _clusters(mask) -> list:
            out, start = [], None
            for i, m in enumerate(mask):
                if m and start is None:
                    start = i
                elif not m and start is not None:
                    out.append((start, i - 1))
                    start = None
            if start is not None:
                out.append((start, len(mask) - 1))
            return out

        clusters = _clusters(row_frac > 0.03)          # 严：邻域回退用
        clusters_loose = _clusters(row_frac > 0.008)   # 松：框内选墨用
        if not clusters and not clusters_loose:
            return rect  # 邻域里完全没有墨 → 无从精化
        c = (fy0 + fy1) / 2.0 - Y0
        _pitch = getattr(self, "_ref_line_pitch", 0.0) or 31.0
        # 2026-11-13 v4：优先「框内墨水」。框大致在位时（OCR bbox 的位置基本对，
        # 只是高/边不准），框矩形内的墨水就是它该包的文本——直接重锚到框内墨水的
        # 上下缘。这比邻域簇法稳：邻域里的相邻行（标题/下一段）不会参与投票，
        # 框中心偏下时也不会把锚点错选到下一段（v3 在「验收标准」框上就栽在这）。
        # 2026-11-13 v9：选墨窗口严格在框内（+3/-3）——框自己的上下边框线画在
        # y0/y1 上，±4 窗口会把边框当墨水（实测框顶锚在自己边框上、缩不下去）。
        box_lo = fy0 - Y0 + 3
        box_hi = fy1 - Y0 - 3
        # 2026-11-13 v8：非对称选墨，打破膨胀正反馈。
        # 之前的毛病：框内窗口随框扩大 → 框上方标题行（frac 0.01-0.02）被松阈值
        # 吸进来 → 框再往上长 → 下一轮窗口更大 → 越涨越大（实测 56→76→80 振荡）。
        # 规则：
        #   A. 完全在框内的松墨（换行文本块）→ 收缩贴合它（框只会变小或不变）；
        #   B. 框内没有完整的松墨、但有严墨（0.03）→ 按严墨重锚；
        #   C. 都没有 → 邻域回退（严簇锚定+邻接合并）。
        # 扩张只认严墨，标题行（0.01-0.02）永远进不来。
        fully_in = [cl for cl in clusters_loose if cl[0] >= box_lo and cl[1] <= box_hi]
        in_box_strict = [cl for cl in clusters if cl[1] >= box_lo and cl[0] <= box_hi]
        if fully_in:
            top = min(cl[0] for cl in fully_in)
            bot = max(cl[1] for cl in fully_in)
        elif in_box_strict:
            top = min(cl[0] for cl in in_box_strict)
            bot = max(cl[1] for cl in in_box_strict)
        else:
            # 框内没墨（框整体偏了）：退回邻域簇法——取与框重叠最多的簇为锚，
            # 再把相邻（行隙 < 0.5 行距）的簇并入（同一段落的换行文本整体包住）。
            def overlap(cl):
                lo = max(cl[0], box_lo)
                hi = min(cl[1], box_hi)
                return max(0, hi - lo)
            best = max(clusters, key=overlap)
            if overlap(best) <= 0:
                best = min(clusters, key=lambda cl: abs((cl[0] + cl[1]) / 2.0 - c))
            if abs((best[0] + best[1]) / 2.0 - c) > 0.75 * _pitch:
                return rect  # 最近的簇也不是这一行 → 不冒险
            top = best[0]
            bot = best[1]
            changed = True
            while changed:
                changed = False
                for cl in clusters:
                    if cl == best:
                        continue
                    if cl[1] < top:
                        if top - cl[1] < 0.5 * _pitch:
                            top = cl[0]
                            changed = True
                    elif cl[0] > bot:
                        if cl[0] - bot < 0.5 * _pitch:
                            bot = cl[1]
                            changed = True
        top = Y0 + top
        bot = Y0 + bot
        if bot - top < 6:
            return rect
        # 安全门：新跨度不超过 原框高+0.5 行距（防吞邻段）。
        orig_span = fy1 - fy0
        new_span = bot - top
        if new_span > orig_span + 0.5 * _pitch:
            return rect
        if new_span > orig_span:
            # 扩张：新中心须在原框中心 0.75 行距内（防跳到邻行）。
            if abs((top + bot) / 2.0 - (fy0 + fy1) / 2.0) > 0.75 * _pitch:
                return rect
        else:
            # 2026-11-13 v11：收缩。过高框（OCR 吞了文字下方的空白，实测 160% 缩放下
            # 框比文字高 90px、中心偏 55px）会被旧中心门（0.75 行距≈40px）一票否决，
            # 框就一直吞着空白。改判据：原框须覆盖新墨水跨度的至少一半——
            # 框本来就罩着这段文字，收下去是贴合，不是跑偏。
            lo = max(top, fy0)
            hi = min(bot, fy1)
            if (hi - lo) < 0.5 * new_span:
                return rect
        ny0 = top - 3 + oy
        ny1 = bot + 3 + oy
        # 2026-11-13 v10 滞回：与现状差 ≤4px 就不动——OCR 每轮的 bbox/帧对齐有
        # 1-4px 抖动，不加滞回框缘会跟着抖（用户能看见框线蠕动）。
        if abs(ny0 - y0) <= 4 and abs(ny1 - y1) <= 4:
            return rect
        if ny0 != y0 or ny1 != y1:
            print(f"[inkrefine] y {y0}..{y1} -> {ny0}..{ny1}", flush=True)
        return (x0, ny0, x1, ny1)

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
            self.hits = hits
            if not hits:
                self._clip_rect = None   # 2026-11-12：没框就不裁剪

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

    def _apply_positional_prior(self, new_hits, frame) -> None:
        """位置先验：重锚得到的新位置必须贴近「旧位置 + 本轮位移」。

        背景（2026-11-12 深夜实测）：滚动后强制重锚时，分析器的文本匹配会把命中
        绑到「相似行」——本合同里「甲方有权单方变更价格…」与「甲方有权单方解除
        本合同…」开头几乎相同，匹配器挑了邻居行，框就悬在空档里（用户看到的
        「滚动过程中错位」）。follow 已把旧 hits 刚性平移到预测位置，所以「旧
        位置+位移」= 旧 hits 的当前位置，直接拿来当参照。

        适用条件（否则位置合法地大变，不能约束）：
          * follow 模式不是 stale（翻页/换文档时位置本来就换了）；
          * 行距变化 ≤5%（缩放会按比例改变所有位置，先验不适用）。
        容差 = 0.8×行距：正确匹配的残差通常 <0.3 行；跳一行 ≈1.0 行距 > 容差。
        """
        old = self._current_hits()
        if not old or not new_hits:
            return
        mode = getattr(self.anchors, "last_mode", "idle")
        if mode == "stale":
            return
        # 2026-11-13 修（03:35 事故）：高频跟随丢锁时，旧 hits 停在原地（没被平移到
        # 预测位置），拿它们当参照会把新 OCR 的正确位置拉回 482px 外的旧位——框就从
        # 用户眼前消失。丢锁 = 参照失效，跳过先验，信 OCR。
        if getattr(self, "_hf_lost_lock", False):
            return
        ref_pitch = getattr(self, "_ref_line_pitch", 0.0)
        if ref_pitch <= 0:
            return
        try:
            cur_pitch = self._line_pitch_region(frame, self.clip_rect())
        except Exception:
            cur_pitch = 0.0
        # 2026-11-20 修：5% 门限对行距测量噪声太敏感（实测 ±6-10% 波动），滚动后先验
        # 经常被噪声跳过 → 相似行误绑无人拦截（红框跳行）。放宽到 12%（与缩放判定阈值
        # 一致）；若刚做过即时缩放变换（框已在缩放后位置），无论行距变化多大都适用先验。
        _pitch_dev = abs(cur_pitch - ref_pitch) / ref_pitch if cur_pitch > 0 else 0.0
        _zx_recent = (time.monotonic() - getattr(self, "_last_zoom_xform_t", 0.0)) <= 6.0
        if cur_pitch > 0 and _pitch_dev > 0.12 and not _zx_recent:
            return  # 大缩放且无近期即时变换：位置成比例变化，先验不适用
        tol = 0.8 * ref_pitch
        # 2026-11-20 修：3 行 → 4 行。缩放后 OCR 重锚可能漂到 3-4 行外的相似条款
        # （实测 3.7 行），3 行上限下先验「信 OCR」放任漂移；4 行内仍拉回，
        # 连续 3 轮仍偏才采纳新位（锁死打破器不变）。
        snap_max = 4.0 * ref_pitch
        # 2026-11-13 锁死打破器：OCR 连续 3 轮报同一「不同位置」→ 旧位过期，采纳新位。
        # 否则先验把正确的新位反复拉回旧位，框永远锁死在错误位置（exp100 实测 43px）。
        _streaks = getattr(self, "_prior_streak", None)
        if _streaks is None:
            _streaks = {}
            self._prior_streak = _streaks
        old_by_name: dict = {}
        for h in old:
            old_by_name.setdefault(h.risk_name, []).append(h)
        snapped = 0
        for nh in new_hits:
            cands = old_by_name.get(nh.risk_name, [])
            if not cands:
                continue
            nhx = (nh.rect[0] + nh.rect[2]) / 2.0
            nhy = (nh.rect[1] + nh.rect[3]) / 2.0
            best = min(
                cands,
                key=lambda o: ((o.rect[0] + o.rect[2]) / 2.0 - nhx) ** 2
                           + ((o.rect[1] + o.rect[3]) / 2.0 - nhy) ** 2,
            )
            ox = (best.rect[0] + best.rect[2]) / 2.0
            oy = (best.rect[1] + best.rect[3]) / 2.0
            ex, ey = nhx - ox, nhy - oy
            if abs(ex) > tol or abs(ey) > tol:
                if max(abs(ex), abs(ey)) > snap_max:
                    _streaks[nh.risk_name] = 0
                    continue  # 大偏差：信 OCR，不拉回
                _n = _streaks.get(nh.risk_name, 0) + 1
                if _n >= 3:
                    _streaks[nh.risk_name] = 0
                    print(f"[prior] {nh.risk_name} 连续 {_n} 轮偏离 ({ex:+.0f},{ey:+.0f})px "
                          f"→ 旧位过期，采纳 OCR 新位（打破锁死）", flush=True)
                    continue
                _streaks[nh.risk_name] = _n
                x0, y0, x1, y1 = nh.rect
                nh.rect = (int(round(x0 - ex)), int(round(y0 - ey)),
                           int(round(x1 - ex)), int(round(y1 - ey)))
                snapped += 1
                print(f"[prior] {nh.risk_name} 新位置偏离预测 ({ex:+.0f},{ey:+.0f})px "
                      f"(容差 {tol:.0f}px, 第 {_n} 轮) → 拉回刚性平移位", flush=True)
            else:
                _streaks[nh.risk_name] = 0
        if snapped:
            print(f"[prior] 共 {snapped}/{len(new_hits)} 条命中被位置先验约束", flush=True)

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
    # 2026-11-15 物理跟随：先声明 SYSTEM_AWARE（与 WPS 的感知级别一致）。
    # 之后 DisplayManager.enable_per_monitor_v2 / Qt 的 PMv2 升级都会"拒绝访问"降级
    # 为 system-aware（实测无害，Qt 照常工作）。system-aware 空间里：150% 屏上的
    # WPS = 物理像素 1:1，覆盖层子窗口与之同空间。
    try:
        import ctypes as _ct
        _ct.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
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
    parser.add_argument("--telemetry", default="",
                        help="诊断用：60Hz 记录「框中心 vs 所属文本行中心」同帧静态偏移到 JSONL（对齐遥测）")
    parser.add_argument("--child-follow", dest="child_follow", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="物理跟随：覆盖层成为目标窗口的子窗口（拖动/改大小零延迟 1:1 跟随；"
                             "默认开，--no-child-follow 退回旧顶层模式")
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
    # 2026-11-20 03:32：事件式滚动探测（UIA 读取滚动条位置）——与渲染方式无关，100% 准确。
    threading.Thread(target=engine._uia_scroll_loop, name="uia-scroll", daemon=True).start()
    threading.Thread(target=engine._zoom_poll_loop, name="zoom-poll", daemon=True).start()
    # 2026-11-15 物理跟随：引擎找到目标窗口后把覆盖层挂成它的子窗口（见 _enable_child_mode）
    engine.child_follow_wanted = bool(args.child_follow)
    engine.child_mode = False
    engine.parent_hwnd = 0
    engine._last_client_origin = None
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
    if args.telemetry:
        engine.telemetry_on = True
        engine._tel_file = args.telemetry
        engine._tel_buf = []
        engine._tel_last_flush = 0.0
        print(f"[info] 对齐遥测已启用 → {args.telemetry}")
    if args.pin_title:
        print(f"[info] 固定监控标题包含「{args.pin_title}」的窗口（你切到任何应用都不会丢标注）")

    # 悬浮小图标 + 设置面板 + 全局快捷键
    control = None
    if not args.no_icon:
        control = control_mod.ControlCenter(app.window, settings, config.SETTINGS_PATH)
        # 跨屏修复（2026-11-11）：把真实虚拟桌面范围（逻辑像素）给岛，
        # 岛就能拖到任何屏幕；不给的话岛被夹在第一屏里，拖不过去。
        try:
            # 跨屏修复（2026-11-11 二次）：岛的夹取范围必须和岛本身同一坐标空间。
            # 岛是 Qt 窗口（位置在 Qt 虚拟桌面空间）；DisplayManager 是 Win32 空间，
            # 有幽灵屏时两者原点差一个屏宽，用 Win32 边界夹 Qt 位置会把岛锁死在左半屏。
            # 改用 Qt 屏幕并集（同一空间），岛就能铺满所有屏、拖到右半屏。
            from PySide6.QtCore import QRect as _QRect
            from PySide6.QtGui import QGuiApplication
            _vb = None
            for _scr in QGuiApplication.screens():
                _g = _scr.geometry()
                _vb = _g if _vb is None else _vb.united(_g)
            if _vb is not None:
                control.icon.set_virtual_bounds(
                    _QRect(_vb.x(), _vb.y(), _vb.width(), _vb.height()))
        except Exception:
            pass
        # 覆盖层识别到文档时回调它：开关打开才真的上传，同一份只归档一次。
        # 注意必须挂在 **engine** 上——`_cycle` 是 DemoEngine 的方法，挂在 `app`（OverlayApp）
        # 上等于没挂：自动归档从来没被调用过，用户看到的就是"明明开了开关却没归档"。
        engine.auto_archive_hook = control.maybe_auto_archive
        app.auto_archive_hook = control.maybe_auto_archive      # 兼容：两处都留一份引用
        engine.agent_feed = control.agent_feed_hook              # agent 化：findings 喂给共享大脑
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
                control.select_contract(int(cid))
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

    # engine 在 control 全部挂接**之后**才启动（2026-11-10 修）：
    # 之前 engine 先跑，首轮分析在 agent_feed 挂上前就完成，findings 喂不进去，
    # 之后内容稳定全是 [skip]，agent 永远等不到输入。
    engine.start()

    # 演示用：启动 20 秒后自动打开面板（等首轮 OCR 分析跑完，截图验证风险条款）
    QTimer.singleShot(20000, lambda: control.toggle_panel())

    expanded_once = [False]

    _sync_prev_t = [0.0]

    def sync() -> None:
        _t0 = time.perf_counter()
        _jitter = (_t0 - _sync_prev_t[0]) * 1000.0 if _sync_prev_t[0] else 0.0
        _sync_prev_t[0] = _t0
        # 2026-11-15 物理跟随：引擎线程请求挂载 → 在 GUI 线程执行 SetParent（避免跨线程 Qt 死锁）
        _pend = engine.take_pending_child_attach()
        if _pend:
            try:
                app.window.attach_to_parent(_pend)
            except Exception as _ae:
                print(f"[child] GUI attach 失败: {type(_ae).__name__}: {_ae}", flush=True)
        _ts = time.perf_counter()
        hits, status = engine.snapshot()
        _snap_ms = (time.perf_counter() - _ts) * 1000.0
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
        app.window.set_clip(engine.clip_rect())
        app.window.set_status(status)
        if control is not None:
            control.set_badge(len(hits), status)
            control.set_local_risks(hits)   # 2026-11-11：本地命中的风险条款 → 面板
        # 2026-11-12 延迟研究：Qt 主线程被别的定时器/事件堵住（jitter>40ms）或 snapshot 慢 → 打印
        if _jitter > 40.0 or _snap_ms > 8.0:
            print(f"[perf-sync] jitter={_jitter:.0f}ms snap={_snap_ms:.1f}ms", flush=True)
        if args.qa_state:
            # QA：把覆盖层交互状态落盘，便于自动化核对
            # （右键有没有弹出卡片、卡片有没有展开、鼠标穿透状态、每条的决策）
            try:
                w = app.window
                QA_DIR.mkdir(parents=True, exist_ok=True)
                _clip_now = engine.clip_rect()
                _ovr = winapi.RECT()
                winapi.user32.GetWindowRect(ctypes.c_void_p(app.window.winId()), ctypes.byref(_ovr))
                payload = {
                    "ts": time.time(),
                    "clip": (list(_clip_now) if _clip_now else None),
                    "child_mode": bool(engine.child_mode),
                    "client_origin": (list(engine._last_client_origin) if engine._last_client_origin else None),
                    "overlay_hits": len(app.window.hits),
                    "paint_count": int(getattr(app.window, "_paint_count", 0)),
                    "overlay_clip": (list(app.window.clip_rect) if app.window.clip_rect else None),
                    "qt_visible": bool(app.window.isVisible()),
                    "native_visible": bool(winapi.user32.IsWindowVisible(ctypes.c_void_p(app.window.winId()))),
                    "parent_actual": int(winapi.user32.GetParent(ctypes.c_void_p(app.window.winId())) or 0),
                    "overlay_rect": [_ovr.left, _ovr.top, _ovr.right, _ovr.bottom],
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

    timer_interval_ms = 16  # 2026-11-12：overlay 取框节拍。原来 120ms(~8fps)是拖动卡顿的根因——
    # _track_window 每 16ms 更新框位置，但 overlay 120ms 才取一次 → 用户看到 8fps。
    # 降到 16ms(60fps)让 overlay 跟上高频跟随。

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
            app.window.set_clip(engine.clip_rect())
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
        app.window.set_clip(engine.clip_rect())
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
            app.window.set_clip(engine.clip_rect())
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

    # 2026-11-20 01:38 方案 A：**不安装全局鼠标钩子**。
    # 低级钩子（WH_MOUSE_LL）的回调会阻塞全系统输入分发，Python 层回调再快也会有
    # 可感知的鼠标发滞。用户实测"特别卡、特别是鼠标"，先彻底摘掉它恢复手感。
    # 代价：右键点框弹卡片、左键点卡片暂时不可用（悬浮岛点击不受影响）。
    # 想恢复：把 _INSTALL_MOUSE_HOOK 改回 True。
    # 2026-11-20：用户选择"能吞 WPS 右键菜单"优先，恢复低级鼠标钩子（代价：鼠标可能发滞）。
    _INSTALL_MOUSE_HOOK = True
    # 2026-11-20：方案 B——不装钩子（钩子会拖慢全系统鼠标），改用 GetAsyncKeyState 轮询。
    # 能弹卡片、鼠标不卡；代价：右键时 WPS 自己的菜单也会同时弹出（轮询吞不掉）。
    # 钩子负责右键；外部轮询关闭（避免双触发）。
    _USE_MOUSE_POLL = False
    if _INSTALL_MOUSE_HOOK:
        hook = MouseHook(on_right_down=on_right_down, on_left_down=on_left_down,
                         on_wheel=engine._on_mouse_wheel)
        if hook.install():
            print("[info] 鼠标钩子已就绪：右键点框=显示/收起提示卡")
        else:
            print(f"[warn] 鼠标钩子安装失败（err={hook.last_error}）：右键功能不可用")
    elif _USE_MOUSE_POLL:
        from sentinel.mousehook import MousePoll
        # 左键交给覆盖层自己的 _poll_cursor（已含卡片按钮派发），这里只补右键，
        # 避免同一个左键被两个轮询各处理一次（按钮会被 toggle 两下）。
        _mouse_poll = MousePoll(on_right_down=on_right_down, on_left_down=None, interval=0.016)
        if _mouse_poll.start():
            print("[info] 鼠标轮询已启动（方案B，16ms）：右键点框=显示/收起提示卡")
            print("[info] 注意：方案B 吞不掉 WPS 右键菜单，右键时 WPS 菜单会同时弹出")
        else:
            print("[warn] 鼠标轮询启动失败：右键卡片不可用")
    else:
        print("[info] 鼠标钩子已关闭（方案A：优先保证鼠标手感）；右键卡片暂不可用")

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
