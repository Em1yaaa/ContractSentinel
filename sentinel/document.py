"""文档定位器（DocumentResolver）：找到"你正在看的那份文件"并读全文。

这是 FR-03「最好能找到文件，直接全文阅读」与 FR-04「自动联系前后文」的基础。

能力来源（实测，见 `storage/wps_com_probe.json`）：
  * WPS Office 通过 COM 暴露 `KWPS.Application`（其 `Word.Application` 兼容 ProgID 也指向同一实例）；
    本机实测 52ms 内可取到 `ActiveDocument.FullName` 与 `Content.Text`（531 字 / 30 段）。
  * 只读：仅访问 Documents/ActiveDocument/Content.Text 等属性，绝不调用 Save/Close/Edit。

安全纪律：
  * 用 `GetActiveObject` 附着**已运行**的实例，绝不 `Dispatch`（那会另起一个 WPS 进程）；
  * 不写文件、不改文档、不弹窗；
  * 正文只在内存中使用，除非用户开启同步，否则不落盘。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path

from .winapi import WindowInfo

# 附着顺序：WPS 自己的 ProgID 优先，其次 Word 兼容 ProgID（本机两者都指向 WPS 实例）
COM_PROG_IDS: tuple[str, ...] = ("KWPS.Application", "Word.Application", "KET.Application", "KWPP.Application")
DOCUMENT_PROCESSES = {"wps.exe", "winword.exe", "et.exe", "excel.exe", "wpp.exe", "powerpnt.exe"}
MAX_TEXT_CHARS = 400_000


@dataclass
class DocumentRef:
    """一份"正在被阅读的文档"。"""

    kind: str                    # wps-word | word | unknown
    path: str = ""
    name: str = ""
    text: str = ""
    paragraph_count: int = 0
    char_count: int = 0
    text_hash: str = ""
    source: str = "none"         # com | title | none
    read_only: bool = False
    saved: bool = True
    fetched_at: float = 0.0
    meta: dict = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return bool(self.text)

    def to_dict(self, with_text: bool = False) -> dict:
        out = {
            "kind": self.kind,
            "path": self.path,
            "name": self.name,
            "paragraph_count": self.paragraph_count,
            "char_count": self.char_count,
            "text_hash": self.text_hash,
            "source": self.source,
            "read_only": self.read_only,
            "saved": self.saved,
            "meta": self.meta,
        }
        if with_text:
            out["text"] = self.text
        return out


def text_fingerprint(text: str) -> str:
    normalized = "\n".join(line.strip() for line in text.replace("\r", "\n").split("\n") if line.strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


class DocumentResolver:
    """按窗口解析文档；带 TTL 缓存，避免每次分析都跨进程调 COM。"""

    def __init__(self, ttl_s: float = 4.0, max_chars: int = MAX_TEXT_CHARS):
        self.ttl_s = ttl_s
        self.max_chars = max_chars
        # 缓存键必须含标题：WPS/Word 用**同一个窗口**开多个标签页，
        # 只按 hwnd 缓存会把上一个文档的内容错误地套到新标签上。
        self._cache: dict[tuple[int, str], DocumentRef] = {}
        self._last_error: str = ""
        # 磁盘兜底用：候选目录（算一次缓存）、上次命中的目录、本次会话里"找过但没有"的文件名
        self._search_cache: list[Path] = []
        self._last_dir: Path | None = None
        self._disk_miss: set[str] = set()
        self.stats = {"com_calls": 0, "cache_hits": 0, "failures": 0, "disk_reads": 0}

    @property
    def last_error(self) -> str:
        return self._last_error

    # ------------------------------------------------------------------ 对外
    def resolve(self, window: WindowInfo, force: bool = False) -> DocumentRef | None:
        if window is None:
            return None
        key = (window.hwnd, window.title or "")
        cached = self._cache.get(key)
        if cached and not force and (time.time() - cached.fetched_at) < self.ttl_s:
            self.stats["cache_hits"] += 1
            return cached

        ref: DocumentRef | None = None
        if window.process.lower() in DOCUMENT_PROCESSES:
            ref = self._from_com(window)
        if ref is None:
            ref = self._from_title(window)
        # COM 只能看到注册在 ROT 里的那一个 WPS 实例；用户新开的文档常常挂在别的进程上，
        # 这时标题对了但拿不到正文。按文件名到磁盘上找这份文件、直接读它——不依赖 COM。
        if ref is not None and not (ref.text or "").strip():
            from_disk = self._from_disk(window)
            if from_disk is not None:
                ref = from_disk
        if ref is not None:
            self._cache[key] = ref
        return ref

    def invalidate(self, hwnd: int | None = None) -> None:
        if hwnd is None:
            self._cache.clear()
            return
        for key in [k for k in self._cache if k[0] == hwnd]:
            self._cache.pop(key, None)

    def open_document_names(self) -> list[str]:
        """COM 里**真正打开着**的文档名（不是窗口标题）。

        用途：用户说"这份怎么没标记"时，十有八九是那个窗口根本不是打开着的文档
        （WPS 的 Qt 外壳窗口/首页也会顶着文档名当标题）。把"其实开着的是哪几份"
        说出来，比含糊地说一句"正文 0 字"有用得多。COM 不可用时返回空列表。
        """
        names: list[str] = []
        try:
            import win32com.client

            for prog_id in COM_PROG_IDS:
                try:
                    app = win32com.client.GetActiveObject(prog_id)
                except Exception:
                    continue
                try:
                    docs = app.Documents
                    for i in range(1, int(docs.Count) + 1):
                        name = str(getattr(docs.Item(i), "Name", "") or "")
                        if name and name not in names:
                            names.append(name)
                except Exception:
                    continue
        except Exception:
            return []
        return names

    # ------------------------------------------------------------------ COM
    def _from_com(self, window: WindowInfo) -> DocumentRef | None:
        import win32com.client

        for prog_id in COM_PROG_IDS:
            try:
                app = win32com.client.GetActiveObject(prog_id)
            except Exception:
                continue
            try:
                docs = app.Documents
                count = int(docs.Count)
                if count <= 0:
                    continue
                self.stats["com_calls"] += 1
                active = app.ActiveDocument
                name = str(getattr(active, "Name", "") or "")
                path = str(getattr(active, "FullName", "") or "")
                try:
                    raw = str(active.Content.Text)
                except Exception:
                    raw = ""
                if len(raw) > self.max_chars:
                    raw = raw[: self.max_chars]
                # Word 用 \r 分段、\x07 表示单元格结束符
                text = raw.replace("\x07", "").replace("\r", "\n")
                paragraphs = int(getattr(active.Paragraphs, "Count", 0)) if getattr(active, "Paragraphs", None) else 0
                title = window.title or ""
                stem = name.rsplit(".", 1)[0] if name else ""
                mismatch = bool(stem) and stem not in title and name not in title
                # 标题里点名的**是另一个文件**时，不能把这份文档的全文配给这个窗口。
                # 真实踩过：WPS 同时开着 示例合同-风险演示.docx 与 示例合同-风险演示.pdf，
                # 标题前缀相同，于是 PDF 窗口拿到了 docx 的全文——内容碰巧一样才没暴露。
                title_token = title.split(" - ")[0].strip()
                if "." in title_token:
                    token_stem = title_token.rsplit(".", 1)[0].strip()
                    token_ext = title_token.rsplit(".", 1)[1].strip().lower()
                    name_ext = name.rsplit(".", 1)[1].strip().lower() if "." in name else ""
                    if stem and token_stem and token_stem != stem:
                        mismatch = True
                    elif token_ext and name_ext and token_ext != name_ext:
                        # 同名不同后缀（x.docx 与 x.pdf 同时开着）也要算不匹配
                        mismatch = True
                if mismatch:
                    # 只按标题返回（没有全文）→ 上层会退化为"逐帧累积屏幕文本"，
                    # 这对 PDF / 网页 / 图片本来就是正确路径。
                    return self._from_title(window)
                kind = "wps-word" if prog_id.upper().startswith("KWPS") else ("word" if "Word" in prog_id else prog_id.split(".")[0].lower())
                return DocumentRef(
                    kind=kind,
                    path=path,
                    name=name,
                    text=text,
                    paragraph_count=paragraphs,
                    char_count=len(text),
                    text_hash=text_fingerprint(text),
                    source="com",
                    read_only=bool(getattr(active, "ReadOnly", False)),
                    saved=bool(getattr(active, "Saved", True)),
                    fetched_at=time.time(),
                    meta={
                        "prog_id": prog_id,
                        "app": str(getattr(app, "Name", "")),
                        "app_version": str(getattr(app, "Version", "")),
                        "open_documents": count,
                        "title_mismatch": mismatch,
                    },
                )
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                continue
        self.stats["failures"] += 1
        return None

    # ------------------------------------------------------------------ 标题兜底
    def _from_title(self, window: WindowInfo) -> DocumentRef | None:
        """没有 COM 时的兜底：仅从标题推断文件名（拿不到正文）。"""
        title = (window.title or "").strip()
        if not title:
            return None
        for sep in (" - ", " — ", " – "):
            if sep in title:
                candidate = title.split(sep)[0].strip()
                if candidate.lower().endswith((".docx", ".doc", ".pdf", ".wps", ".txt")):
                    return DocumentRef(
                        kind="title-only",
                        path="",
                        name=candidate,
                        text="",
                        source="title",
                        fetched_at=time.time(),
                        meta={"note": "仅从窗口标题推断，无正文（COM 不可用）"},
                    )
        return None

    # ------------------------------------------------------------------ 磁盘兜底
    def _search_dirs(self) -> list[Path]:
        """按窗口标题找文件时可以搜的目录（算一次就缓存）。

        为什么需要这条兜底：WPS 会在**多个进程**里各开一份文档，而
        `GetActiveObject("KWPS.Application")` 只拿到注册在 ROT 里的那一个实例。
        实测用户开着的 `测试.docx`（有 `~$` 锁定文件、窗口标题也对）在 COM 里根本看不到，
        组件于是判定"这份没打开"、拿不到正文、不归档——但文件明明就在磁盘上。
        """
        if self._search_cache:
            return self._search_cache
        dirs: list[Path] = []

        def add(p) -> None:
            try:
                path = Path(p)
                if path.is_dir() and path not in dirs:
                    dirs.append(path)
            except Exception:
                pass

        # 真正解析成功过的目录最可信，放最前
        add(self._last_dir)
        # 真实桌面（可能被重定向，例如这台机器桌面就是 F:\）
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(512)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0:
                add(buf.value)
        except Exception:
            pass
        home = Path.home()
        for name in ("Desktop", "Documents", "Downloads", "OneDrive/Desktop", "OneDrive/文档"):
            add(home / name)
        # 各固定盘根目录（只扫一层，便宜）
        try:
            import string

            for letter in string.ascii_uppercase:
                root = Path(f"{letter}:\\")
                if root.is_dir():
                    add(root)
        except Exception:
            pass
        try:
            add(Path.cwd())
            add(Path(__file__).resolve().parent.parent / "samples")
        except Exception:
            pass
        self._search_cache = dirs
        return dirs

    @staticmethod
    def read_file_text(path: Path) -> str:
        """从磁盘文件里取正文：.docx/.docm 走 zip 里的 document.xml；.txt/.md 直接读。

        **必须保留段落换行**：屏幕定位是按"行"匹配证据原文的。如果整篇粘成一行，
        每条结论的 evidence 都会退化成文档开头，框就全画在最上面（真踩过这个坑：
        换行数 0，9 条结论的 evidence 全是同一段开头）。所以这里按 `</w:p>` 切段、
        逐段取 `<w:t>` 再拼，而不是先统一替换换行再统一提取。
        """
        suffix = path.suffix.lower()
        try:
            if suffix in (".docx", ".docm", ".dotx"):
                import re
                import zipfile

                with zipfile.ZipFile(path) as zf:
                    if "word/document.xml" not in zf.namelist():
                        return ""
                    xml = zf.read("word/document.xml").decode("utf-8", "replace")
                lines: list[str] = []
                for chunk in re.split(r"</w:p>|</w:tr>|<w:br\s*/>", xml):
                    runs = re.findall(r"<w:t[^>]*>(.*?)</w:t>", chunk, re.S)
                    if runs:
                        lines.append("".join(runs))
                text = "\n".join(lines)
                for entity, char in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"),
                                     ("&quot;", '"'), ("&apos;", "'")):
                    text = text.replace(entity, char)
                return text
            if suffix in (".txt", ".md"):
                raw = path.read_bytes()
                for enc in ("utf-8-sig", "utf-8", "gbk"):
                    try:
                        return raw.decode(enc)
                    except UnicodeDecodeError:
                        continue
                return raw.decode("utf-8", "replace")
        except Exception:
            return ""
        return ""

    def _from_disk(self, window: WindowInfo) -> DocumentRef | None:
        """COM 看不到这份文档时，按其文件名在磁盘上找到它并直接读正文。

        只在"标题给出了一个明确的文档文件名"时才做，且**必须**在候选目录里真的找到同名文件；
        找不到就返回 None（绝不猜）。用的是**已保存版本**——用户若有未保存改动，
        正文可能与屏幕上略有差异，这一点写进 meta 供上层显示。
        """
        by_title = self._from_title(window)
        if by_title is None:
            return None
        name = by_title.name
        suffix = Path(name).suffix.lower()
        if suffix not in (".docx", ".docm", ".dotx", ".txt", ".md"):
            return None                                    # .doc/.pdf 暂不支持直接读
        if name in self._disk_miss:                        # 这次会话里找过、没有
            return None
        for directory in self._search_dirs():
            try:
                candidate = directory / name
                if not candidate.is_file():
                    continue
                text = self.read_file_text(candidate)
                if len("".join((text or "").split())) < 20:
                    continue
                self._last_dir = directory
                self._search_cache = []
                self.stats["disk_reads"] = self.stats.get("disk_reads", 0) + 1
                return DocumentRef(
                    kind="disk-" + suffix.lstrip("."),
                    path=str(candidate),
                    name=name,
                    text=text,
                    paragraph_count=text.count("\n") + 1,
                    char_count=len(text),
                    text_hash=text_fingerprint(text),
                    source="disk",
                    fetched_at=time.time(),
                    meta={"note": "COM 看不到这份文档（WPS 多实例），改从磁盘读取已保存版本"},
                )
            except Exception:
                continue
        self._disk_miss.add(name)
        return None


# ---------------------------------------------------------------------------
# 2026-11-19 新增：文档自身的「滚动位置 / 正文文本」读取（替代截图猜测）
#
# 实测（本机 WPS，prog_id = KWPS.Application）：
#   * Window.VerticalPercentScrolled -> 0~100 滚动百分比，一次属性读取 0.3~1ms；
#   * Document.Range(a, b).Text      -> 精确正文（无 OCR 错字）。
# 两者都不截屏，可高频轮询（100Hz 无压力），且与缩放比例天然无关。
# ---------------------------------------------------------------------------


_APP_CACHE = {"app": None, "t": 0.0}


def attach_wps_app(force=False):
    """附着到正在运行的 WPS（绝不 Dispatch）。**缓存句柄**——实测首次附着 350ms，
    缓存后一次属性读取 <1ms；失败/失效时才重新附着（节流 2s，避免每次都重试拖慢跟随）。"""
    import time as _t
    now = _t.monotonic()
    if not force and _APP_CACHE["app"] is not None:
        return _APP_CACHE["app"]
    if not force and now - _APP_CACHE["t"] < 2.0:
        return None
    _APP_CACHE["t"] = now
    try:
        import win32com.client
    except Exception:
        return None
    for prog in ("KWPS.Application", "Word.Application"):
        try:
            app = win32com.client.GetActiveObject(prog)
            _APP_CACHE["app"] = app
            return app
        except Exception:
            continue
    _APP_CACHE["app"] = None
    return None


def scroll_percent():
    """当前文档窗口的垂直滚动百分比（0~100）；读不到返回 None。"""
    app = attach_wps_app()
    if app is None:
        return None
    try:
        return float(app.ActiveWindow.VerticalPercentScrolled)
    except Exception:
        _APP_CACHE["app"] = None
        return None


def document_text(limit=20000):
    """文档正文纯文本（最多 limit 字）；读不到返回 None。"""
    app = attach_wps_app()
    if app is None:
        return None
    try:
        doc = app.ActiveDocument
        end = int(doc.Content.End)
        return str(doc.Range(0, min(end, int(limit))).Text or "")
    except Exception:
        _APP_CACHE["app"] = None
        return None


# wdActiveEndPageNumber = 3, wdVerticalPositionRelativeToPage = 6
WD_PAGE_NO = 3
WD_Y_REL_PAGE = 6


_METRICS_CACHE = {"t": 0.0, "v": None}


def doc_metrics(force=False):
    """文档几何（point）：页高、上下边距、当前缩放。失败返回 None。

    2026-11-19：加 2 秒缓存——这个函数被跟随循环每 200ms 调一次，每次 3~6 次 COM 往返；
    实测在文档切换/dialog 打开时单次可达数秒，直接把 GUI 线程卡出 3214ms 的 jitter。
    页高/边距/缩放不会 200ms 变一次，缓存完全安全。
    """
    import time as _t
    now = _t.monotonic()
    if not force and _METRICS_CACHE["v"] is not None and now - _METRICS_CACHE["t"] < 2.0:
        m = dict(_METRICS_CACHE["v"])
        # pct 变化快，仍实时读（单次属性，便宜）
        app0 = attach_wps_app()
        if app0 is not None:
            try:
                m["pct"] = float(app0.ActiveWindow.VerticalPercentScrolled)
            except Exception:
                pass
        return m
    app = attach_wps_app()
    if app is None:
        return None
    try:
        doc = app.ActiveDocument
        ps = doc.PageSetup
        win = app.ActiveWindow
        zoom = None
        try:
            zoom = float(win.View.Zoom.Percentage)
        except Exception:
            pass
        out = {
            "page_h_pt": float(ps.PageHeight),
            "top_margin_pt": float(ps.TopMargin),
            "bottom_margin_pt": float(ps.BottomMargin),
            "zoom_pct": zoom,
            "pct": float(win.VerticalPercentScrolled),
        }
        _METRICS_CACHE["t"] = now
        _METRICS_CACHE["v"] = dict(out)
        return out
    except Exception:
        _APP_CACHE["app"] = None
        return None


def doc_anchor_for_range(rng):
    """把一个 Range 换成文档坐标 (页码, 页内 Y point)。

    文档坐标**不随滚动/窗口移动改变**，只有缩放等比缩放——这正是我们要的
    「文字自己告诉我们它在哪」的坐标系。
    """
    try:
        return int(rng.Information(WD_PAGE_NO)), float(rng.Information(WD_Y_REL_PAGE))
    except Exception:
        return None


def doc_anchor_near_text(needle, limit=200000):
    """在正文里找 needle，返回 (页码, 页内Y, 命中起止偏移)。用于把 OCR 框映射成文档坐标。"""
    app = attach_wps_app()
    if app is None or not needle:
        return None
    try:
        doc = app.ActiveDocument
        rng = doc.Content
        rng.Find.ClearFormatting()
        rng.Find.Text = needle
        rng.Find.Forward = True
        rng.Find.Wrap = 0                      # wdFindStop
        if not rng.Find.Execute():
            return None
        hit = doc.Range(rng.Start, rng.End)
        a = doc_anchor_for_range(hit)
        if a is None:
            return None
        return a[0], a[1], rng.Start, rng.End
    except Exception:
        _APP_CACHE["app"] = None
        return None


def doc_to_screen_y(page_no, y_pt, client_top, client_h_px, dpi_scale=1.0):
    """文档坐标 (页码, 页内Y point) -> 屏幕 Y 像素。

    原理：滚动百分比 p 表示"文档在视口里走了多少比例的行程"，
         行程 = 文档总高 − 视口高；于是屏幕Y = 客户区顶 + (页内绝对Y − 已滚动pt) × k。
         k = 缩放 × (96/72) × DPI缩放 —— point → 物理像素。
    返回 None 表示信息不足（读不到 COM / 视口异常）。
    """
    m = doc_metrics()
    if m is None:
        return None
    try:
        app = attach_wps_app()
        doc = app.ActiveDocument
        last_page = int(doc.Content.Information(WD_PAGE_NO))
        page_h = m["page_h_pt"]
        total_pt = max(page_h, last_page * page_h)
        zoom = (m.get("zoom_pct") or 100.0) / 100.0
        k = zoom * (96.0 / 72.0) * float(dpi_scale or 1.0)
        viewport_pt = (client_h_px / k) if k > 0 else 0.0
        span = max(0.0, total_pt - viewport_pt)
        scrolled_pt = (m.get("pct") or 0.0) / 100.0 * span
        abs_y = (page_no - 1) * page_h + y_pt
        return client_top + (abs_y - scrolled_pt) * k
    except Exception:
        _APP_CACHE["app"] = None
        return None


_CAL = {"key": None, "a": 0.0, "b": 0.0}


def _ink_peak_near(client_origin, client_size, y_guess, half=46):
    """在屏幕上找 y_guess 附近墨量最大的行（=文字行的上缘附近）。返回绝对屏幕 Y。"""
    try:
        from PIL import ImageGrab
        import numpy as np
        cx, cy = client_origin
        w, h = client_size
        img = ImageGrab.grab(bbox=(cx, cy, cx + w, cy + h)).convert("L")
        arr = np.asarray(img, dtype=np.float32)
        prof = (255.0 - arr).mean(axis=1)
        lo = int(max(1, y_guess - half))
        hi = int(min(h - 1, y_guess + half))
        if hi <= lo:
            return None
        seg = prof[lo:hi]
        # 找所有局部极大（文字行），取**离预测最近**的那个——取全段最大值会吸附到相邻行，
        # 3 个探测点里错 1 个就会把 b（px/pt）带偏（实测残差 30px）
        thr = float(seg.max()) * 0.45
        cand = [lo + i for i in range(1, len(seg) - 1)
                if seg[i] >= thr and seg[i] >= seg[i - 1] and seg[i] >= seg[i + 1]]
        if not cand:
            return None
        best_off = None
        for i in cand:
            d_off = abs((lo + i) - y_guess)
            if best_off is None or d_off < best_off[0]:
                best_off = (d_off, lo + i)
        return cy + best_off[1]
    except Exception:
        return None


def calibrate_doc_y(client_origin, client_size, probe_texts):
    """两点标定：screen_y = a + b * y_pt（y_pt = 页内绝对 Y，point）。

    做法：对每条探测文本用 COM 取文档坐标，再用一次截图在该处附近找墨峰，
         得到两个以上 (y_pt, screen_y) 点，最小二乘解 a、b。
    不依赖 VerticalPercentScrolled（实测 WPS 的百分比语义不标准）。
    返回 {"a":…, "b":…, "n":点数, "resid":最大残差px} 或 None。
    """
    import numpy as _np
    pts = []
    for t in (probe_texts or [])[:4]:
        a = doc_anchor_near_text(t)
        if not a:
            continue
        page_no, y_pt = a[0], a[1]
        m = doc_metrics()
        if not m:
            return None
        page_h = m["page_h_pt"]
        # 先用「百分比粗公式」估一个位置（实测误差 ~1 行），再去附近找墨峰吸附
        rel = doc_to_screen_y(page_no, y_pt, 0, client_size[1], 1.5)
        if rel is None:
            continue
        guess = client_origin[1] + rel
        sy = _ink_peak_near(client_origin, client_size, guess, half=40)
        if sy is None:
            continue
        pts.append(((page_no - 1) * page_h + y_pt, float(sy)))
    if len(pts) < 2:
        return None
    ys = _np.array([p[0] for p in pts], dtype=_np.float64)
    xs = _np.array([p[1] for p in pts], dtype=_np.float64)
    A = _np.vstack([_np.ones_like(ys), ys]).T
    sol, *_ = _np.linalg.lstsq(A, xs, rcond=None)
    a, b = float(sol[0]), float(sol[1])
    resid = float(_np.max(_np.abs(A @ sol - xs)))
    _CAL.update({"key": (m.get("zoom_pct"), m.get("page_h_pt")), "a": a, "b": b})
    return {"a": a, "b": b, "n": len(pts), "resid": resid}


def doc_to_screen_y_cal(page_no, y_pt):
    """用已标定的 (a,b) 把文档坐标换成屏幕 Y（物理像素）。未标定返回 None。"""
    m = doc_metrics()
    if not m or _CAL["b"] == 0.0:
        return None
    key = (m.get("zoom_pct"), m.get("page_h_pt"))
    if _CAL["key"] != key:
        return None                      # 缩放/版面变了 → 需要重标
    return _CAL["a"] + _CAL["b"] * ((page_no - 1) * m["page_h_pt"] + y_pt)


def calibrate_from_pairs(pairs, min_points=2, max_resid=6.0, expected_b=None, b_tol=0.18):
    """用 (文档Y point, 屏幕Y px) 点对做最小二乘，解 screen_y = a + b*y_pt。

    与 calibrate_doc_y 的区别：**不再依赖百分比猜测**——点对由调用方提供
    （例如两条 OCR 命中框：屏幕矩形已知，条款原文喂 COM 取文档 Y）。
    返回 {"a","b","n","resid"}；点不足或残差超限返回 None（宁可不标定，也不用坏参数）。
    """
    import numpy as _np
    pts = [(float(y), float(s)) for (y, s) in (pairs or []) if y is not None and s is not None]
    if len(pts) < min_points:
        return None
    ys = _np.array([p[0] for p in pts]); xs = _np.array([p[1] for p in pts])
    A = _np.vstack([_np.ones_like(ys), ys]).T
    sol, *_ = _np.linalg.lstsq(A, xs, rcond=None)
    resid = float(_np.max(_np.abs(A @ sol - xs)))
    b = float(sol[1])
    # 两点必然能完美拟合（残差恒为 0），所以必须再卡一次 b 的合理性：
    # 理论上 b = 缩放 × 96/72 × DPI 缩放（本机约 2.0），偏太多说明点对本身错位。
    if len(pts) >= 3 and resid > max_resid:
        return None
    if expected_b and (b <= 0 or abs(b - expected_b) / expected_b > b_tol):
        return None
    return {"a": float(sol[0]), "b": b, "n": len(pts), "resid": resid}


def calibrate_from_hits(hits, client_origin=None):
    """从引擎当前的 hits（有 .text/.rect）直接标定。

    取每条命中的「条款原文」→ COM 查文档坐标 (页码, 页内Y) → 与框顶屏幕 Y 配对。
    至少两条命中即可；残差 > 6px 时返回 None（说明这批框本身不可信）。
    """
    pairs = []
    for h in (hits or []):
        txt = (getattr(h, "text", "") or getattr(h, "evidence", "") or "").strip()
        rect = getattr(h, "rect", None)
        if not txt or not rect:
            continue
        a = doc_anchor_near_text(txt[:18])
        if not a:
            continue
        m = doc_metrics()
        if not m:
            return None
        y_doc = (a[0] - 1) * m["page_h_pt"] + a[1]
        pairs.append((y_doc, float(rect[1])))
    m2 = doc_metrics()
    if not m2:
        return None
    exp_b = (m2.get("zoom_pct") or 100.0) / 100.0 * (96.0 / 72.0) * 1.5
    cal = calibrate_from_pairs(pairs, expected_b=exp_b)
    if cal is None:
        return None
    # 写进缓存——doc_to_screen_y_cal() 只认 (zoom, page_h) 匹配的缓存值
    _CAL.update({"key": (m2.get("zoom_pct"), m2.get("page_h_pt")),
                 "a": cal["a"], "b": cal["b"]})
    return cal


def document_paragraphs(limit=400):
    """逐段拿正文 + 文档坐标：[(text, page, y_pt, start, end), ...]

    这是第②步（用原文替代 OCR）的基础：规则匹配直接在段落上做，
    命中段落本身已带文档坐标 → 框的位置可直接算出来，不需要 OCR。
    """
    app = attach_wps_app()
    if app is None:
        return None
    try:
        doc = app.ActiveDocument
        out = []
        n = int(doc.Paragraphs.Count)
        for i in range(1, min(n, limit) + 1):
            para = doc.Paragraphs(i)
            rng = para.Range
            txt = str(rng.Text or "").strip()
            if not txt:
                continue
            try:
                page = int(rng.Information(WD_PAGE_NO))
                y_pt = float(rng.Information(WD_Y_REL_PAGE))
            except Exception:
                continue
            out.append((txt, page, y_pt, int(rng.Start), int(rng.End)))
        return out
    except Exception:
        _APP_CACHE["app"] = None
        return None


def locate_by_text(needles):
    """在文档原文里定位若干关键词，返回 [(needle, page, y_pt, found)]。

    第②步的主路径：**一次取全文 + 只为命中的条款查坐标**（每段查坐标约 20~80ms，
    全文一次约 50~150ms），比逐段枚举（实测 22 段 1.9s）快一个数量级。
    """
    app = attach_wps_app()
    if app is None:
        return None
    try:
        doc = app.ActiveDocument
        full = str(doc.Content.Text or "")
        low = full.lower()
        out = []
        for nd in (needles or []):
            key = (nd or "").strip()
            if not key:
                continue
            i = low.find(key.lower())
            if i < 0:
                out.append((key, None, None, False))
                continue
            rng = doc.Range(i, i + len(key))
            try:
                page = int(rng.Information(WD_PAGE_NO))
                y_pt = float(rng.Information(WD_Y_REL_PAGE))
            except Exception:
                out.append((key, None, None, False))
                continue
            out.append((key, page, y_pt, True))
        return out
    except Exception:
        _APP_CACHE["app"] = None
        return None


def com_lines(client_origin=(0, 0), client_size=(1, 1), cal=None, max_paras=200):
    """把文档段落变成"OCR 行"（text, confidence, bbox），bbox 为客户区像素坐标。

    这是第②步的主路径：COM 读文 + 文档坐标换算 → 直接喂给 analyze()，
    完全不需要截图与 OCR。返回 [(text, conf, (x0,y0,x1,y1)), …] 或 None。
    """
    paras = document_paragraphs(limit=max_paras)
    if not paras:
        return None
    m = doc_metrics()
    if not m:
        return None
    page_h = m["page_h_pt"]
    zoom = (m.get("zoom_pct") or 100.0) / 100.0
    k = zoom * (96.0 / 72.0) * 1.5
    line_h = 12.0 * k
    left_px = 0.12 * client_size[0]
    right_px = 0.88 * client_size[0]
    out = []
    for i, (txt, page, y_pt, _s, _e) in enumerate(paras):
        y = None
        if cal:
            y = cal["a"] + cal["b"] * ((page - 1) * page_h + y_pt)
        else:
            y = doc_to_screen_y_cal(page, y_pt)
        if y is None:
            rel = doc_to_screen_y(page, y_pt, 0, client_size[1], 1.5)
            if rel is None:
                continue
            y = rel
        else:
            y = y - client_origin[1]
        out.append((txt, 1.0, (left_px, y, right_px, y + line_h)))
    return out


def com_lines_fast(client_origin=(0, 0), client_size=(1, 1), cal=None, margin_px=80):
    """com_lines 的优化版：只为「可能落在视口内」的段落查坐标。

    步骤：①段落数（1 次）②首段/末段 Y（2 次）→ 线性插值估每段 Y
         ③按标定把视口换算成文档坐标区间 → 筛出候选段 ④候选段各查 1 次坐标。
    实测：22 段的文档从 44 次调用（5.9s）降到 ~12 次（预计 1.2~1.6s）。
    """
    app = attach_wps_app()
    if app is None:
        return None
    m = doc_metrics()
    if not m or not cal:
        return None
    try:
        doc = app.ActiveDocument
        n = int(doc.Paragraphs.Count)
        if n <= 0:
            return None
        page_h = m["page_h_pt"]
        k = (m.get("zoom_pct") or 100.0) / 100.0 * (96.0 / 72.0) * 1.5
        line_h = 12.0 * k
        # 视口对应的文档 Y 区间（用标定反解）
        y_top_doc = ((0 - cal["a"]) / cal["b"]) if cal["b"] else 0.0
        y_bot_doc = ((client_size[1] - cal["a"]) / cal["b"]) if cal["b"] else page_h
        lo_doc, hi_doc = y_top_doc - margin_px, y_bot_doc + margin_px
        cand = list(range(1, n + 1))
        if n > 40:
            # 线性插值：首段/末段各一次调用，压缩成每段 Y 的粗略估计
            try:
                y_first = float(doc.Paragraphs(1).Range.Information(WD_Y_REL_PAGE))
                y_last = float(doc.Paragraphs(n).Range.Information(WD_Y_REL_PAGE))
                step = (y_last - y_first) / max(1, n - 1)
                cand = [i for i in range(1, n + 1)
                        if lo_doc <= (y_first + (i - 1) * step) <= hi_doc]
            except Exception:
                cand = list(range(1, n + 1))
        out = []
        for idx, i in enumerate(cand):
            rng = doc.Paragraphs(i).Range
            txt = str(rng.Text or "").strip()
            if not txt:
                continue
            try:
                y_pt = float(rng.Information(WD_Y_REL_PAGE))
            except Exception:
                continue
            y = cal["a"] + cal["b"] * y_pt - client_origin[1]
            out.append((txt, 1.0, (0.12 * client_size[0], y, 0.88 * client_size[0], y + line_h)))
        return out
    except Exception:
        _APP_CACHE["app"] = None
        return None


_LINES_CACHE = {"key": None, "lines": None}


def com_lines_cached(client_origin=(0, 0), client_size=(1, 1), cal=None):
    """带缓存的段落行构造：段落**文档坐标**与滚动无关，只有屏幕投影随滚动变。

    所以：首次把 (text, y_pt) 全量抓下来缓存（约 0.8s），之后每次只读文档名+段数
    （2 次 COM 调用，约 70ms）校验缓存，再用当前标定 (a,b) 投影到屏幕——滚动/缩放
    全由 a、b 承担，不需要重抓。
    """
    app = attach_wps_app()
    if app is None or not cal:
        return None
    try:
        doc = app.ActiveDocument
        name = str(doc.Name)
        n = int(doc.Paragraphs.Count)
        key = (name, n)
        if _LINES_CACHE["key"] != key or _LINES_CACHE["lines"] is None:
            rows = []
            for i in range(1, n + 1):
                rng = doc.Paragraphs(i).Range
                txt = str(rng.Text or "").strip()
                if not txt:
                    continue
                try:
                    rows.append((txt, float(rng.Information(WD_Y_REL_PAGE))))
                except Exception:
                    continue
            _LINES_CACHE["key"] = key
            _LINES_CACHE["lines"] = rows
        m = doc_metrics()
        k = ((m.get("zoom_pct") or 100.0) / 100.0 if m else 1.0) * (96.0 / 72.0) * 1.5
        line_h = 12.0 * k
        out = []
        for txt, y_pt in _LINES_CACHE["lines"]:
            y = cal["a"] + cal["b"] * y_pt - client_origin[1]
            out.append((txt, 1.0, (0.12 * client_size[0], y, 0.88 * client_size[0], y + line_h)))
        return out
    except Exception:
        _APP_CACHE["app"] = None
        return None
