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


def is_empty_document(ref: DocumentRef | None) -> bool:
    """Only a successful COM read of empty text proves a document is empty."""
    return bool(ref is not None and ref.source == "com" and not (ref.text or "").strip())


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
