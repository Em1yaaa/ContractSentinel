"""生成一份用于真机演示的示例合同（.docx，不依赖 python-docx：直接写最小 OOXML 包）。

内容刻意包含 docs/02 §4.3 演示规则覆盖的典型风险条款：
  单方解除 / 无限责任 / 高额违约金 / 90 日付款 / 甲方主观验收 / 缺责任上限

用法：.venv\\Scripts\\python.exe scripts\\make_sample_contract.py
输出：samples\\示例合同-风险演示.docx
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "samples"

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

TITLE = "技术服务合同（风险演示用示例）"

PARAGRAPHS: list[str] = [
    "甲方：华信科技有限公司",
    "乙方：启明信息技术有限公司",
    "签订日期：2026年10月1日",
    "合同金额：人民币 1,200,000 元",
    "",
    "第一条 服务内容",
    "乙方向甲方提供企业合同智能审核系统的开发与部署服务，具体范围以附件一《需求说明书》为准。",
    "",
    "第二条 合同价款与支付",
    "本合同总价款为人民币 1,200,000 元。甲方于验收合格后 90 日内支付合同款项。",
    "乙方应在甲方付款前开具增值税专用发票，未开具发票的，甲方有权顺延付款且不承担违约责任。",
    "",
    "第三条 验收",
    "乙方完成开发后提交验收申请，验收是否合格以甲方满意为准，甲方有权决定是否组织验收。",
    "",
    "第四条 违约责任",
    "乙方逾期交付的，每逾期一日应按合同总金额的 3% 向甲方支付违约金，上不封顶。",
    "因乙方原因导致甲方产生任何损失的，乙方承担全部赔偿责任，包括但不限于直接损失、间接损失与可得利益损失。",
    "",
    "第五条 合同的解除",
    "甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。",
    "乙方不得单方解除本合同。",
    "",
    "第六条 保密",
    "乙方对本合同内容及履行过程中知悉的甲方一切信息负有永久保密义务，无任何例外情形。",
    "",
    "第七条 其他",
    "本合同自双方盖章之日起生效，未尽事宜由甲方另行决定。",
]


def build_docx(path: Path) -> None:
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

    rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

    body_parts: list[str] = []
    for idx, text in enumerate([TITLE, ""] + PARAGRAPHS):
        if idx == 0:
            body_parts.append(
                '<w:p><w:pPr><w:jc w:val="center"/></w:pPr><w:r><w:rPr><w:b/><w:sz w:val="32"/></w:rPr>'
                f'<w:t xml:space="preserve">{_esc(text)}</w:t></w:r></w:p>'
            )
            continue
        body_parts.append(
            '<w:p><w:r><w:rPr><w:sz w:val="22"/></w:rPr>'
            f'<w:t xml:space="preserve">{_esc(text)}</w:t></w:r></w:p>'
        )

    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>" + "".join(body_parts) + "</w:body></w:document>"
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)


def _esc(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def main() -> int:
    out = OUT_DIR / "示例合同-风险演示.docx"
    build_docx(out)
    print(f"已生成：{out}（{out.stat().st_size} 字节）")
    txt = OUT_DIR / "示例合同-风险演示.txt"
    txt.write_text(TITLE + "\n\n" + "\n".join(PARAGRAPHS), encoding="utf-8")
    print(f"同时生成纯文本副本：{txt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
