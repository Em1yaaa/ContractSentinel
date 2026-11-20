"""锚点：把"文档里的风险"钉在屏幕像素上，并在滚动时重投影。

要解决的问题（真机可见）：
  1. 你在 WPS 里滚动，框却停在旧位置 —— 因为它只在"分析完成"那一刻算过坐标；
  2. 每次重新分析后，展开的卡片会塌回去、接受/拒绝状态丢失。

做法：
  * 用**行均值亮度剖面**做帧间互相关，估计整体竖直位移（滚动量），把已有锚点整体平移；
    相关峰不够强（换页/切文档/大幅跳转）时把锚点标为 `stale`，**宁可不画，也不画错位置**。
  * 按 `hit_id` / 文本指纹把新分析的结论与旧锚点对上，**保留展开与决策状态**。

为什么不用像素模板匹配：WPS 不提供文本坐标（`probe_uia` 实测），逐条模板匹配在 4K 下
成本高于重新分析；剖面互相关是"够准且便宜"的折中。逐条精配留给后续里程碑。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .capture import Frame, mask_regions

PROFILE_COLS = 64
PROFILE_ROWS = 128   # 2026-11-11 加密：4K 下每行 ~17px（原 48 行=45px），位移量化更细，配合逐条精配
STALE_SCORE = 0.55
# 只有**很强**的相关峰才认为真的滚动了。介于 STALE 与这个值之间属于"说不准"：
# 既不算滚动（宁可不挪，也不挪错），也不标 stale（内容其实还在）。
SCROLL_SCORE = 0.80
SCROLL_MIN_PX = 5.0        # 小于这个像素的位移一律当噪声（行距 19px，5px 已在噪声级别）


def frame_profile(frame: Frame, cols: int = PROFILE_COLS, rows: int = PROFILE_ROWS) -> np.ndarray:
    """把 BGRA 帧降采样成灰度剖面（rows×cols，float32，0–255）。"""
    if frame.width <= 0 or frame.height <= 0:
        return np.zeros((rows, cols), dtype=np.float32)
    arr = np.frombuffer(frame.data, dtype=np.uint8)
    try:
        arr = arr.reshape((frame.height, frame.width, 4))
    except ValueError:
        return np.zeros((rows, cols), dtype=np.float32)
    gray = arr[:, :, :3].astype(np.float32) @ np.array([0.114, 0.587, 0.299], dtype=np.float32)
    ys = np.linspace(0, frame.height, rows + 1).astype(int)
    xs = np.linspace(0, frame.width, cols + 1).astype(int)
    out = np.zeros((rows, cols), dtype=np.float32)
    for r in range(rows):
        y0, y1 = ys[r], max(ys[r] + 1, ys[r + 1])
        for c in range(cols):
            x0, x1 = xs[c], max(xs[c] + 1, xs[c + 1])
            out[r, c] = gray[y0:y1, x0:x1].mean()
    return out


def _estimate_shift_1d(prev_vec: np.ndarray, new_vec: np.ndarray, max_steps: int) -> tuple[float, float]:
    """一维剖面互相关：返回 (位移步数, 分数)。**正数 = 内容沿该轴正方向移动**。

    约定：`new[shift:] == prev[:-shift]` ⇒ 内容相对上一帧正移了 shift 步，
    因此锚点矩形也要跟着正移同样的步数。

    2026-11-12 延迟优化：原实现是 2*max_steps+1 次 Python 循环（max_steps=96 时 ~193 次，
    每次含 numpy 切片+内积，实测 20-30ms）——它是高频跟随 16ms 节拍的主要瓶颈（tick 平均
    27ms → 名义 60fps 实际 ~32fps，用户感知"不跟手"）。现改为 FFT 线性互相关 + 前缀和
    范数，全部向量化（~0.5ms），峰值/分数语义与旧实现一致（含亚步长抛物线精化）。
    """
    if prev_vec.size == 0 or new_vec.size == 0 or prev_vec.shape != new_vec.shape:
        return 0.0, 0.0
    n = prev_vec.shape[0]
    a_full = prev_vec.astype(np.float64) - prev_vec.mean()
    b_full = new_vec.astype(np.float64) - new_vec.mean()
    # 这一轴完全没有结构（纯色/纯横带）：它提供不了任何位移信息，
    # 返回"0 位移 + 满分"——不能因此判成"对不上"，否则整轴判定会被拖垮。
    if float(np.abs(a_full).max()) < 1e-6 or float(np.abs(b_full).max()) < 1e-6:
        return 0.0, 1.0
    denom_a = float(np.sqrt((a_full * a_full).sum())) or 1.0

    # 线性互相关 R[k] = Σ_j a[j]·b[j-k]（零填充到 N≥2n-1 保证无环卷绕）。
    # 需要的量 num(s) = Σ_j a[j]·b[j+s] = R[(-s) mod N]：
    #   s ≥ 0 → R[N-s]（s=0 时 R[0]）；s < 0 → R[-s]。
    N = 1
    while N < 2 * n - 1:
        N <<= 1
    fa = np.fft.rfft(a_full, N)
    fb = np.fft.rfft(b_full, N)
    R = np.fft.irfft(fa * np.conj(fb), N)

    # b 的平方前缀和 → 任意重叠片段的范数 O(1)：
    #   s ≥ 0：片段 b[s:n]（长 n-s）；s < 0：片段 b[0:n+s]（长 n+s）。
    cs = np.concatenate(([0.0], np.cumsum(b_full * b_full)))

    def _num_norm(s: int) -> tuple[float, float]:
        # 防护：|s| ≥ n 时无重叠（max_steps > n 的病态组合，生产路径 n=256>96 不会触发）
        if s >= n or s <= -n:
            return 0.0, 0.0
        if s >= 0:
            num = R[0] if s == 0 else R[N - s]
            norm2 = float(cs[n] - cs[s])
        else:
            num = float(R[-s])
            norm2 = float(cs[n + s] - cs[0])
        return float(num), norm2

    min_len = max(6, n // 4)
    best_shift, best_score = 0.0, -1.0
    for shift in range(-max_steps, max_steps + 1):
        if n - abs(shift) < min_len:
            continue
        num, norm2 = _num_norm(shift)
        if norm2 <= 0.0:
            continue
        score = num / (denom_a * float(np.sqrt(norm2)))
        if score > best_score:
            best_shift, best_score = float(shift), score
    # 亚步长精化：对峰值 (s-1, s, s+1) 做抛物线插值，把整步量化误差降到 ~0.1 步。
    # 高频跟随（~2px/行）靠它消除累积漂移——否则低频校正时会一次性弹回十几像素（肉眼可见的"回跳"）。
    if best_score > 0.0 and -max_steps < best_shift < max_steps:
        s = int(best_shift)
        def _score_at(sh: int) -> float | None:
            if n - abs(sh) < min_len:
                return None
            num, norm2 = _num_norm(sh)
            if norm2 <= 0.0:
                return None
            return num / (denom_a * float(np.sqrt(norm2)))
        sm1, s0, sp1 = _score_at(s - 1), _score_at(s), _score_at(s + 1)
        if sm1 is not None and s0 is not None and sp1 is not None:
            denom_p = sm1 - 2.0 * s0 + sp1
            if abs(denom_p) > 1e-9:
                delta = 0.5 * (sm1 - sp1) / denom_p
                if abs(delta) <= 0.5:
                    best_shift = float(s) + delta
    return best_shift, max(0.0, best_score)


def _estimate_shift_1d_loop(prev_vec: np.ndarray, new_vec: np.ndarray, max_steps: int) -> tuple[float, float]:
    """旧版纯 Python 循环实现（2026-11-12 保留作对照基准；生产路径用 FFT 版 _estimate_shift_1d）。"""
    if prev_vec.size == 0 or new_vec.size == 0 or prev_vec.shape != new_vec.shape:
        return 0.0, 0.0
    n = prev_vec.shape[0]
    a_full = prev_vec - prev_vec.mean()
    b_full = new_vec - new_vec.mean()
    if float(np.abs(a_full).max()) < 1e-6 or float(np.abs(b_full).max()) < 1e-6:
        return 0.0, 1.0
    denom_a = float(np.sqrt((a_full**2).sum())) or 1.0
    best_shift, best_score = 0.0, -1.0
    for shift in range(-max_steps, max_steps + 1):
        if abs(shift) >= n:
            continue
        if shift >= 0:
            a = a_full[: n - shift]
            b = b_full[shift:]
        else:
            a = a_full[-shift:]
            b = b_full[: n + shift]
        if len(a) < max(6, n // 4):
            continue
        denom = denom_a * (float(np.sqrt((b**2).sum())) or 1.0)
        score = float((a * b).sum() / denom)
        if score > best_score:
            best_shift, best_score = float(shift), score
    if best_score > 0.0 and -max_steps < best_shift < max_steps:
        s = int(best_shift)
        def _score_at(sh: int) -> float | None:
            if sh >= 0:
                a2 = a_full[: n - sh]
                b2 = b_full[sh:]
            else:
                a2 = a_full[-sh:]
                b2 = b_full[: n + sh]
            if len(a2) < max(6, n // 4):
                return None
            den2 = denom_a * (float(np.sqrt((b2**2).sum())) or 1.0)
            return float((a2 * b2).sum() / den2)
        sm1, s0, sp1 = _score_at(s - 1), _score_at(s), _score_at(s + 1)
        if sm1 is not None and s0 is not None and sp1 is not None:
            denom_p = sm1 - 2.0 * s0 + sp1
            if abs(denom_p) > 1e-9:
                delta = 0.5 * (sm1 - sp1) / denom_p
                if abs(delta) <= 0.5:
                    best_shift = float(s) + delta
    return best_shift, max(0.0, best_score)


def profile_step_px(frame_height: int, frame_width: int, rows: int = PROFILE_ROWS,
                    cols: int = PROFILE_COLS) -> tuple[float, float]:
    """一个剖面行/列各代表多少屏幕像素（用于把互相关结果换算成像素位移）。"""
    return (max(1, frame_height) / max(1, rows), max(1, frame_width) / max(1, cols))


def estimate_vertical_shift(prev: np.ndarray, new: np.ndarray, max_rows: int = 28) -> tuple[float, float]:
    """估计**竖直**位移（单位：剖面行）。返回 (dy_rows, score)。

    约定：**内容下移（相当于向上滚动）→ dy_rows 为正**，因为锚点矩形要跟着往下挪。
    """
    return _estimate_shift_1d(prev.mean(axis=1), new.mean(axis=1), max_rows)


def estimate_horizontal_shift(prev: np.ndarray, new: np.ndarray, max_cols: int = 28) -> tuple[float, float]:
    """估计**水平**位移（单位：剖面列）。返回 (dx_cols, score)。

    为什么需要它：左右滚动（缩放后页面比窗口宽时很常见）在"行均值剖面"里**完全看不出来**
    ——行均值对水平位移不敏感，于是纵向估计会给出"位移 0、分数接近 1"，框就永远停在旧的
    横向位置上（用户看到的就是"左右滚动定位还是不准"）。所以必须另外用**列均值剖面**估一次。
    """
    return _estimate_shift_1d(prev.mean(axis=0), new.mean(axis=0), max_cols)


def to_gray(frame: "Frame") -> np.ndarray:
    """BGRA 帧 → 灰度 (H, W) uint8。"""
    if frame.width <= 0 or frame.height <= 0:
        return np.zeros((max(1, frame.height), max(1, frame.width)), dtype=np.uint8)
    arr = np.frombuffer(frame.data, dtype=np.uint8)
    try:
        arr = arr.reshape((frame.height, frame.width, 4))
    except ValueError:
        return np.zeros((frame.height, frame.width), dtype=np.uint8)
    b = arr[:, :, 0].astype(np.int32)
    g = arr[:, :, 1].astype(np.int32)
    r = arr[:, :, 2].astype(np.int32)
    return ((r * 299 + g * 587 + b * 114) // 1000).astype(np.uint8)


def downsample2(gray: np.ndarray) -> np.ndarray:
    """2×2 均值降采样（保持整数尺寸）。"""
    h, w = gray.shape
    nh, nw = h // 2, w // 2
    if nh == 0 or nw == 0:
        return gray
    return gray[:nh * 2, :nw * 2].reshape(nh, 2, nw, 2).mean(axis=(1, 3)).astype(np.uint8)


def local_ncc_match(fg_ds: np.ndarray, tp_ds: np.ndarray,
                    cx: float, cy: float, margin: int = 24) -> tuple[int, int, float]:
    """在 (cx, cy) 周围 ±margin 的窗口里，用归一化互相关找 template 的最佳匹配。

    fg_ds/tp_ds 都已 2× 降采样；cx/cy/margin 用原分辨率。
    返回 (匹配区左上角 x, y, 分数 0~1)，原分辨率。窗口很小（全局位移已给近似位置），逐点 NCC 够快。
    """
    if tp_ds is None or tp_ds.size == 0:
        return int(round(cx)), int(round(cy)), 0.0
    fg = fg_ds
    tp = tp_ds
    th, tw = tp.shape
    fh, fw = fg.shape
    if th == 0 or tw == 0 or fh < th or fw < tw:
        return int(round(cx)), int(round(cy)), 0.0
    # 预测的左上角（原分辨率 → 降采样分辨率）
    px0 = int(round(cx - tw * 2 / 2)) // 2
    py0 = int(round(cy - th * 2 / 2)) // 2
    m = max(4, margin // 2)
    x0 = max(0, px0 - m)
    y0 = max(0, py0 - m)
    x1 = min(fw - tw, px0 + m)
    y1 = min(fh - th, py0 + m)
    if x1 < x0 or y1 < y0:
        return px0 * 2, py0 * 2, 0.0
    t = tp.astype(np.float32)
    t_mean = float(t.mean())
    t_norm = t - t_mean
    t_denom = float(np.sqrt((t_norm ** 2).sum()))
    if t_denom < 1e-6:
        return px0 * 2, py0 * 2, 0.0
    best_score = -1.0
    best_x, best_y = px0, py0
    for dy in range(y0, y1 + 1):
        row = fg[dy:dy + th]
        for dx in range(x0, x1 + 1):
            # 2026-11-12 验收修复：row 是 (th, fw) 二维块，模板窗口要切**第二轴（列）**。
            # 旧写法 row[dx:dx+tw] 切的是第一轴（行）：当 tw≥th 时整块原样返回（宽=帧宽），
            # 帧宽≠模板宽时（宽 ROI 场景）NCC 广播崩溃 (14,370) vs (14,800)；
            # 帧宽恰等于模板宽时“碰巧”能跑（dx 恒 0，退化成 1D 垂直搜索）——所以平时没炸。
            patch = row[:, dx:dx + tw].astype(np.float32)
            p_mean = float(patch.mean())
            p_norm = patch - p_mean
            p_denom = float(np.sqrt((p_norm ** 2).sum()))
            if p_denom < 1e-6:
                continue
            score = float((t_norm * p_norm).sum() / (t_denom * p_denom))
            if score > best_score:
                best_score = score
                best_x, best_y = dx, dy
    return best_x * 2, best_y * 2, max(0.0, best_score)


def ncc_two_stage(fg_ds: np.ndarray, tp_ds: np.ndarray,
                  cx: float, cy: float,
                  margin: int = 150, coarse_step: int = 8,
                  fine_margin: int = 12, fine_step: int = 2,
                  threshold: float = 0.72) -> tuple[int, int, float]:
    """两级模板搜索（2026-11-15 v33）：粗搜（±margin、步长 coarse_step）→ 细搜（±fine_margin、步长 fine_step）。

    用于「全局平移说不清」时的逐框重定位：滚动/重排/拖动残量让单条文字行离开原位
    几十到几百 px，local_ncc_match 的 ±32px 窗抓不住；这里用更大窗口把每条钉回自己的行。
    fg_ds/tp_ds 均已 2× 降采样；cx/cy 用原分辨率（预测中心）；返回 (左上角 x, y, 分数)，原分辨率。
    分数 < threshold 表示模板没找到（内容换了/编辑了）→ 调用方保持原位等 OCR。
    向量化实现：每行搜索位置一次矩阵运算，12 条锚点全量 < 0.5s。
    """
    if tp_ds is None or tp_ds.size == 0:
        return int(round(cx)), int(round(cy)), 0.0
    th, tw = tp_ds.shape
    fh, fw = fg_ds.shape
    if th == 0 or tw == 0 or fh < th or fw < tw:
        return int(round(cx)), int(round(cy)), 0.0
    t = tp_ds.astype(np.float32)
    t_mean = float(t.mean())
    t_norm = t - t_mean
    t_denom = float(np.sqrt((t_norm ** 2).sum()))
    if t_denom < 1e-6:
        return int(round(cx)), int(round(cy)), 0.0

    def _search(cx_: float, cy_: float, x0: int, y0: int, step: int) -> tuple[int, int, float]:
        # 预测左上角（原分辨率中心 → 降采样坐标）
        px0 = max(0, min(fw - tw, int(round(cx_ - tw)) // 2))
        py0 = max(0, min(fh - th, int(round(cy_ - th)) // 2))
        xs = list(range(max(0, px0 - x0), min(fw - tw, px0 + x0) + 1, max(1, step // 2)))
        ys = list(range(max(0, py0 - y0), min(fh - th, py0 + y0) + 1, max(1, step // 2)))
        if not xs or not ys:
            return px0, py0, -1.0
        best_score = -1.0
        best_x, best_y = px0, py0
        n = len(xs)
        step_ds = max(1, step // 2)
        for y in ys:
            block = fg_ds[y:y + th]                      # (th, fw)
            base = block[:, xs[0]:xs[-1] + tw]           # (th, span)
            sl = np.lib.stride_tricks.as_strided(
                base, shape=(th, n, tw),
                strides=(base.strides[0], step_ds * base.strides[1], base.strides[1]))  # (th, nx, tw) 零拷贝
            pm = sl - sl.mean(axis=2, keepdims=True)
            pden = np.sqrt((pm ** 2).sum(axis=(0, 2)))   # (nx,)
            num = (t_norm[:, None, :] * pm).sum(axis=(0, 2))   # (nx,)
            with np.errstate(divide="ignore", invalid="ignore"):
                scores = np.where(pden > 1e-6, num / (t_denom * np.maximum(pden, 1e-6)), -1.0)
            i = int(np.argmax(scores))
            s = float(scores[i])
            if s > best_score:
                best_score = s
                best_x, best_y = xs[i], y
        return best_x, best_y, max(0.0, best_score)

    bx, by, bs = _search(cx, cy, margin, margin, coarse_step)
    if bs < threshold:
        return bx * 2, by * 2, bs
    # 细搜：以粗搜结果为新的预测中心
    fcx = bx * 2 + tw          # 粗搜匹配中心的原分辨率坐标
    fcy = by * 2 + th
    fx, fy, fs = _search(fcx, fcy, fine_margin, fine_margin, fine_step)
    if fs > bs:
        bx, by, bs = fx, fy, fs
    return bx * 2, by * 2, max(0.0, bs)


@dataclass
class Anchor:
    hit_id: str
    rect: tuple[int, int, int, int]
    text_hash: str = ""
    state: str = "active"          # active | reprojected | stale
    score: float = 1.0
    shifts: int = 0
    template: "np.ndarray | None" = None   # 该条原文的灰度模板（逐条精配用）

    def to_dict(self) -> dict:
        return {"hit_id": self.hit_id, "rect": list(self.rect), "state": self.state,
                "score": round(self.score, 3), "shifts": self.shifts}


class AnchorTracker:
    """维护"命中 → 屏幕位置"的锚点，并在两次分析之间做重投影。

    两种位移都要处理（缺一不可）：
      * **窗口位移**：用户拖动/缩放窗口 —— 锚点整体平移同一个 (dx, dy)；
      * **内容滚动**：窗口没动但内容滚了 —— 用行均值剖面互相关估计竖直位移。
    相关峰不足（换页/切文档/大幅跳转）时把锚点标为 `stale`，**宁可不画，也不画错位置**。
    """

    def __init__(self, max_shift_rows: int = 28, stale_score: float = STALE_SCORE,
                 max_shift_cols: int = 28):
        self.max_shift_rows = max_shift_rows
        self.max_shift_cols = max_shift_cols
        self.stale_score = stale_score
        self.anchors: dict[str, Anchor] = {}
        self._profile: np.ndarray | None = None
        self._frame_height: int = 0
        self._frame_width: int = 0
        self._roi_origin: tuple[int, int] = (0, 0)
        self._window_origin: tuple[int, int] = (0, 0)
        self._hwnd: int = 0
        self._ui_state: dict[str, dict] = {}       # hit_id -> {expanded, decision}
        self.last_shift_px: float = 0.0            # 帧内内容纵向滚动位移
        self.last_shift_x_px: float = 0.0          # 帧内内容横向滚动位移
        self.last_origin_delta: tuple[int, int] = (0, 0)   # ROI 原点位移
        self.last_window_delta: tuple[int, int] = (0, 0)   # 客户区原点位移
        self.last_mode: str = "idle"              # idle | window | roi-retarget | scroll | uncertain | stale
        self.last_score: float = 1.0

    # ------------------------------------------------------------------ 记录
    def prepare_reanchor(self, hits, frame: Frame, roi_origin: tuple[int, int] = (0, 0),
                         window_origin: tuple[int, int] = (0, 0), hwnd: int = 0) -> dict:
        """2026-11-12 延迟重构：重锚的**重活**（整帧灰度 + 逐条模板 + 全帧剖面）。

        放在锁外调用（~40-70ms）；结果传给 commit_reanchor（轻，锁内安全）。
        原来这些都在 set_hits 里，被 demo 的重锚锁包住后，HF 线程/Qt snapshot 要等锁。
        """
        gray = to_gray(frame)
        entries = {}
        for h in hits:
            sx0, sy0, sx1, sy1 = h.rect          # 屏幕坐标
            fx0 = max(0, sx0 - roi_origin[0])
            fy0 = max(0, sy0 - roi_origin[1])
            fx1 = min(frame.width, sx1 - roi_origin[0])
            fy1 = min(frame.height, sy1 - roi_origin[1])
            template = None
            if fx1 - fx0 >= 8 and fy1 - fy0 >= 8:
                template = gray[fy0:fy1, fx0:fx1].copy()
            entries[h.hit_id] = Anchor(
                hit_id=h.hit_id,
                rect=tuple(h.rect),
                text_hash=str(getattr(h, "evidence", ""))[:60],
                state="active",
                score=1.0,
                template=template,
            )
        return {
            "entries": entries,
            "profile": frame_profile(frame),
            "frame_height": frame.height,
            "frame_width": frame.width,
            "roi_origin": roi_origin,
            "window_origin": window_origin,
            "hwnd": hwnd,
        }

    def commit_reanchor(self, data: dict) -> None:
        """2026-11-12 延迟重构：提交预计算好的重锚结果（轻，锁内安全）。"""
        self.anchors = data["entries"]
        self._profile = data["profile"]
        self._frame_height = data["frame_height"]
        self._frame_width = data["frame_width"]
        self._roi_origin = data["roi_origin"]
        self._window_origin = data["window_origin"]
        self._hwnd = data["hwnd"]
        self.last_shift_px = 0.0
        self.last_shift_x_px = 0.0
        self.last_origin_delta = (0, 0)
        self.last_window_delta = (0, 0)
        self.last_score = 1.0

    def set_hits(self, hits, frame: Frame, roi_origin: tuple[int, int] = (0, 0),
                 window_origin: tuple[int, int] = (0, 0), hwnd: int = 0) -> None:
        """用一次分析的结果重建锚点（保留同 hit 的 UI 状态）。

        `roi_origin` 是**采集区域的屏幕原点**（锚点坐标 = ROI 原点 + 帧内局部坐标）；
        `window_origin` 是**窗口客户区原点**，用于大幅拖动窗口时的刚性平移兜底。
        2026-11-12：内部改为 prepare+commit（高频路径可拆开用，重活不进锁）。
        """
        self.commit_reanchor(self.prepare_reanchor(hits, frame, roi_origin, window_origin, hwnd))

    def clear(self) -> None:
        self.anchors = {}
        self._profile = None
        self._hwnd = 0

    def shift_window(self, window_origin: tuple[int, int]) -> tuple[int, int]:
        """高频窗口位移跟随：只按窗口客户区原点的 delta 刚性平移所有锚点（不抓帧、不做 NCC）。

        用于窗口被拖动时的实时跟踪：每 ~30-50ms 调一次，把框跟着窗口走。
        与 reproject 的区别：reproject 还要做 NCC 滚动检测 + 逐条模板精配（贵），
        这里只做刚性平移（便宜），所以可以高频跑，让拖动窗口时框丝滑跟上。

        会同步更新 self._window_origin，这样随后 reproject 算出的窗口 delta≈0，
        自然落到 NCC 滚动分支，不会二次平移。返回 (dx, dy) 本次平移量。
        """
        if not self.anchors:
            return (0, 0)
        dx = int(window_origin[0] - self._window_origin[0])
        dy = int(window_origin[1] - self._window_origin[1])
        self._window_origin = window_origin
        if dx == 0 and dy == 0:
            return (0, 0)
        for anchor in self.anchors.values():
            x0, y0, x1, y1 = anchor.rect
            anchor.rect = (
                int(round(x0 + dx)),
                int(round(y0 + dy)),
                int(round(x1 + dx)),
                int(round(y1 + dy)),
            )
            anchor.state = "reprojected"
            anchor.shifts += 1
        self.last_window_delta = (dx, dy)
        self.last_mode = "window"
        return (dx, dy)

    def remember_ui_state(self, hits) -> None:
        for h in hits:
            self._ui_state[h.hit_id] = {
                "expanded": bool(getattr(h, "expanded", False)),
                "decision": getattr(h, "decision", None),
            }

    def restore_ui_state(self, hits) -> int:
        restored = 0
        for h in hits:
            state = self._ui_state.get(h.hit_id)
            if not state:
                continue
            if hasattr(h, "expanded"):
                h.expanded = state["expanded"]
            if hasattr(h, "decision"):
                h.decision = state["decision"]
            restored += 1
        return restored

    # ------------------------------------------------------------------ 重投影
    def reproject(
        self,
        frame: Frame,
        roi_origin: tuple[int, int] | None = None,
        window_origin: tuple[int, int] | None = None,
        hwnd: int | None = None,
        exclude_rects=None,
        pre_shift: tuple[float, float] | None = None,
    ) -> tuple[float, float]:
        """决定锚点这一轮该怎么移动。返回 (内容纵向位移 px, score)。

        **关键区分**（之前搞错过，导致"窗口一移动框就对不上"）：
          * `window_origin`（窗口客户区原点）变了 → 文字确实跟着窗口动了 → 按窗口位移平移；
          * 只有 `roi_origin`（采集区域原点）变了 → 那只是**观测窗**在动（鼠标换了阅读位置），
            文字根本没动 → **锚点一动不动**；
          * 两者都没动 → 才轮到"内容是否滚动"，此时用行均值剖面互相关判断；
            相关性不足（换页/切文档）→ 标记 `stale`，宁可不画也不画错位置。

        `exclude_rects`：我们自己画在屏幕上的框/卡片。**必须把它们从剖面里抹掉**，
        否则"框出现/卡片弹出"本身就会让剖面相关出一个假峰——实测就是这样把 7 个框
        一次性整体挪了 188px（用户看到的就是"定位又出问题了"）。
        """
        if self._profile is None or not self.anchors:
            return 0.0, 1.0

        if hwnd is not None and self._hwnd and hwnd != self._hwnd:
            self.clear()
            return 0.0, 0.0

        dx_roi = dy_roi = 0
        if roi_origin is not None:
            dx_roi = int(roi_origin[0] - self._roi_origin[0])
            dy_roi = int(roi_origin[1] - self._roi_origin[1])
        dx_win = dy_win = 0
        if window_origin is not None:
            dx_win = int(window_origin[0] - self._window_origin[0])
            dy_win = int(window_origin[1] - self._window_origin[1])

        probe = mask_regions(frame, exclude_rects) if exclude_rects else frame
        new_profile = frame_profile(probe)
        dy_rows, score_y = estimate_vertical_shift(self._profile, new_profile, self.max_shift_rows)
        dx_cols, score_x = estimate_horizontal_shift(self._profile, new_profile, self.max_shift_cols)
        row_px = (self._frame_height or frame.height) / self._profile.shape[0]
        col_px = (self._frame_width or frame.width) / self._profile.shape[1]
        dy_content = dy_rows * row_px
        dx_content = dx_cols * col_px
        # 高频跟随（_track_scroll）自上次全量分析以来**已经平移**掉的位移（像素）：
        # 剖面互相关量的是"距上次分析的总位移"，必须减去已平移部分，否则低频会二次平移
        # （框先跳出去再被逐条精配弹回来 = 用户看到的"一卡一卡"）。
        pre_dx, pre_dy = (pre_shift or (0.0, 0.0))
        eff_dx = dx_content - pre_dx
        eff_dy = dy_content - pre_dy
        score = min(score_y, score_x)          # 两个方向都要对得上，才算"看得懂这次位移"

        self.last_shift_px = dy_content
        self.last_shift_x_px = dx_content
        self.last_origin_delta = (dx_roi, dy_roi)
        self.last_window_delta = (dx_win, dy_win)
        self.last_score = score
        self.last_mode = "idle"

        window_moved = abs(dx_win) + abs(dy_win) >= 2
        roi_moved = abs(dx_roi) + abs(dy_roi) >= 2

        if window_moved:
            # 文字跟着窗口走；拖动过程中列会错位，相关性不可信，因此只看窗口位移
            total_dx, total_dy = dx_win, dy_win
            self.last_mode = "window"
            score = max(score, 0.5)
            self.last_score = score
        elif roi_moved:
            # 只是观测窗换了位置（鼠标移到别处阅读），文字没动
            total_dx, total_dy = 0, 0
            self.last_mode = "roi-retarget"
        elif (score_y >= SCROLL_SCORE and score_x >= SCROLL_SCORE
              and (abs(eff_dy) >= SCROLL_MIN_PX or abs(eff_dx) >= SCROLL_MIN_PX)):
            # 上下滚、左右滚都走这里（横向用列均值剖面单独估）；只补高频没跟完的剩余量
            total_dx, total_dy = eff_dx, eff_dy
            self.last_mode = "scroll"
        elif score >= self.stale_score:
            # 相关峰不够强（说不准）→ 保持原位；下一轮重新分析会给准确位置
            total_dx, total_dy = 0, 0
            self.last_mode = "uncertain"
        else:
            # 2026-11-12 晚（用户实测反馈）：快速滚动时相关性跌破 stale 阈值 → 所有锚点
            # 冻结在旧位置，直到强制重锚落地（1-5 秒空白期）——用户看到的就是"滚动过程
            # 中框错位"。改进：score 还在 0.3 以上时，位移估计虽不精确但方向大概率对，
            # 按它粗移（框跟着文字大致走，重锚后精修）；score < 0.3 才真冻结。
            if score >= 0.30 and (abs(dx_content) >= 4 or abs(dy_content) >= 4):
                for anchor in self.anchors.values():
                    x0, y0, x1, y1 = anchor.rect
                    anchor.rect = (
                        int(round(x0 + dx_content)),
                        int(round(y0 + dy_content)),
                        int(round(x1 + dx_content)),
                        int(round(y1 + dy_content)),
                    )
                    anchor.state = "stale"
                    anchor.score = score
                self.last_mode = "stale"
            else:
                for anchor in self.anchors.values():
                    anchor.state = "stale"
                    anchor.score = score
                self.last_mode = "stale"
            return dy_content, score

        for anchor in self.anchors.values():
            x0, y0, x1, y1 = anchor.rect
            anchor.rect = (
                int(round(x0 + total_dx)),
                int(round(y0 + total_dy)),
                int(round(x1 + total_dx)),
                int(round(y1 + total_dy)),
            )
            moved = abs(total_dx) + abs(total_dy) > 0.4
            anchor.state = "reprojected" if moved else "active"
            anchor.score = score
            anchor.shifts += 1 if moved else 0

        # 逐条精配：全局位移只是近似，用局部模板匹配把每条钉到像素级（实时跟踪）。
        # 2026-11-12 晚（用户实测反馈"拖动过程中错位"）：window 模式的 Δ 来自窗口原点
        # （winapi 精确值），根本不需要精配——而快速拖动时帧可能模糊/位移超预期，
        # 32px 搜索窗内的"相似行"（合同里"甲方有权…"反复出现）会被误配，把框拽到
        # 错误的行上，模板还被坏帧刷新，错误持续到重锚。→ window 模式跳过精配。
        if self.anchors and frame is not None and self.last_mode != "window":
            new_roi = roi_origin or self._roi_origin
            new_gray = to_gray(frame)
            new_gray_ds = downsample2(new_gray)
            moved_any = (abs(total_dx) + abs(total_dy)) >= 2 or (abs(dx_roi) + abs(dy_roi)) >= 2
            for anchor in self.anchors.values():
                if anchor.template is None:
                    continue
                x0, y0, x1, y1 = anchor.rect
                w = x1 - x0
                h = y1 - y0
                pcx = (x0 + x1) / 2.0 - new_roi[0]
                pcy = (y0 + y1) / 2.0 - new_roi[1]
                _matched = False
                if moved_any:
                    mx, my, mscore = local_ncc_match(new_gray_ds, downsample2(anchor.template),
                                                     pcx, pcy, margin=32)
                    # 2026-11-12 晚：门槛 0.55→0.70——快速滚动/拖动时模糊帧在 32px 窗内
                    # 的相似行经常给出 0.55-0.70 的假峰，框被拽偏；宁可用全局 Δ 的近似位
                    # 置（误差几个 px），等重锚精修。
                    if mscore >= 0.70:
                        anchor.rect = (mx + new_roi[0], my + new_roi[1],
                                       mx + new_roi[0] + w, my + new_roi[1] + h)
                        anchor.score = max(anchor.score, mscore)
                        anchor.state = "reprojected"
                        x0, y0, x1, y1 = anchor.rect
                        _matched = True
                # 刷新模板：2026-11-12 晚——只在"刚做了高置信精配"或"没移动"（画面稳定）
                # 时刷新。运动中的模糊帧刷进去，下一轮精配的模板就是坏的（错误自增强）。
                if not _matched and moved_any:
                    pass
                else:
                    fx0 = max(0, x0 - new_roi[0])
                    fy0 = max(0, y0 - new_roi[1])
                    fx1 = min(frame.width, x1 - new_roi[0])
                    fy1 = min(frame.height, y1 - new_roi[1])
                    if fx1 - fx0 >= 8 and fy1 - fy0 >= 8:
                        anchor.template = new_gray[fy0:fy1, fx0:fx1].copy()

        self._profile = new_profile
        self._frame_height = frame.height
        self._frame_width = frame.width
        self._roi_origin = roi_origin or self._roi_origin
        self._window_origin = window_origin or self._window_origin
        return dy_content, score

    def apply_to_hits(self, hits, drop_stale: bool = False) -> tuple[list, int]:
        """把锚点位置写回 Hit；返回 (可见 hits, 丢弃数)。

        `drop_stale=True` 时失效锚点不画（宁可不画也不画错位置）；
        默认 False —— 保持"只要内容还在就不消失"，失效时沿用最后一次位置。
        """
        visible, dropped = [], 0
        for h in hits:
            anchor = self.anchors.get(h.hit_id)
            if anchor is None:
                visible.append(h)
                continue
            if anchor.state == "stale":
                if drop_stale:
                    dropped += 1
                    continue
                visible.append(h)          # 沿用最后位置，不消失
                continue
            h.rect = anchor.rect
            visible.append(h)
        return visible, dropped

    def stats(self) -> dict:
        states: dict[str, int] = {}
        for anchor in self.anchors.values():
            states[anchor.state] = states.get(anchor.state, 0) + 1
        return {
            "anchors": len(self.anchors),
            "states": states,
            "last_shift_px": round(self.last_shift_px, 1),
            "last_shift_x_px": round(self.last_shift_x_px, 1),
            "last_origin_delta": list(self.last_origin_delta),
            "last_score": round(self.last_score, 3),
            "last_mode": self.last_mode,
            "roi_origin": list(self._roi_origin),
        }
