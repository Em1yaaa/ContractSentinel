"""生成两份用于检测演示的合同（.docx + .txt 成对，不依赖 python-docx：直接写最小 OOXML 包）。

为什么要两份对照：
  * `示例合同-高风险检测.docx` —— 故意把 ContractMind 规则库里的高风险写法**逐条写进去**
    （无限责任/不设上限、违约金 50%、随时单方解除、自动续约、付款条件受制于第三方、
    180 日账期、验收以甲方满意为准、知识产权全部归甲方、永久保密、境外法院管辖、
    乙方承担全部损失甲方不担责、单方修改且乙方无异议权、最终解释权归甲方），
    并且**故意不写**责任上限/争议解决/不可抗力，金额前后不一致、日期逻辑冲突。
    → 用来验证"能框出问题条款"。
  * `示例合同-合规对照.docx` —— 同样的业务，但条款写得平衡合规（责任有上限、违约金 0.05%
    且累计 15% 封顶、验收有客观标准、解除有边界且对等、保密 3 年含例外、账期短、
    争议解决与不可抗力齐备、主体信息完整、金额与日期自洽）。
    → 用来验证"没有问题条款时不出框（也不该误报）"。

用法：
  .venv\\Scripts\\python.exe scripts\\make_detection_samples.py
  .venv\\Scripts\\python\\python.exe ... --screening   # 顺带跑一遍筛选，看看能筛出几条
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "samples"

# --------------------------------------------------------------------------- 高风险
RISKY_TITLE = "技术服务合同（高风险检测用样本）"
RISKY = [
    "甲方：华信科技有限公司",
    "乙方：启明信息技术有限公司",
    "签订日期：2026年10月05日",
    "合同金额：人民币 1,200,000 元",
    "",
    "第一条 服务内容",
    "乙方向甲方提供企业合同智能审核系统的开发与部署服务，并在上线后提供运维支持。",
    "",
    "第二条 合同价款与支付",
    "本合同总价款为人民币 1,500,000 元（大写：壹佰伍拾万元整）。",
    "甲方于验收合格后 180 日内支付合同款项。",
    "甲方于收到第三方付款后支付乙方款项；若项目资金未到位，甲方无须支付。",
    "甲方有权单方变更价格，乙方无权提出异议。",
    "",
    "第三条 验收",
    "乙方完成开发后向甲方提交验收申请，验收是否合格以甲方满意为准。",
    "甲方有权自行决定验收时间，乙方无权提出异议。",
    "",
    "第四条 违约责任与赔偿",
    "乙方逾期交付的，违约金按合同总金额的 50% 计算，且甲方有权直接从应付款中扣除。",
    "因任何原因造成甲方损失的，均由乙方承担全部损失，甲方不承担任何责任。",
    "乙方就本合同承担无限连带责任，赔偿责任不设上限。",
    "",
    "第五条 合同的解除与续期",
    "甲方有权随时单方解除本合同，无需提前通知乙方，亦无需承担任何责任。",
    "本合同期满后自动续约一年，甲方无需另行通知，乙方无权提出异议。",
    "",
    "第六条 知识产权与保密",
    "本合同项下产生的全部知识产权全部归甲方所有，乙方不得另行使用。",
    "乙方对甲方所有信息永久保密，不得以任何理由披露。",
    "",
    "第七条 其他",
    "甲方有权单方修改本合同条款，修改后即生效。",
    "本合同的最终解释权归甲方所有。",
    "因本合同产生的争议，提交甲方指定的境外法院管辖。",
    "本合同一式两份，双方各执一份。",
    "",
    "甲方（盖章）：________________",
    "乙方（盖章）：________________",
]

# --------------------------------------------------------------------------- 合规对照
CLEAN_TITLE = "技术服务合同（合规对照用样本）"
CLEAN = [
    "甲方：华信科技有限公司  统一社会信用代码：91310000MA1K000000",
    "乙方：启明信息技术有限公司  统一社会信用代码：91310000MA1K111111",
    "签订日期：2026年10月05日",
    "合同金额：人民币 1,200,000 元（大写：壹佰贰拾万元整）",
    "",
    "第一条 服务内容",
    "乙方向甲方提供企业合同智能审核系统的开发与部署服务，并提供为期 3 个月的培训与运维支持。",
    "",
    "第二条 合同价款与支付",
    "本合同总价款为人民币 1,200,000 元（大写：壹佰贰拾万元整），已包含开发、部署、培训、",
    "质保期服务及税费。付款节点：（1）签订生效后 7 个工作日内支付 30%；",
    "（2）初验通过后 10 个工作日内支付 40%；（3）终验合格后 30 个工作日内支付剩余 30%。",
    "乙方在每次付款前开具对应金额的增值税专用发票。",
    "",
    "第三条 验收",
    "乙方完成开发部署后提交验收申请及全套交付文档。甲方收到申请后 15 个工作日内组织验收。",
    "验收标准按附件《需求说明书》约定的功能与性能指标执行；",
    "验收结果不以甲方主观满意作为唯一判定标准。验收不合格的，乙方在 15 日内完成整改并重新提交。",
    "",
    "第四条 违约责任与责任上限",
    "乙方逾期交付的，每逾期一日按合同总金额 0.05% 向甲方支付违约金，",
    "违约金累计总额最高不超过合同总金额的 15%。甲方逾期付款的，按应付未付款项 0.05%/日承担违约责任。",
    "除故意或重大过失以及依法不得限制的责任外，任何一方的累计赔偿责任不超过合同总金额。",
    "任何一方违约，守约方的损失赔偿以可预见的直接损失为限。",
    "",
    "第五条 合同的解除",
    "任何一方发生根本违约，经书面催告后 15 日内仍未纠正的，守约方有权解除本合同。",
    "任何一方不得无理由单方随意解除合同；解除后已完成服务对应的费用双方据实结算。",
    "",
    "第六条 保密",
    "双方对履约过程中获取的对方商业资料、技术文档、业务数据承担保密义务，",
    "保密期限为合同终止后 3 年。法律法规要求披露或信息已经公开的，保密义务自动免除。",
    "",
    "第七条 不可抗力",
    "因不可抗力不能履行合同的，受影响方应及时通知对方并在合理期限内提供证明，",
    "双方协商延期履行、部分履行或解除合同，互不承担违约责任。",
    "",
    "第八条 争议解决",
    "因本合同产生的争议，双方友好协商解决；协商不成的，提交甲方所在地有管辖权的人民法院诉讼解决。",
    "",
    "第九条 其他",
    "本合同自双方授权代表签字并加盖公章之日起生效。未尽事宜双方协商一致后签订书面补充协议，",
    "补充协议与本合同具有同等效力。本合同一式两份，双方各执一份。",
    "",
    "甲方（盖章）：________________  授权代表：________________",
    "乙方（盖章）：________________  授权代表：________________",
]

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""


def _esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def build_docx(path: Path, title: str, paragraphs: list[str]) -> None:
    parts = ['<w:p><w:pPr><w:jc w:val="center"/></w:pPr><w:r><w:rPr><w:b/><w:sz w:val="32"/></w:rPr>'
             f'<w:t xml:space="preserve">{_esc(title)}</w:t></w:r></w:p>']
    for text in paragraphs:
        parts.append('<w:p><w:r><w:rPr><w:sz w:val="22"/></w:rPr>'
                     f'<w:t xml:space="preserve">{_esc(text)}</w:t></w:r></w:p>')
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body>" + "".join(parts) + "</w:body></w:document>")
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES)
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("word/document.xml", document)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--screening", action="store_true", help="生成后跑一遍本地筛选看看能筛出几条")
    args = ap.parse_args()

    samples = [
        ("示例合同-高风险检测", RISKY_TITLE, RISKY),
        ("示例合同-合规对照", CLEAN_TITLE, CLEAN),
    ]
    print(f"输出目录：{OUT_DIR}\n")
    for stem, title, paras in samples:
        docx = OUT_DIR / f"{stem}.docx"
        txt = OUT_DIR / f"{stem}.txt"
        build_docx(docx, title, paras)
        txt.write_text(title + "\n\n" + "\n".join(paras) + "\n", encoding="utf-8")
        body = len("".join("".join(paras).split()))
        print(f"  {docx.name:34s} {docx.stat().st_size:>7} 字节   正文 {body} 字")
        print(f"  {txt.name:34s} {txt.stat().st_size:>7} 字节")

    if args.screening:
        from sentinel import rules as R
        from sentinel.docscan import DocumentScanner
        from sentinel.document import DocumentResolver

        rs = R.load_rules()
        print(f"\n=== 本地筛选（规则 {rs.source} · {rs.count} 条） ===")
        for stem, _title, _paras in samples:
            text = DocumentResolver.read_file_text(OUT_DIR / f"{stem}.docx")
            findings = DocumentScanner(rule_set=rs).findings_for(
                text, title=f"{stem}.docx", path=str(OUT_DIR / f"{stem}.docx"))
            print(f"\n{stem}.docx → {len(findings)} 条")
            for f in findings:
                print(f"   {f.level:6s} {f.risk_name:22s} {(f.evidence or '')[:38]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
