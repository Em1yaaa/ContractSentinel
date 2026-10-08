"""改写执行器（FR-09 / D2 决策）。

| 场景 | 通道 | 产物 |
|---|---|---|
| Word（WPS 文字 / MS Word，文件可写） | **原地改写**：COM 定位 Range → 替换 → 红字 + 打开修订痕迹 | 原文件被修订（改动前自动备份） |
| PDF | **重新生成 Word 修订版**（D2 决策）：PyMuPDF 抽全文 → 生成带修订痕迹的 `.docx` | `原名.修订版.docx` |
| 网页 / 图片 / 无文本层 | 由屏幕识别出的全文 + 已接受修订 → 生成整份修订合同 | `合同名.修订版.docx` |
| 只读 / 被占用 / 无权限 | 自动降级到"生成整份修订版"并说明原因 | 同上 |

铁律：**原文件永不被静默覆盖**。Word 通道改前必备份；PDF/网页通道不触碰任何原文件。
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config

WORD_PROG_IDS = ("KWPS.Application", "Word.Application", "WPS.Application", "kwps.Application")
WD_COLOR_RED = 255
WD_FIND_CONTINUE = 1
DOCX_EXT = ".docx"


@dataclass
class RevisionEdit:
    """一条待应用的修订。"""

    original_text: str
    new_text: str
    risk_type: str = ""
    risk_name: str = ""
    reason: str = ""
    hit_id: str = ""

    def search_key(self, limit: int = 60) -> str:
        """COM Find 有长度限制且怕特殊字符，用最长的可安全搜索片段。"""
        text = " ".join(self.original_text.split())
        return text[:limit]


@dataclass
class RewriteResult:
    ok: bool
    method: str                      # word-com | docx-revision | none
    message: str = ""
    output_path: str = ""
    backup_path: str = ""
    applied: int = 0
    skipped: int = 0
    details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "method": self.method, "message": self.message,
            "output_path": self.output_path, "backup_path": self.backup_path,
            "applied": self.applied, "skipped": self.skipped, "details": self.details,
        }


# --------------------------------------------------------------------------- 备份

def backup_file(path: str | Path) -> Path | None:
    """把原文件复制一份带时间戳的备份（放在同目录 .backup 子目录）。"""
    src = Path(path)
    if not src.exists() or not src.is_file():
        return None
    backup_dir = src.parent / ".sentinel-backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = backup_dir / f"{src.stem}.{stamp}{src.suffix}"
    shutil.copy2(src, dst)
    return dst


def default_output_dir() -> Path:
    out = config.STORAGE_DIR / "revised"
    out.mkdir(parents=True, exist_ok=True)
    return out


def open_path(path: str | Path) -> bool:
    """用系统默认程序打开产物（"打开修改后合同"）。"""
    target = Path(path)
    if not target.exists():
        return False
    try:
        os.startfile(str(target))  # noqa: S606 - Windows 专用
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- Word COM 原地改写

class WordComRewriter:
    """通过已运行的 WPS/Word 实例原地改写（打开修订痕迹）。"""

    def __init__(self, prog_ids: tuple[str, ...] = WORD_PROG_IDS, track_changes: bool = True):
        self.prog_ids = prog_ids
        self.track_changes = track_changes
        self.last_error = ""

    def attach(self):
        """附着到已打开的 WPS/Word 实例。

        **必须先 CoInitialize**：组件跑在 Qt 主线程里，那个线程默认没有初始化 COM，
        于是 `GetActiveObject` 直接抛 com_error（实测报错就是
        "无法连接文档应用（Word.Application: com_error）"，而同样的调用在普通脚本里是好的
        —— 因为 win32com 在非 Qt 线程里会自己初始化 COM）。CoInitialize 是幂等的，
        重复调用只会加计数，不会有害。
        """
        try:
            import pythoncom

            pythoncom.CoInitialize()
        except Exception:
            pass                                  # 已经初始化 / pythoncom 不可用：照旧往下试
        import win32com.client

        errors = []
        for prog_id in self.prog_ids:
            try:
                app = win32com.client.GetActiveObject(prog_id)
                self.last_error = ""
                return app
            except Exception as exc:
                hres = getattr(exc, "hresult", None)
                errors.append(f"{prog_id}: {type(exc).__name__}"
                              + (f"(0x{hres & 0xFFFFFFFF:08X})" if isinstance(hres, int) else ""))
        self.last_error = "；".join(errors)
        return None

    def apply(self, edits: list[RevisionEdit], save: bool = True, backup: bool = True) -> RewriteResult:
        if not edits:
            return RewriteResult(ok=False, method="word-com", message="没有待应用的修订")
        app = self.attach()
        if app is None:
            self.last_error = self.last_error or "未能附着到 WPS/Word 实例"
            return RewriteResult(ok=False, method="word-com", message=f"无法连接文档应用（{self.last_error}）")

        try:
            doc = app.ActiveDocument
        except Exception as exc:
            return RewriteResult(ok=False, method="word-com", message=f"没有活动文档：{type(exc).__name__}")

        try:
            path = str(getattr(doc, "FullName", "") or "")
            read_only = bool(getattr(doc, "ReadOnly", False))
            if read_only:
                return RewriteResult(
                    ok=False, method="word-com",
                    message="文档是只读状态，已跳过原地改写（将改为生成修订版）",
                )

            backup_path = ""
            if backup and path:
                made = backup_file(path)
                backup_path = str(made) if made else ""

            # 打开修订痕迹：所有改动都会留痕，便于复核
            previous_track = bool(getattr(doc, "TrackRevisions", False))
            if self.track_changes:
                doc.TrackRevisions = True

            applied = 0
            skipped = 0
            details: list[str] = []
            for edit in edits:
                ok, note = self._apply_one(doc, edit)
                details.append(note)
                if ok:
                    applied += 1
                else:
                    skipped += 1

            if not self.track_changes:
                doc.TrackRevisions = previous_track

            if save and applied:
                doc.Save()

            return RewriteResult(
                ok=applied > 0,
                method="word-com",
                message=f"已应用 {applied} 条修订" + (f"，跳过 {skipped} 条" if skipped else ""),
                output_path=path,
                backup_path=backup_path,
                applied=applied,
                skipped=skipped,
                details=details,
            )
        except Exception as exc:
            return RewriteResult(ok=False, method="word-com", message=f"{type(exc).__name__}: {str(exc)[:160]}")

    def undo(self, times: int = 1) -> tuple[bool, str]:
        """撤销刚应用的改动：先试应用级 Undo，再试文档级 Undo。

        真机实测（WPS 12.1）：`Document.Undo()` 会"静默成功"却不回退，
        因此调用方**必须自行校验**；校验失败时用 `reverse_edit()` 兜底。
        """
        app = self.attach()
        if app is None:
            return False, "无法连接文档应用（撤销需在文档仍打开时进行）"
        attempts: list[str] = []
        try:
            app.Undo(times)
            return True, f"已调用应用级撤销 Undo({times})"
        except Exception as exc:
            attempts.append(f"Application.Undo: {type(exc).__name__}")
        try:
            app.ActiveDocument.Undo(times)
            return True, f"已调用文档级撤销 Undo({times})"
        except Exception as exc:
            attempts.append(f"Document.Undo: {type(exc).__name__}")
        return False, "；".join(attempts)

    def reverse_edit(self, edit: RevisionEdit, save: bool = True) -> tuple[bool, str]:
        """反向替换：把建议条款换回原文（撤销失败时的可靠兜底）。"""
        app = self.attach()
        if app is None:
            return False, "无法连接文档应用"
        try:
            doc = app.ActiveDocument
            previous = bool(getattr(doc, "TrackRevisions", False))
            doc.TrackRevisions = False          # 回退不应再留痕
            rng = doc.Content
            find = rng.Find
            find.ClearFormatting()
            find.Text = " ".join(edit.new_text.split())[:60]
            find.Forward = True
            find.Wrap = WD_FIND_CONTINUE
            if not find.Execute():
                doc.TrackRevisions = previous
                return False, "未找到待回退的新条款文本"
            rng.Text = edit.original_text
            rng.Font.Color = 0                   # 恢复自动颜色
            doc.TrackRevisions = previous
            if save:
                doc.Save()
            return True, "已用反向替换恢复原文"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:120]}"

    def _apply_one(self, doc, edit: RevisionEdit) -> tuple[bool, str]:
        """在文档里找到原文并替换为建议条款（红字）。"""
        key = edit.search_key()
        if not key:
            return False, "修订缺少原文，跳过"
        try:
            rng = doc.Content
            find = rng.Find
            find.ClearFormatting()
            find.Text = key
            find.Forward = True
            find.Wrap = WD_FIND_CONTINUE
            find.MatchCase = False
            if not find.Execute():
                return False, f"未在文档中定位到原文片段：{key[:30]}…"
            rng.Text = edit.new_text
            rng.Font.Color = WD_COLOR_RED
            return True, f"已替换：{key[:30]}… → {edit.new_text[:30]}…"
        except Exception as exc:
            return False, f"替换失败：{type(exc).__name__}: {str(exc)[:100]}"


# --------------------------------------------------------------------------- 生成带修订痕迹的 DOCX

def _require_docx():
    try:
        import docx  # noqa: F401

        return docx
    except Exception:
        return None


def _append_revision_runs(paragraph, old_text: str, new_text: str) -> None:
    """用 OOXML 的 w:del / w:ins 写入"删除 + 插入"修订（Word 会显示为修订痕迹）。"""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    for run in list(paragraph.runs):
        run._element.getparent().remove(run._element)

    if old_text:
        del_el = OxmlElement("w:del")
        del_el.set(qn("w:id"), str(abs(hash(old_text)) % 100000))
        del_el.set(qn("w:author"), "ContractSentinel")
        del_el.set(qn("w:date"), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        run = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "B42332")
        strike = OxmlElement("w:strike")
        rpr.append(color)
        rpr.append(strike)
        run.append(rpr)
        del_text = OxmlElement("w:delText")
        del_text.set(qn("xml:space"), "preserve")
        del_text.text = old_text
        run.append(del_text)
        del_el.append(run)
        paragraph._p.append(del_el)

    if new_text:
        ins_el = OxmlElement("w:ins")
        ins_el.set(qn("w:id"), str(abs(hash(new_text)) % 100000))
        ins_el.set(qn("w:author"), "ContractSentinel")
        ins_el.set(qn("w:date"), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        run = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "B42332")
        underline = OxmlElement("w:u")
        underline.set(qn("w:val"), "single")
        rpr.append(color)
        rpr.append(underline)
        run.append(rpr)
        text = OxmlElement("w:t")
        text.set(qn("xml:space"), "preserve")
        text.text = new_text
        run.append(text)
        ins_el.append(run)
        paragraph._p.append(ins_el)


def _normalize(text: str) -> str:
    return "".join(text.split())


def generate_revised_docx(
    base_text: str,
    edits: list[RevisionEdit],
    out_path: str | Path,
    title: str = "合同修订版",
    mark_unapplied: bool = True,
) -> RewriteResult:
    """由全文 + 修订清单生成一份带修订痕迹的 Word 文档。"""
    docx = _require_docx()
    if docx is None:
        return RewriteResult(ok=False, method="docx-revision", message="未安装 python-docx，无法生成文档")

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    document = docx.Document()
    document.add_heading(title, level=1)

    paragraphs = [p for p in base_text.replace("\r", "\n").split("\n")]
    applied_ids: set[int] = set()
    applied = 0

    for raw in paragraphs:
        line = raw.rstrip()
        if not line.strip():
            document.add_paragraph("")
            continue
        normalized = _normalize(line)
        hit_index = None
        for idx, edit in enumerate(edits):
            key = _normalize(edit.original_text)
            if not key:
                continue
            if key in normalized or normalized in key:
                hit_index = idx
                break
        if hit_index is None:
            document.add_paragraph(line)
            continue

        edit = edits[hit_index]
        applied_ids.add(hit_index)
        applied += 1
        paragraph = document.add_paragraph()
        _append_revision_runs(paragraph, line.strip(), edit.new_text.strip())
        if edit.reason:
            note = document.add_paragraph()
            note_run = note.add_run(f"　↳ 修订理由：{edit.reason}（{edit.risk_name or edit.risk_type}）")
            note_run.italic = True
            note_run.font.size = docx.shared.Pt(9)

    unapplied = [e for i, e in enumerate(edits) if i not in applied_ids]
    if unapplied and mark_unapplied:
        document.add_page_break()
        document.add_heading("未能自动定位的修订（请人工核对）", level=2)
        for edit in unapplied:
            document.add_paragraph(f"· 原文：{edit.original_text[:120]}")
            paragraph = document.add_paragraph()
            _append_revision_runs(paragraph, "", edit.new_text)
            if edit.reason:
                document.add_paragraph(f"　↳ {edit.reason}").italic = True

    document.save(out)
    return RewriteResult(
        ok=True,
        method="docx-revision",
        message=f"已生成修订版：{out.name}（应用 {applied} 条，待人工核对 {len(unapplied)} 条）",
        output_path=str(out),
        applied=applied,
        skipped=len(unapplied),
    )


# --------------------------------------------------------------------------- PDF → Word 修订版（D2）

def extract_pdf_text(pdf_path: str | Path, max_chars: int = 400_000) -> str:
    """用 PyMuPDF 抽取 PDF 全文（按页拼接）。"""
    try:
        import pymupdf  # PyMuPDF 1.24+ 的新包名
    except Exception:
        try:
            import fitz as pymupdf  # 旧包名兜底
        except Exception:
            return ""
    try:
        with pymupdf.open(str(pdf_path)) as doc:
            parts = []
            total = 0
            for page in doc:
                text = page.get_text("text")
                parts.append(text)
                total += len(text)
                if total >= max_chars:
                    break
            return "\n".join(parts)[:max_chars]
    except Exception:
        return ""


def pdf_to_revision(
    pdf_path: str | Path,
    edits: list[RevisionEdit],
    out_dir: str | Path | None = None,
    title_suffix: str = "修订版",
) -> RewriteResult:
    """按 D2 决策：PDF 不做注释式修订，而是**重新生成 Word 修订版**。"""
    src = Path(pdf_path)
    if not src.exists():
        return RewriteResult(ok=False, method="pdf-to-docx", message=f"找不到 PDF：{src}")
    text = extract_pdf_text(src)
    if not text.strip():
        return RewriteResult(ok=False, method="pdf-to-docx",
                             message="该 PDF 没有可提取文本（可能是扫描件），请改走屏幕识别通道")
    out_dir = Path(out_dir) if out_dir else default_output_dir()
    out = out_dir / f"{src.stem}.{title_suffix}{DOCX_EXT}"
    result = generate_revised_docx(text, edits, out, title=f"{src.stem}（{title_suffix}）")
    result.method = "pdf-to-docx"
    return result


def generate_from_screen(
    screen_text: str,
    edits: list[RevisionEdit],
    name: str = "屏幕采集合同",
    out_dir: str | Path | None = None,
) -> RewriteResult:
    """网页 / 图片 / 无文本层场景：由屏幕识别全文生成整份修订合同。"""
    if not screen_text.strip():
        return RewriteResult(ok=False, method="docx-revision", message="没有可用的全文文本")
    out_dir = Path(out_dir) if out_dir else default_output_dir()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = out_dir / f"{name}.{stamp}.修订版{DOCX_EXT}"
    result = generate_revised_docx(screen_text, edits, out, title=f"{name}（修订版）")
    result.method = "docx-revision"
    return result
