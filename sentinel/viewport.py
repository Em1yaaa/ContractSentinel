"""Fast viewport invalidation, independent of OCR/network latency.

Only the OCR worker mutates its analysis caches. The observer shares this small
locked generation counter; results from an earlier page can never become visible.
"""
from __future__ import annotations

import threading
import time
import copy
import hashlib
from collections import OrderedDict

import numpy as np


class ViewportGuard:
    def __init__(self, stable_s: float = 0.25):
        self.lock = threading.RLock()
        self.stable_s = stable_s
        self.epoch = 0
        self.identity = None
        self.rect = None
        self.signature = None
        self.excluded = None
        self.changed_at = 0.0
        self.reason = "等待合同页面"

    def _invalidate(self, reason: str, now: float) -> None:
        self.epoch += 1
        self.changed_at = now
        self.reason = reason

    def invalidate(self, reason: str = "页面移动，重新定位中", now=None) -> None:
        with self.lock:
            self._invalidate(reason, time.monotonic() if now is None else now)

    def deactivate(self, reason: str = "当前窗口未监控") -> None:
        with self.lock:
            if self.identity is not None:
                self._invalidate(reason, time.monotonic())
            self.identity = self.rect = self.signature = self.excluded = None
            self.reason = reason

    def observe(self, identity, rect, signature, excluded, now=None) -> bool:
        now = time.monotonic() if now is None else now
        sig = np.asarray(signature, dtype=np.int16)
        mask = np.asarray(excluded, dtype=bool)
        with self.lock:
            changed = identity != self.identity or rect != self.rect
            if not changed and self.signature is not None:
                valid = ~(mask | self.excluded)
                delta = np.abs(sig - self.signature)[valid]
                # Compare with the last accepted view, not only adjacent frames:
                # slow scrolling must also invalidate old coordinates.
                changed = bool(delta.size and
                               (delta.mean() >= 2.0 or (delta >= 12).mean() >= 0.06))
            if changed:
                doc_changed = identity != self.identity
                self._invalidate("切换合同，重新定位中" if doc_changed else
                                 "页面移动，重新定位中", now)
                self.signature, self.excluded = sig, mask
            elif self.signature is None:
                self.signature, self.excluded = sig, mask
            else:
                newly_visible = self.excluded & ~mask
                self.signature[newly_visible] = sig[newly_visible]
                self.excluded = mask.copy()
            self.identity, self.rect = identity, rect
            return changed

    def ticket(self, identity=None, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if self.identity is None or (identity is not None and identity != self.identity):
                return None
            if now - self.changed_at < self.stable_s:
                return None
            return self.epoch

    def current(self, epoch, identity=None) -> bool:
        return epoch is not None and self.ticket(identity) == epoch

    def contains(self, x, y) -> bool:
        with self.lock:
            return bool(self.rect and self.rect[0] <= x < self.rect[0] + self.rect[2]
                        and self.rect[1] <= y < self.rect[1] + self.rect[3])


def thumbnail_signature(frame, physical_rect, excluded_rects=(), cols=64, rows=48):
    """Small GDI thumbnail → luminance grid, excluding our drawn UI in both views."""
    arr = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, 4)
    # Thumbnail dimensions are multiples of the grid dimensions.
    gray = (arr[:, :, 0].astype(np.uint16) * 29 +
            arr[:, :, 1].astype(np.uint16) * 150 +
            arr[:, :, 2].astype(np.uint16) * 77) >> 8
    sig = gray.reshape(rows, frame.height // rows, cols, frame.width // cols).mean(axis=(1, 3))
    mask = np.zeros((rows, cols), dtype=bool)
    x, y, w, h = physical_rect
    for l, t, r, b in excluded_rects:
        c0, c1 = max(0, int((l-x)*cols/w)-1), min(cols, int((r-x)*cols/w)+2)
        r0, r1 = max(0, int((t-y)*rows/h)-1), min(rows, int((b-y)*rows/h)+2)
        if c1 > c0 and r1 > r0:
            mask[r0:r1, c0:c1] = True
    return sig, mask


class PageOcrCache:
    """Bounded in-memory reuse of OCR, only for exactly identical page pixels.

    Risk findings are never cached here; the current document's findings are
    reprojected as usual. Navigation, edits and remote updates retain their checks.
    """
    def __init__(self, limit=8, ttl_s=120):
        self.limit, self.ttl_s = limit, ttl_s
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    @staticmethod
    def key(identity, frame):
        return identity, frame.rect, frame.size, hashlib.sha256(frame.data).digest()

    def get(self, key, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            item = self.entries.get(key)
            if item is None:
                return None
            if now-item[0] > self.ttl_s:
                del self.entries[key]
                return None
            self.entries.move_to_end(key)
            return copy.deepcopy(item[1])

    def put(self, key, result, now=None):
        with self.lock:
            self.entries[key] = (time.monotonic() if now is None else now, copy.deepcopy(result))
            self.entries.move_to_end(key)
            while len(self.entries) > self.limit:
                self.entries.popitem(last=False)

    def clear(self):
        with self.lock:
            self.entries.clear()
