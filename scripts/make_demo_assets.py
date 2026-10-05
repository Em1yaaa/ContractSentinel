"""生成演示/验证用的三份素材：PDF、网页（HTML）、图片（PNG）。

用法：
  .venv\\Scripts\\python.exe scripts\\make_demo_assets.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SAMPLES = ROOT / "samples"


def read_text() -> str:
    txt = SAMPLES / "示例合同-风险演示.txt"
    return txt.read_text(encoding="utf-8") if txt.exists() else ""


def make_pdf(text: str) -> Path:
    import pymupdf

    out = SAMPLES / "示例合同-风险演示.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)          # A4
    y = 60.0
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line:
            y += 8
            continue
        # fontname="china-s" 才能渲染中文（PyMuPDF 内置字体不支持 CJK）
        page.insert_text((56, y), line, fontsize=12, fontname="china-s")
        y += 20
        if y > 800:
            page = doc.new_page(width=595, height=842)
            y = 60.0
    doc.save(str(out))
    doc.close()
    return out


def make_png(pdf_path: Path) -> Path:
    import pymupdf

    out = SAMPLES / "示例合同-截图.png"
    doc = pymupdf.open(str(pdf_path))
    page = doc[0]
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2.6, 2.6))   # 放大一些，字更清楚
    pix.save(str(out))
    doc.close()
    return out


def make_html(text: str) -> Path:
    out = SAMPLES / "示例合同-网页版.html"
    body = "\n".join(
        f"<p>{line}</p>" if line.strip() else "<p>&nbsp;</p>" for line in text.splitlines()
    )
    out.write_text(
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>示例合同-风险演示（网页版）</title>"
        "<style>body{font:16px/1.9 'Microsoft YaHei',sans-serif;max-width:820px;margin:40px auto;"
        "color:#16253B;background:#fff}p{margin:0}</style></head><body>"
        f"<h2>技术服务合同（网页版·风险演示）</h2>{body}</body></html>",
        encoding="utf-8",
    )
    return out


def main() -> int:
    text = read_text()
    if not text:
        print("[fail] 找不到 samples/示例合同-风险演示.txt")
        return 2
    pdf = make_pdf(text)
    print(f"[ok] PDF   {pdf}  ({pdf.stat().st_size} 字节)")
    png = make_png(pdf)
    print(f"[ok] 图片  {png}  ({png.stat().st_size} 字节)")
    html = make_html(text)
    print(f"[ok] 网页  {html}  ({html.stat().st_size} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
