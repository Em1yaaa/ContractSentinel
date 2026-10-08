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
PROFILE_ROWS = 48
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
    """
    if prev_vec.size == 0 or new_vec.size == 0 or prev_vec.shape != new_vec.shape:
        return 0.0, 0.0
    n = prev_vec.shape[0]
    a_full = prev_vec - prev_vec.mean()
    b_full = new_vec - new_vec.mean()
    # 这一轴完全没有结构（纯色/纯横带）：它提供不了任何位移信息，
    # 返回"0 位移 + 满分"——不能因此判成"对不上"，否则整轴判定会被拖垮。
    # float32 均值会带来约 1e-5 的舍入差异，这不是可见的纹理结构。
    a_flat = float(np.abs(a_full).max()) < 1e-3
    b_flat = float(np.abs(b_full).max()) < 1e-3
    if a_flat and b_flat:
        return 0.0, 1.0
    if a_flat != b_flat:
        return 0.0, 0.0  # 正文结构消失或新出现，不能沿用旧锚点
    denom_a = float(np.sqrt((a_full**2).sum())) or 1.0
    best_shift, best_score = 0.0, -1.0
    for shift in range(-max_steps, max_steps + 1):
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


@dataclass
class Anchor:
    hit_id: str
    rect: tuple[int, int, int, int]
    text_hash: str = ""
    state: str = "active"          # active | reprojected | stale
    score: float = 1.0
    shifts: int = 0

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
    def set_hits(self, hits, frame: Frame, roi_origin: tuple[int, int] = (0, 0),
                 window_origin: tuple[int, int] = (0, 0), hwnd: int = 0) -> None:
        """用一次分析的结果重建锚点（保留同 hit 的 UI 状态）。

        `roi_origin` 是**采集区域的屏幕原点**（锚点坐标 = ROI 原点 + 帧内局部坐标）；
        `window_origin` 是**窗口客户区原点**，用于大幅拖动窗口时的刚性平移兜底。
        """
        self.anchors = {
            h.hit_id: Anchor(
                hit_id=h.hit_id,
                rect=tuple(h.rect),
                text_hash=str(getattr(h, "evidence", ""))[:60],
                state="active",
                score=1.0,
            )
            for h in hits
        }
        self._profile = frame_profile(frame)
        self._frame_height = frame.height
        self._frame_width = frame.width
        self._roi_origin = roi_origin
        self._window_origin = window_origin
        self._hwnd = hwnd
        self.last_shift_px = 0.0
        self.last_shift_x_px = 0.0
        self.last_origin_delta = (0, 0)
        self.last_window_delta = (0, 0)
        self.last_score = 1.0

    def clear(self) -> None:
        self.anchors = {}
        self._profile = None
        self._hwnd = 0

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
              and (abs(dy_content) >= SCROLL_MIN_PX or abs(dx_content) >= SCROLL_MIN_PX)):
            # 上下滚、左右滚都走这里（横向用列均值剖面单独估）
            total_dx, total_dy = dx_content, dy_content
            self.last_mode = "scroll"
        elif score >= self.stale_score:
            # 相关峰不够强（说不准）→ 保持原位；下一轮重新分析会给准确位置
            total_dx, total_dy = 0, 0
            self.last_mode = "uncertain"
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
