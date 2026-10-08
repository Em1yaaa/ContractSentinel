"""Viewport/OCR lifecycle regression tests; no desktop input, network or LLM."""
from __future__ import annotations

import ctypes
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
from sentinel.viewport import ViewportGuard, PageOcrCache, thumbnail_signature
from sentinel.capture import Frame
from sentinel.document import DocumentRef, is_empty_document
from sentinel.config import Settings
from sentinel.overlay import Hit
from sentinel.overlay import OverlayWindow
from sentinel.dpi import DisplayManager
from PySide6.QtWidgets import QApplication
from sentinel import mousehook
from sentinel.vision import ocr
from scripts.demo_overlay import DemoEngine


def frame(value=255):
    return Frame(bytes([value, value, value, 255])*256*192, 256, 192,
                 (100, 200, 1700, 1400), 1)


def engine():
    with patch("scripts.demo_overlay.docscan_mod.DocumentScanner"), \
            patch("scripts.demo_overlay.decisions_mod.DecisionStore"):
        return DemoEngine(Settings(), Mock(), Mock(), False, 0)


class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.guard = ViewportGuard(stable_s=0)
        self.identity = (123, "A.docx")
        self.rect = (100, 200, 1600, 1200)
        self.sig = np.full((48, 64), 240, dtype=np.int16)
        self.mask = np.zeros_like(self.sig, dtype=bool)
        self.guard.observe(self.identity, self.rect, self.sig, self.mask)

    def test_same_view_does_not_rescan(self):
        ticket = self.guard.ticket()
        for _ in range(20):
            self.assertFalse(self.guard.observe(self.identity, self.rect, self.sig, self.mask))
        self.assertTrue(self.guard.current(ticket))

    def test_scroll_invalidates_without_waiting_for_ocr(self):
        ticket = self.guard.ticket()
        changed = self.sig.copy()
        changed[10:20] = 180
        self.assertTrue(self.guard.observe(self.identity, self.rect, changed, self.mask))
        self.assertFalse(self.guard.current(ticket))

    def test_slow_scroll_compares_with_original_view(self):
        ticket = self.guard.ticket()
        for difference in (1, 2, 3):
            self.guard.observe(self.identity, self.rect, self.sig-difference, self.mask)
        self.assertFalse(self.guard.current(ticket))

    def test_same_hwnd_different_document(self):
        ticket = self.guard.ticket()
        self.guard.observe((123, "B.docx"), self.rect, self.sig, self.mask)
        self.assertFalse(self.guard.current(ticket))
        self.assertIsNone(self.guard.ticket(self.identity))

    def test_window_move_invalidates_coordinates(self):
        ticket = self.guard.ticket()
        self.guard.observe(self.identity, (200, 200, 1600, 1200), self.sig, self.mask)
        self.assertFalse(self.guard.current(ticket))

    def test_wheel_events_coalesce_until_stable(self):
        guard = ViewportGuard(stable_s=0.25)
        guard.observe(self.identity, self.rect, self.sig, self.mask, now=1)
        for now in (1.1, 1.2, 1.3):
            guard.invalidate(now=now)
            self.assertIsNone(guard.ticket(now=now+0.1))
        self.assertIsNotNone(guard.ticket(now=1.56))

    def test_hidden_or_foreign_window_never_keeps_old_hits(self):
        ticket = self.guard.ticket()
        self.guard.deactivate()
        self.assertFalse(self.guard.current(ticket))
        self.assertIsNone(self.guard.ticket())

    def test_overlay_changes_are_ignored_then_unmasked(self):
        mask = self.mask.copy()
        mask[8:12, 8:12] = True
        self.guard.observe(self.identity, self.rect, self.sig, mask)
        changed = self.sig.copy()
        changed[8:12, 8:12] = 0
        self.assertFalse(self.guard.observe(self.identity, self.rect, changed, mask))
        self.guard.observe(self.identity, self.rect, self.sig, self.mask)
        self.assertFalse(self.guard.excluded.any())

    def test_thumbnail_maps_physical_exclusions(self):
        sig, mask = thumbnail_signature(frame(), self.rect, [(500, 500, 900, 800)])
        self.assertEqual(sig.shape, (48, 64))
        self.assertTrue(mask[16, 20])
        self.assertFalse(mask[0, 0])

    def test_title_only_reference_is_not_an_empty_document(self):
        self.assertFalse(is_empty_document(DocumentRef(kind="title-only", source="title")))
        self.assertFalse(is_empty_document(None))
        self.assertTrue(is_empty_document(DocumentRef(kind="word", source="com", text="\n")))
        self.assertFalse(is_empty_document(DocumentRef(kind="word", source="com", text="合同")))

    def test_transparent_risk_box_masks_only_borders_not_clause_text(self):
        overlay = OverlayWindow(DisplayManager(Settings().dpi))
        overlay.set_hits([Hit(hit_id="h", rect=(200, 400, 800, 500), level="HIGH", risk_type="X")])
        masks = overlay.last_drawn_rects()
        self.assertFalse(any(l <= 500 < r and t <= 450 < b for l, t, r, b in masks))
        self.assertTrue(any(l <= 200 < r and t <= 450 < b for l, t, r, b in masks))
        overlay.close()

    def test_new_viewport_drops_old_page_mask_history(self):
        worker = engine()
        worker._watching = True
        worker.viewport = self.guard
        worker._drawn_recent = [(1, [(200, 400, 800, 500)])]
        self.assertTrue(worker._begin_viewport(SimpleNamespace(hwnd=123, title="A.docx")))
        self.assertEqual(worker._drawn_recent, [])

    def test_blocked_ocr_cannot_republish_previous_page(self):
        worker = engine()
        worker._watching = True
        worker.viewport = self.guard
        worker._cycle_epoch = self.guard.ticket()
        hit = Hit(hit_id="old", rect=(100, 200, 200, 240), level="HIGH", risk_type="X")
        worker._set_hits([hit])
        entered, release = threading.Event(), threading.Event()

        def slow_ocr(*args, **kwargs):
            entered.set()
            release.wait(2)
            return Mock()

        def producer():
            ocr.recognize(frame())
            worker._set_hits([hit])

        with patch.object(ocr, "recognize", side_effect=slow_ocr):
            thread = threading.Thread(target=producer)
            thread.start()
            self.assertTrue(entered.wait(1))
            worker.viewport_navigation()
            self.assertEqual(worker.snapshot()[0], [])
            release.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(worker.snapshot()[0], [])
            worker._cycle_epoch = self.guard.ticket()
            worker._set_hits([Hit(hit_id="new", rect=hit.rect, level="LOW", risk_type="Y")])
            self.assertEqual(worker.snapshot()[0][0].hit_id, "new")

    def test_old_rescan_fallback_cannot_restore_another_page(self):
        worker = engine()
        worker._watching = True
        worker.viewport = self.guard
        worker._cycle_epoch = self.guard.ticket()
        worker._rescan_prev_hits = [Mock()]
        self.guard.invalidate()
        outcome = SimpleNamespace(hits=[])
        self.assertFalse(worker._rescan_fallback(outcome))
        self.assertEqual(outcome.hits, [])

    def test_document_switch_clears_accumulated_text_and_page_id(self):
        worker = engine()
        worker._last_target = (123, "A.docx")
        worker._screen_text[123] = ["A合同原文"]
        worker._cm_page_contract[123] = 42
        info = SimpleNamespace(hwnd=123, title="B.docx", process="wps.exe",
                               client_size=(1600, 1200), iconic=False)
        with patch.object(worker, "_resolve_target", return_value=info), \
                patch("scripts.demo_overlay.winapi.foreground_hwnd", return_value=123), \
                patch("scripts.demo_overlay.winapi.is_partially_visible", return_value=True), \
                patch("scripts.demo_overlay.roi_mod.toolbar_band_px", return_value=100), \
                patch.object(worker.resolver, "resolve", side_effect=RuntimeError("fixture stop")):
            with self.assertRaisesRegex(RuntimeError, "fixture stop"):
                worker._cycle()
        self.assertNotIn(123, worker._screen_text)
        self.assertNotIn(123, worker._cm_page_contract)

    def test_wheel_hook_never_swallows_document_input(self):
        callback = Mock(return_value=True)
        hook = mousehook.MouseHook(on_scroll=callback)
        info = mousehook.MSLLHOOKSTRUCT()
        info.pt.x, info.pt.y = 500, 600
        with patch.object(mousehook.user32, "CallNextHookEx", return_value=77):
            for message in (mousehook.WM_MOUSEWHEEL, mousehook.WM_MOUSEHWHEEL):
                self.assertEqual(hook._callback(0, message, ctypes.addressof(info)), 77)
        self.assertEqual(callback.call_count, 2)
        self.assertEqual(hook.swallowed, 0)

    def test_exact_page_cache_reuses_ocr_without_sharing_mutable_results(self):
        cache = PageOcrCache()
        key = cache.key(self.identity, frame())
        result = ocr.OcrResult([ocr.TextLine("合同条款", 1, (1, 2, 3, 4))], 256, 192, 2)
        cache.put(key, result)
        reused = cache.get(key)
        reused.lines.clear()
        self.assertEqual(len(cache.get(key).lines), 1)
        self.assertIsNone(cache.get(cache.key((123, "B.docx"), frame())))
        self.assertIsNone(cache.get(cache.key(self.identity, frame(254))))

    def test_page_cache_is_bounded_expires_and_can_be_cleared(self):
        cache = PageOcrCache(limit=2, ttl_s=10)
        for key in (1, 2, 3):
            cache.put(key, Mock(), now=1)
        self.assertIsNone(cache.get(1, now=2))
        self.assertIsNone(cache.get(2, now=12))
        cache.clear()
        self.assertIsNone(cache.get(3, now=2))

    def test_warmup_and_live_ocr_do_not_run_the_singleton_concurrently(self):
        entered, release, overlap = threading.Event(), threading.Event(), threading.Event()
        active = [0]
        lock = threading.Lock()

        def inference(img):
            with lock:
                active[0] += 1
                if active[0] > 1:
                    overlap.set()
            entered.set()
            release.wait(1)
            with lock:
                active[0] -= 1
            return None, None

        with patch.object(ocr, "_get_engine", return_value=inference):
            threads = [threading.Thread(target=lambda: ocr.recognize(frame())) for _ in range(2)]
            threads[0].start()
            self.assertTrue(entered.wait(1))
            threads[1].start()
            overlap.wait(0.05)
            release.set()
            for thread in threads:
                thread.join(2)
            self.assertFalse(overlap.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
