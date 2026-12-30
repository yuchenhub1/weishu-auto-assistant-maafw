"""MaaFW实验版：资金数字直接走 MaaOCR 的引擎测试 + 真实运行库离线识别。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core  # noqa: E402
import winapi  # noqa: E402


class _ShotBackend:
    def __init__(self, shot: np.ndarray):
        self.shot = shot.copy()
        self.grabs = 0

    def grab(self, bbox):
        self.grabs += 1
        return self.shot.copy()


class MoneyOcrPrimaryTests(unittest.TestCase):
    def _cfg(self, width=80, height=40):
        return core.ClickerConfig(
            relative_to_window=False, click_x=0, click_y=0,
            region_left=0, region_top=0, region_width=10, region_height=10,
            money_region_left=0, money_region_top=0,
            money_region_width=width, money_region_height=height,
        )

    def test_reader_is_used_directly_without_legacy_digit_templates(self):
        shot = np.zeros((40, 80, 3), dtype=np.uint8)
        backend = _ShotBackend(shot)
        cfg = self._cfg()
        calls = []
        logs = []

        def fake_ocr(image):
            calls.append(image.shape)
            return 75, 0.995

        eng = core.Engine(cfg, backend, log_callback=logs.append, money_ocr_reader=fake_ocr)
        # 即使旧模板有效，只要注入了reader（实验版主程序始终注入）也绝不能再走旧数字模板。
        with patch.object(core, "read_money_amount", side_effect=AssertionError("legacy path must not run")):
            got = eng._read_money(cfg, np.zeros((10, 24 * 34), np.float32))
        self.assertEqual(got, (75, 0.995))
        self.assertEqual(calls, [(40, 80, 3)])
        self.assertEqual(backend.grabs, 1)  # 不再为旧模板重抓第二次
        self.assertTrue(any("MaaOCR：读到资金 75" in line for line in logs))

    def test_no_reader_keeps_legacy_path_for_old_unit_tests_and_older_calls(self):
        shot = np.zeros((40, 80, 3), dtype=np.uint8)
        backend = _ShotBackend(shot)
        cfg = self._cfg()
        eng = core.Engine(cfg, backend)
        self.assertIsNone(eng._read_money(cfg, np.zeros((10, 24 * 34), np.float32)))
        self.assertEqual(backend.grabs, 2)

    def test_reader_returning_none_is_not_treated_as_zero_or_funded(self):
        shot = np.zeros((40, 80, 3), dtype=np.uint8)
        calls = []
        eng = core.Engine(self._cfg(), _ShotBackend(shot),
                          money_ocr_reader=lambda _: calls.append(1))
        self.assertIsNone(eng._read_money(self._cfg(), np.zeros((10, 24 * 34), np.float32)))
        self.assertEqual(calls, [1])

    def test_reader_exception_is_nonfatal_and_not_retried_in_same_run(self):
        shot = np.zeros((40, 80, 3), dtype=np.uint8)
        cfg = self._cfg()
        logs = []
        calls = []

        def broken(_):
            calls.append(1)
            raise RuntimeError("MaaFW 未加载")

        eng = core.Engine(cfg, _ShotBackend(shot), log_callback=logs.append, money_ocr_reader=broken)
        templ = np.zeros((10, 24 * 34), np.float32)
        self.assertIsNone(eng._read_money(cfg, templ))
        # 下一次也不得悄悄切回旧模板：本次运行资金保持未知，避免绕开实验路径。
        with patch.object(core, "read_money_amount", side_effect=AssertionError("must not fallback")):
            self.assertIsNone(eng._read_money(cfg, templ))
        self.assertEqual(len(calls), 1)
        hits = [line for line in logs if "MaaOCR 读资金失败" in line]
        self.assertEqual(len(hits), 1)

    def test_experimental_version_and_no_fallback_option_remains(self):
        self.assertEqual(core.VERSION, "1.0.0")
        self.assertEqual(core.EDITION, "实验版")
        self.assertNotIn("money_ocr_fallback", core.ClickerConfig.__dataclass_fields__)

    @unittest.skipUnless((ROOT / "maafw_lab" / "runtime" / "maa" / "bin" / "MaaFramework.dll").is_file(),
                         "本机没有 MaaFW 实验运行库")
    def test_background_warmup_returns_immediately_and_first_read_uses_warmed_model(self):
        from maa_money_ocr import MaaMoneyOCR
        hwnd = next(h for h, _title in winapi.enum_visible_windows())
        callbacks = []
        reader = MaaMoneyOCR(runtime_dir=ROOT / "maafw_lab" / "runtime", hwnd=hwnd,
                             on_warmup_done=lambda ok, err: callbacks.append((ok, err)))
        self.assertFalse(reader.is_warm)
        t0 = time.perf_counter()
        reader.start_warmup()
        start_elapsed = time.perf_counter() - t0
        self.assertLess(start_elapsed, 0.5, "后台预热不应阻塞启动调用")
        # 不等预热：第一次真实读取若撞上加载中应安全等同把锁并得到结果，而非失败/并发冲突。
        frame = np.array(Image.open(ROOT / "maafw_lab" / "samples" / "full_64.jpg").convert("RGB"))
        got = reader.read_money(np.ascontiguousarray(frame[800:855, 1770:1860]))
        self.assertIsNotNone(got, reader.last_error)
        self.assertEqual(got[0], 78)
        self.assertTrue(reader.wait_ready(30))
        self.assertTrue(reader.is_warm)
        self.assertEqual(callbacks, [(True, "")])
        # 已预热后重复调用是幂等的，不再开新线程。
        thread = reader._warmup_thread
        reader.start_warmup()
        self.assertIs(thread, reader._warmup_thread)

    @unittest.skipUnless((ROOT / "maafw_lab" / "runtime" / "maa" / "bin" / "MaaFramework.dll").is_file(),
                         "本机没有 MaaFW 实验运行库")
    def test_real_maafw_ocr_reads_recorded_money_crop(self):
        from maa_money_ocr import MaaMoneyOCR

        hwnd = next(h for h, _title in winapi.enum_visible_windows())
        reader = MaaMoneyOCR(runtime_dir=ROOT / "maafw_lab" / "runtime", hwnd=hwnd)
        frame = np.array(Image.open(ROOT / "maafw_lab" / "samples" / "full_64.jpg").convert("RGB"))
        shot = np.ascontiguousarray(frame[800:855, 1770:1860])  # 截到资金数字78的紧区域
        got = reader.read_money(shot)
        self.assertIsNotNone(got, reader.last_error)
        self.assertEqual(got[0], 78)
        self.assertGreaterEqual(got[1], 0.90)
        got2 = reader.read_money(frame[800:855, 1770:1860].copy())
        self.assertEqual(got2[0], 78)


if __name__ == "__main__":
    unittest.main()
