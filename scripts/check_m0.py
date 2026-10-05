"""M0 自检：把 docs/05 §3 的技术验证项跑成可复现的证据。

覆盖：
  V1 采集性能（GDI 兜底路径的实测值）        V2 OCR 可用性与耗时
  V3 窗口识别 / 白名单匹配                    V4 DPI 与坐标口径
  V6 覆盖层创建与鼠标穿透切换（PySide6 可用时）
  V7 只读纪律：ContractMind 目录是否被本次运行改动过

用法：.venv\\Scripts\\python.exe scripts\\check_m0.py [--seconds 6]
输出：控制台报告 + storage/m0_report.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 控制台是 GBK 时，中文窗口标题会触发 UnicodeEncodeError（本机实测）
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from sentinel import capture, config, winapi  # noqa: E402
from sentinel.dpi import DisplayManager  # noqa: E402
from sentinel.paths import contractmind_home  # noqa: E402

CONTRACTMIND = contractmind_home()      # 可配置 / 自动发现，不写死路径
REPORT_PATH = config.STORAGE_DIR / "m0_report.json"


def scan_contractmind(since_ts: float) -> dict:
    """V7：本次运行期间 ContractMind 是否被写入（只读约束的自动化检查）。"""
    changed: list[str] = []
    if not CONTRACTMIND.exists():
        return {"exists": False, "changed": [], "checked": 0}
    checked = 0
    for path in CONTRACTMIND.rglob("*"):
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        checked += 1
        try:
            if path.stat().st_mtime > since_ts:
                changed.append(str(path.relative_to(CONTRACTMIND)))
        except OSError:
            continue
    return {"exists": True, "changed": changed[:50], "changed_count": len(changed), "checked": checked}


def v4_display(display: DisplayManager) -> dict:
    info = display.describe()
    primary = display.primary
    return {
        "ok": True,
        "awareness": info["awareness"],
        "system_dpi": info["system_dpi"],
        "monitor_count": len(info["monitors"]),
        "primary_size_physical": primary.size,
        "primary_scale": primary.scale,
        "virtual_bounds": info["virtual_bounds"],
        "monitors": info["monitors"],
    }


def v3_windows(settings: config.Settings) -> dict:
    windows = winapi.enum_windows()
    foreground = winapi.foreground_info()
    by_process: dict[str, int] = {}
    for w in windows:
        by_process[w.process] = by_process.get(w.process, 0) + 1
    monitored = [w.process for w in windows if settings.is_monitored(w.process)]
    return {
        "ok": bool(windows),
        "window_count": len(windows),
        "process_count": len(by_process),
        "top_processes": sorted(by_process.items(), key=lambda kv: -kv[1])[:8],
        "monitored_found": sorted(set(monitored)),
        "foreground": foreground.to_dict() if foreground else None,
    }


def v1_capture(display: DisplayManager, rounds: int = 5) -> dict:
    fg = winapi.foreground_info()
    results: dict = {"ok": False}
    if fg is None:
        return results
    x, y, w, h = fg.client_rect
    if w <= 0 or h <= 0:
        return results

    times: list[float] = []
    signatures: list[bytes] = []
    for _ in range(rounds):
        frame = capture.capture_rect(x, y, w, h)
        times.append(frame.elapsed_ms)
        signatures.append(capture.region_signature(frame.data, frame.width, frame.height))

    # 对比：显式关闭 CAPTUREBLT（默认开启，见 capture.capture_rect 的说明）
    blt_times: list[float] = []
    for _ in range(3):
        blt_times.append(capture.capture_rect(x, y, w, h, captureblt=False).elapsed_ms)

    distinct = len({bytes(s) for s in signatures})
    distances = [
        round(capture.signature_distance(signatures[i], signatures[i + 1]), 5)
        for i in range(len(signatures) - 1)
    ]
    results = {
        "ok": True,
        "channel": "gdi-bitblt",
        "window": {"process": fg.process, "title": fg.title[:40], "client_size": [w, h]},
        "gdi_ms_median": round(statistics.median(times), 1),
        "gdi_ms_min": round(min(times), 1),
        "gdi_ms_p95": round(sorted(times)[max(0, int(len(times) * 0.95) - 1)], 1),
        "gdi_no_captureblt_ms_median": round(statistics.median(blt_times), 1),
        "frame_signature_distinct": distinct,
        "signature_distances": distances,
        "note": "GDI 是兜底通道；目标通道 WGC 待接入（见 docs/05 V1）",
    }
    return results


def v2_ocr(rounds: int = 3, roi: tuple[int, int] = (1400, 900)) -> dict:
    """OCR 可用性与耗时。

    注意两点（本机实测踩过的坑）：
      1) 首次调用包含 ONNX 模型加载（数秒），必须**先预热再计时**，否则中位数被污染；
      2) 不要先把整屏缩小再 OCR —— 文字变小会明显掉精度。
         真实路径是"按原生分辨率只采阅读区"（ROI），因此这里测的是 ROI。
    """
    try:
        from sentinel.vision import ocr as ocr_vision
    except Exception as exc:
        return {"ok": False, "error": f"import 失败: {exc}"}

    available, err = ocr_vision.available()
    if not available:
        return {"ok": False, "error": err}
    ocr_vision.configure(settings_threads := config.Settings.load().analysis.ocr_intra_threads)
    print(f"      （OCR 线程数 = {settings_threads}）")

    fg = winapi.foreground_info()
    if fg is None:
        return {"ok": False, "error": "无前台窗口"}
    cx, cy, cw, ch = fg.client_rect
    if cw < 200 or ch < 200:
        return {"ok": False, "error": "客户区太小"}

    rw = min(roi[0], cw)
    rh = min(roi[1], ch)
    x = cx + max(0, (cw - rw) // 2)
    y = cy + max(0, (ch - rh) // 2)
    frame = capture.capture_rect(x, y, rw, rh)

    warm = ocr_vision.recognize(frame)                   # 预热：加载模型，不计入统计
    times: list[float] = []
    result = warm
    for _ in range(rounds):
        result = ocr_vision.recognize(frame)
        times.append(result.elapsed_ms)

    sample = [line.to_dict() for line in result.lines[:5]]
    rects = [line.bbox for line in result.lines[:3]]
    return {
        "ok": True,
        "provider": result.provider,
        "engine": "rapidocr-onnxruntime",
        "region": [rw, rh],
        "region_is_roi": True,
        "region_origin": [x, y],
        "warmup_ms": round(warm.elapsed_ms, 1),
        "ocr_ms_median": round(statistics.median(times), 1),
        "ocr_ms_all": [round(t, 1) for t in times],
        "line_count": len(result.lines),
        "mean_confidence": round(
            sum(line.confidence for line in result.lines) / max(1, len(result.lines)), 3
        ),
        "sample_lines": sample,
        "sample_line_rects": [[round(v, 1) for v in r] for r in rects],
        "note": "bbox 为截图内像素坐标；加上区域原点即为屏幕物理像素",
    }


def v6_overlay(seconds: float = 3.0) -> dict:
    try:
        from PySide6.QtCore import QTimer
        from sentinel.overlay import Hit, OverlayApp
    except Exception as exc:
        return {"ok": False, "error": f"PySide6 不可用: {exc}"}

    display = DisplayManager(config.Settings.load().dpi)
    app = OverlayApp(display, high_contrast=False)
    hwnd = int(app.window.winId())
    demo = [
        Hit(
            hit_id="demo-high",
            rect=(300, 300, 900, 340),
            level="HIGH",
            risk_type="UNILATERAL_TERMINATION",
            risk_name="单方解除权缺少合理边界",
            evidence="甲方有权随时解除本合同且无需承担任何责任",
            reason="解除权无前置条件、无通知期、无赔偿责任，相对方前期投入无法收回。",
            suggestion="补充书面通知期与解除情形，并约定因解除方原因造成损失的赔偿责任。",
        ),
        Hit(
            hit_id="demo-low",
            rect=(300, 420, 900, 460),
            level="LOW",
            risk_type="LONG_PAYMENT_TERM",
            risk_name="付款周期过长",
            evidence="甲方于验收合格后 90 日内支付合同款项",
            reason="付款周期偏长，影响现金流。",
            suggestion="建议缩短至 30 日内并约定逾期利息。",
        ),
    ]
    app.window.set_hits(demo)
    app.window.set_status("M0 自检")
    app.show()

    states: list[bool] = []

    def probe() -> None:
        states.append(app.window._click_through)

    QTimer.singleShot(int(seconds * 1000), app.quit)
    timer = QTimer()
    timer.timeout.connect(probe)
    timer.start(150)
    code = app.run()
    return {
        "ok": code == 0,
        "hwnd": hwnd,
        "demo_hits": len(demo),
        "click_through_samples": states[:10],
        "default_click_through": states[0] if states else None,
        "note": "鼠标不在卡片上时应为 True（穿透）；把鼠标移到卡片上应变为 False",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=3.0, help="覆盖层自检持续时间")
    parser.add_argument("--skip-overlay", action="store_true")
    parser.add_argument("--skip-ocr", action="store_true")
    args = parser.parse_args()

    config.ensure_dirs()
    started = time.time()
    settings = config.Settings.load()

    report: dict = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "executable": sys.executable,
    }

    print("=" * 78)
    print("ContractSentinel · M0 自检")
    print("=" * 78)

    display = DisplayManager(settings.dpi)
    report["V4_display"] = v4_display(display)
    print(f"\n[V4] DPI 感知={report['V4_display']['awareness']} "
          f"系统 DPI={report['V4_display']['system_dpi']} "
          f"主屏={report['V4_display']['primary_size_physical']} @{report['V4_display']['primary_scale']}x")

    report["V3_windows"] = v3_windows(settings)
    v3 = report["V3_windows"]
    print(f"[V3] 可见窗口 {v3['window_count']} 个 / 进程 {v3['process_count']} 类；"
          f"白名单命中 {v3['monitored_found'] or '（当前无）'}")
    if v3["foreground"]:
        fg = v3["foreground"]
        print(f"     前台：{fg['process']} | {fg['title'][:44]} | 客户区 {fg['client_size']}")

    report["V1_capture"] = v1_capture(display)
    if report["V1_capture"].get("ok"):
        v1 = report["V1_capture"]
        print(f"[V1] GDI 采集中位 {v1['gdi_ms_median']}ms（min {v1['gdi_ms_min']} / p95 {v1['gdi_ms_p95']}）"
              f" | 关闭 CAPTUREBLT {v1['gdi_no_captureblt_ms_median']}ms"
              f" | 帧指纹去重 {v1['frame_signature_distinct']}/{len(v1['signature_distances']) + 1}")

    if not args.skip_ocr:
        report["V2_ocr"] = v2_ocr()
        v2 = report["V2_ocr"]
        if v2.get("ok"):
            print(f"[V2] OCR {v2['provider']} | ROI {v2['region']} | 预热 {v2['warmup_ms']}ms | "
                  f"中位 {v2['ocr_ms_median']}ms  各轮 {v2['ocr_ms_all']}")
            print(f"     行 {v2['line_count']} | 平均置信度 {v2['mean_confidence']}")
            if v2.get("sample_line_rects"):
                print(f"     首行框（截图内坐标）：{v2['sample_line_rects'][0]}")
            for line in v2["sample_lines"][:3]:
                print(f"     · {line['text'][:52]}")
        else:
            print(f"[V2] OCR 不可用：{v2.get('error')}")

    if not args.skip_overlay:
        print(f"\n[V6] 覆盖层自检 {args.seconds}s（注意屏幕上会出现两个演示框与提示卡）…")
        report["V6_overlay"] = v6_overlay(args.seconds)
        v6 = report["V6_overlay"]
        print(f"[V6] {'OK' if v6.get('ok') else '失败'} | 默认穿透={v6.get('default_click_through')} "
              f"采样={v6.get('click_through_samples')}")
        if v6.get("error"):
            print(f"      {v6['error']}")

    report["V7_contractmind_readonly"] = scan_contractmind(started)
    v7 = report["V7_contractmind_readonly"]
    if v7.get("exists"):
        status = "✅ 本次运行未改动 ContractMind" if not v7.get("changed_count") else \
                 f"❌ 检测到 {v7['changed_count']} 个文件被改动：{v7['changed'][:5]}"
        print(f"\n[V7] {status}（扫描 {v7['checked']} 个文件）")
    else:
        print("\n[V7] ContractMind 目录不存在，跳过")

    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已写入：{REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
