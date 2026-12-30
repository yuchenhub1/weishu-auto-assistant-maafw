"""鼠标安全边界：窗口/分辨率变了绝不点到桌面，松开失败也绝不留下按住的左键。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core  # noqa: E402
import winapi  # noqa: E402


def _cfg() -> core.ClickerConfig:
    # 2026-12-30 实际使用的相对坐标（来自本地配置的测量值，不读取个人文件）。
    return core.ClickerConfig(
        relative_to_window=True, target_window="明日方舟",
        click_x=2152, click_y=837,
        region_left=233, region_top=938, region_width=1797, region_height=383,
        money_region_left=2163, money_region_top=949,
        money_region_width=61, money_region_height=39,
        bench_region_left=382, bench_region_top=825,
        bench_region_width=1458, bench_region_height=112,
        templates=["dummy.png"],
        template_enabled=[True], template_auto_sell=[True],
        template_elite_sell=[False], template_use_coins=[False],
        template_min_funds=[100],
    )


class _BoundsBackend:
    def __init__(self, origin, size):
        self.origin, self.size = origin, size
        self.clicks = []
        self.drags = []

    def client_origin(self, title):
        return self.origin if title == "明日方舟" else None

    def client_size(self, title):
        return self.size if title == "明日方舟" else None

    def click(self, x, y):
        self.clicks.append((x, y))

    def drag(self, x1, y1, x2, y2, **kwargs):
        self.drags.append((x1, y1, x2, y2))


class PointerSafetyTests(unittest.TestCase):
    def test_calibrated_2344x1320_layout_is_allowed(self):
        # 游戏物理客户区2344x1320时，旧标定只超出底边1px，应容忍这1px的边界裁切。
        self.assertEqual(_cfg().geometry_problems(2344, 1320), [])

    def test_resized_1951x1320_window_refuses_click_and_regions_before_start(self):
        # 2026-12-30实际被拖窄后的窗口大小：旧坐标会落到桌面/别的窗口。
        problems = _cfg().geometry_problems(1951, 1320)
        text = "\n".join(problems)
        self.assertTrue(any("连点/刷新位置" in p for p in problems), text)
        self.assertTrue(any("检测区域" in p for p in problems), text)
        self.assertTrue(any("资金数字区域" in p for p in problems), text)
        self.assertIn("1951×1320", text)

    def test_each_click_is_rejected_if_it_would_leave_current_game_client(self):
        cfg = _cfg().clone()
        backend = _BoundsBackend((307, 62), (1951, 1320))
        eng = core.Engine(cfg, backend)
        with self.assertRaisesRegex(RuntimeError, "安全拦截.*超出当前游戏客户区.*未发送鼠标输入"):
            eng._click_screen(307 + 2152, 62 + 837)
        self.assertEqual(backend.clicks, [])  # 物理 mouse_event 一次也没调用
        eng._click_screen(500, 500)
        self.assertEqual(backend.clicks, [(500, 500)])

    def test_drag_endpoint_outside_game_is_rejected_before_pressing_mouse(self):
        cfg = _cfg().clone()
        backend = _BoundsBackend((307, 62), (1951, 1320))
        eng = core.Engine(cfg, backend)
        # 客户区右边界是307+1951=2258；2260已经落到别的窗口上。
        with self.assertRaisesRegex(RuntimeError, "拖拽终点.*安全拦截|安全拦截.*拖拽终点"):
            eng._drag_screen(500, 500, 2260, 500)
        self.assertEqual(backend.drags, [])

    def test_failed_sendinput_up_still_sends_fallback_mouse_up(self):
        class FakeUser32:
            def __init__(self):
                self.calls = []
                self.send_n = 0

            def SetCursorPos(self, x, y):
                self.calls.append(("set", x, y))
                return 1

            def SendInput(self, n, ptr, size):
                self.send_n += 1
                self.calls.append(("send", self.send_n))
                return 1 if self.send_n == 1 else 0  # down成功、up失败

            def mouse_event(self, flags, *args):
                self.calls.append(("mouse_event", flags))

        fake = FakeUser32()
        with patch.object(winapi, "user32", fake):
            winapi.send_left_click(10, 20, hold_ms=0, settle_ms=0)
        self.assertIn(("send", 1), fake.calls)
        self.assertIn(("send", 2), fake.calls)
        self.assertIn(("mouse_event", winapi.MOUSEEVENTF_LEFTUP), fake.calls)
        self.assertGreaterEqual(fake.calls.count(("mouse_event", winapi.MOUSEEVENTF_LEFTUP)), 1)


if __name__ == "__main__":
    unittest.main()
