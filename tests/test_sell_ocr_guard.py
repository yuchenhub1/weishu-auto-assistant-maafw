"""实验版：买后卖干员的OCR身份校验与安全点击，防止点到下方商店牌或卖错人。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core  # noqa: E402


class _FastStop:
    """跳过真正的等待，让直接调用 _sell_new_operator 的测试跑得快。"""
    def wait(self, timeout=None):
        return False

    def is_set(self):
        return False


class _SellGame:
    """屏幕300x300；随机纹样的干员本体在(100,90)，可模拟点击选中后的OCR状态。"""
    def __init__(self, body_rgb, outcomes):
        rng = np.random.default_rng(123)
        self.screen = rng.integers(0, 255, (300, 300, 3), dtype=np.uint8)
        self.body = body_rgb.copy()
        self.bx, self.by = 100, 90
        self.bh, self.bw = body_rgb.shape[:2]
        self.bg = self.screen[self.by:self.by + self.bh, self.bx:self.bx + self.bw].copy()
        self.screen[self.by:self.by + self.bh, self.bx:self.bx + self.bw] = self.body
        self.body_visible = True
        self.sold = False
        self.outcomes = list(outcomes)
        self.outcome_index = 0
        self.selection = None
        self.clicks = []
        self.keys = []
        self.invalid_x = 0
        self.ocr_calls = 0

    def grab(self, bbox):
        l, t, w, h = bbox
        return self.screen[t:t + h, l:l + w].copy()

    def click(self, x, y):
        self.clicks.append((x, y))
        if (self.body_visible and self.bx <= x < self.bx + self.bw
                and self.by <= y < self.by + self.bh):
            self.selection = self.outcomes[min(self.outcome_index, len(self.outcomes) - 1)]
            self.outcome_index += 1
            if self.selection == "vanished":
                self.selection = None
        else:
            self.selection = "shop_card"

    def key_tap(self, vk):
        self.keys.append(int(vk))
        if int(vk) == 0x1B:
            self.selection = None
        elif int(vk) == ord("X"):
            if self.selection in ("expected", "keyword_only") and self.body_visible:
                self.sold = True
                self.body_visible = False
                self.screen[self.by:self.by + self.bh, self.bx:self.bx + self.bw] = self.bg
            else:
                self.invalid_x += 1

    def is_foreground(self, title):
        return True

    def client_origin(self, title):
        return (0, 0)

    def client_size(self, title):
        return (300, 300)

    def cursor_pos(self):
        return (10, 10)

    def ocr(self, shot):
        self.ocr_calls += 1
        if self.selection == "expected":
            return [("逻各斯", 1.0, (24, 50, 100, 30)),
                    ("出售", 1.0, (130, 90, 70, 28))]
        if self.selection == "keyword_only":
            # 实拍：选中真锏后大字名OCR没读出，详情区域最高分文本是它的盟约词谢拉格。
            return [("谢拉格", 0.99, (24, 50, 100, 30)),
                    ("出售", 1.0, (130, 210, 70, 28))]
        if self.selection == "shop_card":
            return [("华法琳", 1.0, (24, 50, 100, 30)),
                    ("确认购买", 1.0, (190, 240, 90, 28))]
        if self.selection == "other_operator":
            return [("华法琳", 1.0, (24, 50, 100, 30)),
                    ("出售", 1.0, (130, 90, 70, 28))]
        return []

    def remove_body(self):
        self.sold = True
        self.body_visible = False
        self.screen[self.by:self.by + self.bh, self.bx:self.bx + self.bw] = self.bg


class SellOcrGuardTests(unittest.TestCase):
    def _eng(self, game, logs):
        cfg = core.ClickerConfig(
            foreground_only=False, target_window="MockGame", relative_to_window=True,
            click_x=10, click_y=10, region_left=0, region_top=0,
            region_width=300, region_height=300,
            reward_enabled=False, sell_after_buy_ms=5, sell_after_select_ms=5,
            sell_after_key_ms=5, sell_min_inliers=3, sell_select_offset_y=80,
            sell_key="X",
            bench_region_left=0, bench_region_top=60,
            bench_region_width=300, bench_region_height=120,
        )
        eng = core.Engine(cfg, game, log_callback=logs.append, reward_ocr_reader=game.ocr)
        eng._stop_event = _FastStop()
        return cfg, eng

    def _body(self, tmp):
        rgb = np.random.default_rng(77).integers(0, 255, (48, 48, 3), dtype=np.uint8)
        p = tmp / "body.png"
        Image.fromarray(rgb).save(p)
        return rgb, core.load_body_template(str(p))

    def test_sell_click_is_clamped_from_offset80_to_body_center(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["expected"])
            logs = []
            cfg, eng = self._eng(game, logs)
            # 基准：原配置偏移80会越过绝对底边(60+120=180)到本体中心外的下方。
            # find() 会把搜索框向上扩到客户区顶（top_rel=max(0,60-180)=0），高180。
            shot = game.screen[0:180, 0:300]
            m = core.find_body_match(shot, body, 3)
            self.assertGreaterEqual(m.inliers, 3)
            self.assertGreater(m.y + 80, 180 - 8)
            self.assertTrue(eng._sell_new_operator(cfg, body, operator_name="逻各斯"))
            self.assertEqual(game.clicks, [(m.x, m.y)])  # 自动退回到本体中心，不在下方商店
            self.assertTrue(any("越过备战区底边 180" in s for s in logs))
            self.assertTrue(any("OCR校验通过" in s for s in logs))
            self.assertEqual(game.keys, [ord("X")])
            self.assertTrue(game.sold)
            self.assertEqual(game.invalid_x, 0)

    def test_wrong_shop_card_selection_stops_without_esc_or_retry(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["shop_card", "expected"])
            logs = []
            cfg, eng = self._eng(game, logs)
            with self.assertRaises(RuntimeError) as cm:
                eng._sell_new_operator(cfg, body, operator_name="逻各斯")
            self.assertIn("未按ESC、未按出售键", str(cm.exception))
            self.assertEqual(len(game.clicks), 1)
            self.assertEqual(game.keys, [])  # 连取消选择和出售键都不发
            self.assertEqual(game.ocr_calls, 1)
            self.assertFalse(game.sold)
            self.assertEqual(game.invalid_x, 0)
            self.assertTrue(any("点到商店牌，详情是「华法琳」" in s and "不按ESC" in s for s in logs))

    def test_wrong_operator_detail_stops_without_esc_or_x(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["other_operator", "expected"])
            logs = []
            cfg, eng = self._eng(game, logs)
            with self.assertRaises(RuntimeError) as cm:
                eng._sell_new_operator(cfg, body, operator_name="逻各斯")
            self.assertIn("未按ESC、未按出售键", str(cm.exception))
            self.assertEqual(game.keys, [])
            self.assertEqual(game.invalid_x, 0)
            self.assertFalse(game.sold)
            self.assertTrue(game.body_visible)
            self.assertEqual(game.ocr_calls, 1)
            self.assertEqual(len(game.clicks), 1)

    def test_keyword_only_detail_with_strong_sift_accepts_and_sells(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["keyword_only"])
            logs = []
            cfg, eng = self._eng(game, logs)
            shot = game.screen[0:180, 0:300]
            m = core.find_body_match(shot, body, 3)
            # 实拍这次定位到的SIFT内点是45/50、24/36，远高于确认值16。
            strong = core.BodyMatch(inliers=30, matches=40, x=m.x, y=m.y)
            with patch.object(core, "find_body_match", side_effect=[strong, core.BodyMatch()]):
                self.assertTrue(eng._sell_new_operator(
                    cfg, body, operator_name="锏",
                    operator_keywords="卡西米尔,谢拉格,莱塔尼亚"))
            self.assertTrue(game.sold)
            self.assertEqual(game.keys, [ord("X")])
            self.assertEqual(game.invalid_x, 0)
            self.assertTrue(any("自己的盟约辅助词「谢拉格」" in s and "SIFT强匹配" in s
                                for s in logs))
            self.assertTrue(any("不按ESC" in s for s in logs))

    def test_keyword_only_detail_with_weak_sift_stops_without_esc_or_x(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["keyword_only"])
            logs = []
            cfg, eng = self._eng(game, logs)
            shot = game.screen[0:180, 0:300]
            m = core.find_body_match(shot, body, 3)
            cfg.sell_min_inliers = 8
            weak = core.BodyMatch(inliers=15, matches=24, x=m.x, y=m.y)
            with patch.object(core, "find_body_match", return_value=weak):
                with self.assertRaises(RuntimeError) as cm:
                    eng._sell_new_operator(
                        cfg, body, operator_name="锏",
                        operator_keywords="卡西米尔,谢拉格,莱塔尼亚")
            self.assertIn("未按ESC、未按出售键", str(cm.exception))
            self.assertEqual(game.keys, [])
            self.assertFalse(game.sold)
            self.assertTrue(any("低于确认值 16" in s and "没有按ESC" in s for s in logs))

    def test_ocr_exception_never_presses_sell_key(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["expected", "expected"])
            logs = []
            cfg, eng = self._eng(game, logs)

            def broken(_shot):
                raise RuntimeError("OCR校验模型临时错误")

            eng._reward_ocr_reader = broken
            with self.assertRaises(RuntimeError):
                eng._sell_new_operator(cfg, body, operator_name="逻各斯")
            # OCR自己出错时不能判断当前有没有选中界面：不按ESC（可能退出模拟）、不按X。
            self.assertEqual(game.keys, [])
            self.assertEqual(game.invalid_x, 0)
            self.assertFalse(game.sold)
            self.assertTrue(any("OCR身份校验异常（OCR校验模型临时错误）" in s for s in logs))
            self.assertTrue(any("未按ESC也未按出售键" in s for s in logs))

    def test_missed_click_does_not_press_esc_retries_and_then_sells(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["none", "expected"])
            logs = []
            cfg, eng = self._eng(game, logs)
            self.assertTrue(eng._sell_new_operator(cfg, body, operator_name="逻各斯"))
            self.assertEqual(len(game.clicks), 2)
            self.assertEqual(game.keys, [ord("X")])  # 第一次点空绝不按ESC
            self.assertEqual(game.ocr_calls, 2)
            self.assertTrue(game.sold)
            self.assertTrue(any("没点中任何干员" in s and "不按ESC" in s for s in logs))

    def test_three_missed_clicks_never_press_esc_or_x(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["none"])
            logs = []
            cfg, eng = self._eng(game, logs)
            with self.assertRaises(RuntimeError) as cm:
                eng._sell_new_operator(cfg, body, operator_name="逻各斯")
            self.assertIn("没有按ESC或出售键", str(cm.exception))
            self.assertEqual(game.clicks, [game.clicks[0]] * 3)
            self.assertEqual(game.keys, [])
            self.assertFalse(game.sold)
            self.assertTrue(any("不按ESC" in s for s in logs))

    def test_best_candidate_in_time_window_wins_over_early_false_sift_match(self):
        with tempfile.TemporaryDirectory() as d:
            rgb, body = self._body(Path(d))
            game = _SellGame(rgb, ["expected"])
            logs = []
            cfg, eng = self._eng(game, logs)
            shot = game.screen[0:180, 0:300]
            m = core.find_body_match(shot, body, 3)
            self.assertGreaterEqual(m.inliers, 3)
            false_match = core.BodyMatch(inliers=10, matches=16, x=40, y=30)
            true_match = core.BodyMatch(inliers=30, matches=40, x=m.x, y=m.y)
            with patch.object(core, "find_body_match", side_effect=[false_match, true_match, core.BodyMatch()]):
                self.assertTrue(eng._sell_new_operator(cfg, body, operator_name="逻各斯"))
            self.assertEqual(game.clicks, [(m.x, m.y)])  # 不点第一个弱候选(40,30+80偏移)
            self.assertTrue(game.sold)

    def test_classifier_uses_left_top_detail_not_shop_card_names(self):
        expected_hits = [("逻各斯", 0.99, (24, 50, 100, 30)),
                         ("酒神", 0.99, (300, 200, 60, 20)),
                         ("出售", 0.99, (130, 210, 70, 28))]
        self.assertEqual(core.classify_selected_operator_ocr(expected_hits, "逻各斯", 300, 300)[0], "expected")
        wrong_shop = [("华法琳", 1.0, (24, 50, 100, 30)), ("确认购买", 1.0, (190, 240, 90, 28))]
        status, observed = core.classify_selected_operator_ocr(wrong_shop, "逻各斯", 300, 300)
        self.assertEqual(status, "shop_card")
        self.assertEqual(observed, "华法琳")
        wrong_operator = [("华法琳", 1.0, (24, 50, 100, 30)), ("出售", 1.0, (130, 90, 70, 28))]
        self.assertEqual(core.classify_selected_operator_ocr(wrong_operator, "逻各斯", 300, 300)[0], "wrong_operator")
        # 12:47实拍：选中真锏，详情按钮出售可见，但大字名没读出来，最高分文字是
        # 锏自己的盟约词“谢拉格”。有配置盟约词时应判 keyword_only，而不是别人。
        jian_detail = [("谢拉格", 0.99, (24, 50, 100, 30)),
                       ("出售", 1.0, (130, 210, 70, 28))]
        self.assertEqual(
            core.classify_selected_operator_ocr(
                jian_detail, "锏", 300, 300, "卡西米尔,谢拉格,莱塔尼亚"),
            ("keyword_only", "谢拉格"))
        self.assertEqual(
            core.classify_selected_operator_ocr(jian_detail, "锏", 300, 300)[0],
            "wrong_operator")
        # 2026-12-30实拍：点击没选中任何干员时，OCR可能在左区域读到乱七八糟的“米”，
        # 但没有“出售/确认购买”界面；必须判 none，不能让程序误以为选中了别人而按ESC。
        no_selection = [("米", 0.80, (24, 50, 20, 30)), ("ESC", 0.99, (24, 170, 60, 30))]
        self.assertEqual(core.classify_selected_operator_ocr(no_selection, "锏", 300, 300), ("none", ""))


if __name__ == "__main__":
    unittest.main()
