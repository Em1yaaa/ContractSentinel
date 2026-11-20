"""最小可行性探测：窗口识别 + 屏幕采集，只用 Python 标准库 ctypes，不依赖任何第三方包。

验证"桌面合同风险监控组件"的三个基础假设：
  1) 能否拿到前台窗口的标题 / 类名 / 进程名 / 精确物理边界（判断"用户在看哪个窗口"）
  2) 能否用 GDI BitBlt 采集屏幕像素，耗时是否可接受（OCR 兜底路径）
  3) 能否只采集前台窗口的 ROI（比全屏更快），并用帧哈希判断"画面是否变化"

隐私：只输出结构化摘要与哈希，绝不落盘任何截图。
用法：& "C:\\Program Files\\Python311\\python.exe" probes\\probe_windows.py
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import statistics
import sys
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
SRCCOPY = 0x00CC0020
BI_RGB = 0
DIB_RGB_COLORS = 0
SM_CXSCREEN, SM_CYSCREEN = 0, 1
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def bind() -> None:
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    user32.GetDC.restype = wt.HDC
    user32.GetDC.argtypes = [wt.HWND]
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wt.UINT]
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]


def window_text(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def bounds_of(hwnd: int) -> dict:
    raw = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(raw))
    frame = RECT()
    res = dwmapi.DwmGetWindowAttribute(
        wt.HWND(hwnd), ctypes.c_uint(DWMWA_EXTENDED_FRAME_BOUNDS), ctypes.byref(frame), ctypes.sizeof(frame)
    )
    use = frame if res == 0 else raw
    return {
        "window_rect": [raw.left, raw.top, raw.right, raw.bottom],
        "frame_bounds": [use.left, use.top, use.right, use.bottom],
        "size": [use.right - use.left, use.bottom - use.top],
    }


def is_cloaked(hwnd: int) -> bool:
    val = ctypes.c_int(0)
    ok = dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(DWMWA_CLOAKED), ctypes.byref(val), ctypes.sizeof(val))
    return bool(val.value) if ok == 0 else False


def enumerate_windows(limit: int = 500) -> list[dict]:
    found: list[dict] = []
    fg = int(user32.GetForegroundWindow())

    def cb(hwnd, _lp):
        if len(found) >= limit:
            return True
        h = int(hwnd)
        if not user32.IsWindowVisible(hwnd):
            return True
        title = window_text(hwnd)
        if not title.strip():
            return True
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        item = {
            "hwnd": h,
            "title": title[:120],
            "class": class_name(hwnd),
            "pid": int(pid.value),
            "process": process_name(pid.value),
            "foreground": h == fg,
            "cloaked": is_cloaked(h),
        }
        item.update(bounds_of(h))
        found.append(item)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return found


def grab_raw(x: int, y: int, w: int, h: int) -> tuple[bytes, float]:
    """GDI BitBlt 采集指定矩形，返回 (BGRA 字节, 毫秒)。"""
    start = time.perf_counter()
    hdc_screen = user32.GetDC(None)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, SRCCOPY)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # 负数 = 自上而下
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        data = buf.raw
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)
    return data, (time.perf_counter() - start) * 1000.0


def fnv1a(data: bytes, step: int = 64) -> str:
    h = 0x811C9DC5
    for i in range(0, len(data), step):
        h ^= data[i]
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


def measure(x: int, y: int, w: int, h: int, rounds: int = 5) -> dict:
    times: list[float] = []
    hashes: list[str] = []
    for _ in range(rounds):
        data, ms = grab_raw(x, y, w, h)
        times.append(ms)
        hashes.append(fnv1a(data))
    return {
        "size": [w, h],
        "ms_median": round(statistics.median(times), 1),
        "ms_min": round(min(times), 1),
        "ms_max": round(max(times), 1),
        "distinct_frames": len(set(hashes)),
        "frame_hash": hashes[-1],
    }


def dpi_probe() -> dict:
    info: dict = {}
    ctypes.windll.shcore.SetProcessDpiAwareness(2) if hasattr(ctypes.windll, "shcore") else None
    try:
        info["dpi_for_system"] = int(user32.GetDpiForSystem())
    except Exception:
        info["dpi_for_system"] = None
    try:
        info["dpi_for_window"] = int(user32.GetDpiForWindow(user32.GetForegroundWindow()))
    except Exception:
        info["dpi_for_window"] = None
    return info


def main() -> int:
    bind()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

    windows = enumerate_windows()
    fg = next((w for w in windows if w["foreground"]), None)
    cursor = wt.POINT()
    user32.GetCursorPos(ctypes.byref(cursor))

    screen_w = user32.GetSystemMetrics(SM_CXSCREEN)
    screen_h = user32.GetSystemMetrics(SM_CYSCREEN)
    virt = [
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    ]

    report: dict = {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "dpi": dpi_probe(),
        "primary_screen": [screen_w, screen_h],
        "virtual_screen": virt,
        "window_count": len(windows),
        "foreground": fg,
        "cursor": [cursor.x, cursor.y],
    }

    try:
        report["capture_fullscreen"] = measure(0, 0, screen_w, screen_h)
    except Exception as exc:
        report["capture_fullscreen"] = {"error": str(exc)}

    if fg and fg["size"][0] > 0 and fg["size"][1] > 0:
        x, y, r, b = fg["frame_bounds"]
        try:
            report["capture_foreground_roi"] = measure(x, y, r - x, b - y)
        except Exception as exc:
            report["capture_foreground_roi"] = {"error": str(exc)}

    report["top_windows"] = windows[:12]
    report["note"] = "只输出摘要与帧哈希，未落盘任何截图。"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
