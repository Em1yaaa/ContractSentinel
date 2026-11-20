"""屏幕采集。

本机实测（probes/probe_result.json）：GDI BitBlt 采 3840×2160 中位 60.6 ms/帧，
前台窗口 ROI 50.3 ms —— 不足以支撑高频轮询。因此：

  * `capture_rect()`      —— GDI 兜底（≤2 fps 场景、或 WGC 不可用时）
  * `capture_window_pw()` —— PrintWindow(PW_RENDERFULLCONTENT)，可采被遮挡的窗口
  * `region_signature()`  —— 降采样指纹，用"画面是否变化"驱动分析（省掉固定帧率）

WGC（Windows Graphics Capture）通道在 M0 验证后接入，接口保持同构。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time

import numpy as _np

from . import winapi

gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
user32 = winapi.user32

SRCCOPY = 0x00CC0020
BI_RGB = 0
DIB_RGB_COLORS = 0
PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
CAPTUREBLT = 0x00400000


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class Frame:
    """一帧 BGRA 像素（top-down，stride = width*4）。"""

    __slots__ = ("data", "width", "height", "rect", "elapsed_ms")

    def __init__(self, data: bytes, width: int, height: int, rect: tuple[int, int, int, int], elapsed_ms: float):
        self.data = data
        self.width = width
        self.height = height
        self.rect = rect
        self.elapsed_ms = elapsed_ms

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    def pixel(self, x: int, y: int) -> tuple[int, int, int]:
        """返回 (B, G, R)，越界返回 (0,0,0)。"""
        if not (0 <= x < self.width and 0 <= y < self.height):
            return (0, 0, 0)
        i = (y * self.width + x) * 4
        return (self.data[i], self.data[i + 1], self.data[i + 2])

    def sample_region_median(self, x0: int, y0: int, x1: int, y1: int, step: int = 3) -> tuple[int, int, int]:
        """区域内像素的中位色——用于"原文覆盖"时取纸张底色（见 docs/02 §5.4）。"""
        xs = range(max(0, x0), min(self.width, x1), max(1, step))
        ys = range(max(0, y0), min(self.height, y1), max(1, step))
        buckets = [[], [], []]
        for y in ys:
            row = y * self.width
            for x in xs:
                i = (row + x) * 4
                buckets[0].append(self.data[i])
                buckets[1].append(self.data[i + 1])
                buckets[2].append(self.data[i + 2])
        if not buckets[0]:
            return (255, 255, 255)
        out = []
        for b in buckets:
            b.sort()
            out.append(b[len(b) // 2])
        return (out[0], out[1], out[2])


_bind_done = False


def bind() -> None:
    global _bind_done
    if _bind_done:
        return
    user32.GetDC.restype = wt.HDC
    user32.GetDC.argtypes = [wt.HWND]
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.GetWindowDC.restype = wt.HDC
    user32.GetWindowDC.argtypes = [wt.HWND]
    user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi32.StretchBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
    gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                                ctypes.POINTER(BITMAPINFO), wt.UINT]
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]
    _bind_done = True


def _new_bitmap(hdc_screen, w: int, h: int):
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    return hdc_mem, hbmp, old


def _read_pixels(hdc_mem, hbmp, w: int, h: int) -> bytes:
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h              # 负数 = 自上而下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
    return buf.raw


def _cleanup(hdc_screen, hwnd_for_dc, hdc_mem, hbmp, old) -> None:
    gdi32.SelectObject(hdc_mem, old)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(hwnd_for_dc, hdc_screen)


def capture_rect(x: int, y: int, w: int, h: int, captureblt: bool = False) -> Frame:
    """GDI BitBlt 采集屏幕矩形（物理像素坐标）。

    默认 captureblt=False（纯 SRCCOPY）：读 DWM 合成后的真实桌面——即用户看到的画面。
    2026-11-12 显示设置变更后（4K→双 2560×1440）实测：CAPTUREBLT 路径对 GPU 合成
    表面返回纯白（驱动/DWM 状态异常），而纯 SRCCOPY 正常；且纯 SRCCOPY 天然排除
    分层窗口（含本程序自己的覆盖层），避免自反馈。captureblt=True 保留为选项。
    两种方式都远慢于目标通道 WGC（见 docs/05 V1），GDI 仅作兜底。
    """
    if w <= 0 or h <= 0:
        raise ValueError(f"非法矩形尺寸: {w}x{h}")
    bind()
    start = time.perf_counter()
    hdc_screen = user32.GetDC(None)
    hdc_mem, hbmp, old = _new_bitmap(hdc_screen, w, h)
    flags = SRCCOPY | (CAPTUREBLT if captureblt else 0)
    try:
        ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, flags)
        if not ok:
            raise OSError("BitBlt 失败（可能是受保护内容或远程桌面）")
        data = _read_pixels(hdc_mem, hbmp, w, h)
    finally:
        _cleanup(hdc_screen, None, hdc_mem, hbmp, old)
    return Frame(data, w, h, (x, y, x + w, y + h), (time.perf_counter() - start) * 1000.0)


def capture_rect_ds(x: int, y: int, w: int, h: int, scale: float = 0.5, captureblt: bool = False) -> Frame:
    """降采样采集：StretchBlt 把屏幕区域直接缩放到 w*scale × h*scale 的内存位图再读出。

    2026-11-12 延迟优化：高频跟随探针只需要"行均值剖面"，不需要像素级锐度。
    本机实测 800×560 全分辨率 BitBlt+GetDIBits ≈ 19ms，半分辨率 StretchBlt 显著更低。
    返回 Frame 的 rect 仍是原屏幕区域 (x,y,x+w,y+h)，width/height 为缩放后尺寸。
    """
    if w <= 0 or h <= 0:
        raise ValueError(f"非法矩形尺寸: {w}x{h}")
    bind()
    dw = max(1, int(round(w * scale)))
    dh = max(1, int(round(h * scale)))
    start = time.perf_counter()
    hdc_screen = user32.GetDC(None)
    hdc_mem, hbmp, old = _new_bitmap(hdc_screen, dw, dh)
    gdi32.SetStretchBltMode(hdc_mem, 0x43)  # COLORONCOLOR：彩色降采样不用黑白抖动
    flags = SRCCOPY | (CAPTUREBLT if captureblt else 0)
    try:
        ok = gdi32.StretchBlt(hdc_mem, 0, 0, dw, dh, hdc_screen, x, y, w, h, flags)
        if not ok:
            raise OSError("StretchBlt 失败（可能是受保护内容或远程桌面）")
        data = _read_pixels(hdc_mem, hbmp, dw, dh)
    finally:
        _cleanup(hdc_screen, None, hdc_mem, hbmp, old)
    return Frame(data, dw, dh, (x, y, x + w, y + h), (time.perf_counter() - start) * 1000.0)


# --------------------------------------------------------------------------- 自污染屏蔽

def mask_regions(frame: Frame, rects, fill: tuple[int, int, int] | None = None) -> Frame:
    """把给定的**屏幕矩形**涂成纸面色，返回新帧（不改原帧）。

    为什么需要：允许被截图/录屏时（远程桌面、串流观看），我们自己画上去的标注
    也会出现在采集结果里；下一轮 OCR 就会把这些红字当成"新的合同条款"，
    于是不断冒出错位的新标注——屏幕上看起来就是「标注自己在乱跳」。
    所以在送进"变化检测 + OCR"之前，先把我们画过的区域抹平。
    """
    if not rects:
        return frame
    fx0, fy0, fx1, fy1 = frame.rect
    if fill is None:
        step = max(6, min(frame.width, frame.height) // 60)
        fill = frame.sample_region_median(0, 0, frame.width, frame.height, step=step)
    b, g, r = fill
    buf = bytearray(frame.data)
    stride = frame.width * 4
    for rx0, ry0, rx1, ry1 in rects:
        # 2026-11-13 凌晨修：框坐标经 HF 跟踪 EMA 后会变 float，bytes*float / range(float)
        # 直接 TypeError（_cycle 每 400ms 崩一次、遥测静默死亡——滚动之后必现）。
        x0 = int(max(0, min(frame.width, rx0 - fx0)))
        x1 = int(max(0, min(frame.width, rx1 - fx0)))
        y0 = int(max(0, min(frame.height, ry0 - fy0)))
        y1 = int(max(0, min(frame.height, ry1 - fy0)))
        if x1 <= x0 or y1 <= y0:
            continue
        row = bytes((b, g, r, 255)) * (x1 - x0)
        for y in range(y0, y1):
            i = y * stride + x0 * 4
            buf[i:i + len(row)] = row
    return Frame(bytes(buf), frame.width, frame.height, frame.rect, frame.elapsed_ms)


def capture_window(hwnd: int, client_only: bool = False, full_content: bool = True) -> Frame:
    """用 PrintWindow 采集窗口（可采被遮挡窗口）；坐标系为窗口/客户区自身坐标。

    注意：返回帧的 rect 是"窗口客户区在屏幕上的位置"，便于后续与 UIA 屏幕坐标对齐。
    """
    bind()
    origin, csize = winapi.client_rect_screen(hwnd)
    l, t, r, b = winapi.frame_bounds(hwnd)
    if client_only:
        x0, y0, w, h = origin[0], origin[1], csize[0], csize[1]
    else:
        x0, y0, w, h = l, t, r - l, b - t
    if w <= 0 or h <= 0:
        raise ValueError(f"窗口尺寸非法: {w}x{h}")

    start = time.perf_counter()
    hdc_window = user32.GetWindowDC(wt.HWND(hwnd))
    hdc_mem, hbmp, old = _new_bitmap(hdc_window, w, h)
    try:
        flags = PW_RENDERFULLCONTENT if full_content else 0
        if client_only:
            flags |= PW_CLIENTONLY
        ok = user32.PrintWindow(wt.HWND(hwnd), hdc_mem, flags)
        if not ok:
            raise OSError("PrintWindow 失败")
        data = _read_pixels(hdc_mem, hbmp, w, h)
    finally:
        _cleanup(hdc_window, wt.HWND(hwnd), hdc_mem, hbmp, old)
    return Frame(data, w, h, (x0, y0, x0 + w, y0 + h), (time.perf_counter() - start) * 1000.0)


# --------------------------------------------------------------------------- 指纹

def region_signature(bgra: bytes, width: int, height: int, cols: int = 32, rows: int = 18) -> bytes:
    """把一帧降采样成 cols×rows 的灰度均值指纹（用于变化检测，不做像素级比较）。

    2026-11-12 晚：numpy 向量化。原实现每格纯 Python 采 4 点，64×36 网格要 3-6ms；
    现改为整格均值（reshape+mean，~0.5ms）。算法从「4 点采样」变为「全格均值」，
    指纹更平滑、距离绝对值略小——阈值在 exp81 里实测校准。
    """
    if width <= 0 or height <= 0 or not bgra:
        return b""
    arr = _np.frombuffer(bgra, dtype=_np.uint8).reshape(height, width, 4)
    # BGRA -> 近似亮度（权重 29/150/77，>>8）；int32 防溢出
    lum = ((_np.asarray(arr[:, :, 0], dtype=_np.int32) * 29
            + _np.asarray(arr[:, :, 1], dtype=_np.int32) * 150
            + _np.asarray(arr[:, :, 2], dtype=_np.int32) * 77) >> 8)
    bh = height // rows
    bw = width // cols
    if bh < 1 or bw < 1:
        return b""
    trimmed = lum[: bh * rows, : bw * cols]
    sig = trimmed.reshape(rows, bh, cols, bw).mean(axis=(1, 3))
    return _np.clip(sig, 0, 255).astype(_np.uint8).tobytes()


def signature_distance(a: bytes, b: bytes) -> float:
    """归一化平均绝对差（0 = 完全相同，1 = 差异极大）。numpy 版。"""
    if not a or not b or len(a) != len(b):
        return 1.0
    da = _np.frombuffer(a, dtype=_np.uint8).astype(_np.int16)
    db = _np.frombuffer(b, dtype=_np.uint8).astype(_np.int16)
    return float(_np.abs(da - db).mean() / 255.0)
