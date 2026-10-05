"""M2 真机验证：从 WPS/Word 读取"你正在看的那份合同"的全文，做条款切片与全文规则扫描。

这条链路对应 FR-03（找到文件直接全文阅读）+ FR-04（联系前后文）+ 全文预热扫描。
只读：通过 COM 附着已运行的 WPS 实例，只取属性，不保存、不修改、不弹窗。

用法：
  .venv\\Scripts\\python.exe scripts\\check_document.py
  .venv\\Scripts\\python.exe scripts\\check_document.py --include-text   # 结果里带上全文（默认不带）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import config, context as ctx_mod, document as doc_mod, fuse, rules as rules_mod, winapi  # noqa: E402


def scan_document(ref: doc_mod.DocumentRef, rule_set: rules_mod.RuleSet) -> tuple[list[fuse.Finding], list[ctx_mod.Segment], dict]:
    segments = ctx_mod.segment_document(ref.text)
    findings: list[fuse.Finding] = []
    for seg in segments:
        for rule in rule_set.rules:
            if not rule.enabled:
                continue
            ok, token = rule.match(seg.text)
            if not ok:
                continue
            line = next((ln for ln in seg.text.split("\n") if token and token in ln), seg.text.split("\n")[0])
            findings.append(
                fuse.Finding(
                    risk_type=rule.risk_type,
                    risk_level=rule.default_level,
                    evidence=line.strip()[:200],
                    risk_name=rule.risk_name,
                    reason=f"全文扫描命中规则 {rule.code}（{rule.category}）：{line.strip()[:60]}",
                    suggestion=rule.suggestion_template,
                    confidence=rules_mod.RULE_CONFIDENCE,
                    source="RULE",
                    clause_number=seg.clause_number,
                    segment_index=seg.index,
                    matched_rule=rule.code,
                )
            )
    merged = fuse.merge_findings(findings)
    score = fuse.score_findings(merged)
    return merged, segments, score


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--include-text", action="store_true", help="结果 JSON 里带上全文（默认不带，注意隐私）")
    args = parser.parse_args()

    config.ensure_dirs()
    started = time.time()
    print("=" * 78)
    print("ContractSentinel · M2 文档定位与全文扫描（真机）")
    print("=" * 78)

    info = winapi.foreground_info()
    if info is None:
        print("[fatal] 没有前台窗口")
        return 2
    print(f"前台窗口：{info.process} | {info.title[:60]}")

    resolver = doc_mod.DocumentResolver(ttl_s=0.0)
    ref = resolver.resolve(info)
    if ref is None:
        print("[fail] 未能定位文档（该进程不在文档类白名单，或 COM 不可用）")
        return 3
    print(f"\n[1] 文档定位：{ref.kind} / {ref.source}")
    print(f"     路径：{ref.path or '（无）'}")
    print(f"     名称：{ref.name}  段落 {ref.paragraph_count}  字符 {ref.char_count}  指纹 {ref.text_hash}")
    print(f"     只读={ref.read_only} 已保存={ref.saved}  元信息={ref.meta}")
    if not ref.text:
        print("[warn] 拿到了文档但没有正文（COM 只返回了路径）")
        return 4

    rule_set = rules_mod.load_rules()
    print(f"\n[2] 全文扫描（规则来源 {rule_set.source}，{rule_set.count} 条）")
    merged, segments, score = scan_document(ref, rule_set)
    print(f"     切分 {len(segments)} 个条款片段，命中 {len(merged)} 条风险")

    print("\n[3] 片段与命中明细")
    for seg in segments:
        seg_hits = [f for f in merged if f.segment_index == seg.index]
        head = seg.text.split("\n", 1)[0][:40]
        mark = "  " if not seg_hits else "->"
        print(f"  {mark} #{seg.index} {seg.clause_number or '—':<6} {len(seg.text):>4}字  {head}")
        for f in seg_hits:
            print(f"        [{f.risk_level:<6}] {f.risk_name:<20} 置信度 {f.confidence:.2f}  {f.evidence[:42]}")

    print("\n[4] 融合与评分")
    print(f"     总分 {score['score']}（{score['grade']}）  明细 {score['score_breakdown']}")

    print("\n[5] 上下文窗口示例（送 VLM 时会带上前后的原文）")
    if len(segments) > 3:
        window = ctx_mod.context_for(segments, 3, depth=1, doc_name=ref.name, doc_hash=ref.text_hash)
        payload = window.prompt_payload()
        print(f"     片段 #3：{payload['clause'][:50]}")
        print(f"     前文 {len(payload['context_before'])} 字 | 后文 {len(payload['context_after'])} 字")

    payload_out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "window": {"process": info.process, "title": info.title},
        "document": ref.to_dict(with_text=args.include_text),
        "rule_source": rule_set.source,
        "rule_version": rule_set.version,
        "segment_count": len(segments),
        "segments": [s.to_dict() for s in segments],
        "findings": [f.to_dict() for f in merged],
        "score": score,
        "resolver_stats": resolver.stats,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
    }
    out = config.STORAGE_DIR / "document_scan.json"
    out.write_text(json.dumps(payload_out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{out}")
    return 0 if merged else 1


if __name__ == "__main__":
    raise SystemExit(main())
