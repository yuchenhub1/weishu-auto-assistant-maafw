"""实验：精锐奖励后自动卖出奖励干员。只做确定性差分；不确定就不点。"""
from __future__ import annotations

import sys
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import tkinter as tk

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core  # noqa: E402
import auto_clicker  # noqa: E402

# 隐藏Tk界面测试不运行到真实 elevation 提示。
os.environ.setdefault("AUTO_CLICKER_SKIP_ELEVATION_CHECK", "1")


class _FastStop:
    def wait(self, timeout=None):
        return False

    def is_set(self):
        return False


class RewardBenchDiffTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(20261230)
        self.before = rng.integers(15, 65, (160, 600, 3), dtype=np.uint8)

    def _rect(self, img, x, y, w, h, value=220):
        out = img.copy()
        out[y:y + h, x:x + w] = value
        return out

    def test_single_new_operator_slot_is_detected_with_center_inside(self):
        after = self._rect(self.before, 220, 35, 100, 100)
        r = core.find_reward_operator_candidate(self.before, after)
        self.assertEqual(r.kind, "candidate", r)
        self.assertTrue(220 <= r.x < 320, r)
        self.assertTrue(0 <= r.y < int(160 * 0.62), r)
        self.assertGreater(r.changed_pixels, 5000)

    def test_single_promoted_art_change_is_detected(self):
        # 同一格位原图的纹理被换亮：面积/宽度像一名干员本体，不是两个格位。
        before = self.before.copy()
        before[30:150, 250:380] = np.random.default_rng(5).integers(20, 70, (120, 130, 3), dtype=np.uint8)
        after = before.copy()
        after[30:150, 250:380] = np.random.default_rng(6).integers(150, 235, (120, 130, 3), dtype=np.uint8)
        r = core.analyze_reward_bench_change(before, after)
        self.assertEqual(r.kind, "changed", r)
        self.assertGreater(r.bbox[2] - r.bbox[0], 80)
        self.assertTrue(r.x >= 250 and r.x < 380)

    def test_no_change_or_tiny_noise_is_not_sold(self):
        self.assertEqual(core.analyze_reward_bench_change(self.before, self.before.copy()).kind, "none")
        noisy = self.before.copy()
        noisy[70:78, 300:308] = 255
        self.assertEqual(core.analyze_reward_bench_change(self.before, noisy).kind, "none")

    def test_two_separate_changed_slots_are_ambiguous(self):
        after = self._rect(self.before, 70, 40, 85, 95)
        after = self._rect(after, 430, 40, 85, 95)
        r = core.analyze_reward_bench_change(self.before, after)
        self.assertEqual(r.kind, "ambiguous")
        self.assertEqual(len(r.regions), 2)
        self.assertIn("2处", r.reason)

    def test_one_change_too_wide_for_a_single_slot_is_ambiguous(self):
        after = self._rect(self.before, 100, 30, 260, 110)
        r = core.analyze_reward_bench_change(self.before, after)
        self.assertEqual(r.kind, "ambiguous")
        self.assertIn("超过单格上限", r.reason)

    def test_shape_mismatch_is_ambiguous(self):
        r = core.analyze_reward_bench_change(self.before, self.before[:150])
        self.assertEqual(r.kind, "ambiguous")
        self.assertIn("尺寸不一致", r.reason)

    def test_dominant_new_reward_is_chosen_over_weaker_elite_glow_change(self):
        # 实战：奖励干员新占位是强烈换图，旧同名干员合成精锐只是较弱发光变化。
        after = self._rect(self.before, 360, 30, 95, 105, value=230)
        after = self._rect(after, 500, 35, 90, 100, value=140)
        r = core.find_reward_operator_candidate(self.before, after)
        self.assertEqual(r.kind, "candidate", r)
        self.assertTrue(360 <= r.x < 455, r)
        self.assertLess(r.y, int(160 * 0.62))

    def test_candidate_rejects_too_wide_or_noisy_change(self):
        after = self._rect(self.before, 100, 30, 260, 110)
        r = core.find_reward_operator_candidate(self.before, after)
        # 很宽的一整片变化没有“单个最主导的局部峰”，直接拒绝（none/ambiguous均安全）。
        self.assertIn(r.kind, ("none", "ambiguous"))
        r2 = core.find_reward_operator_candidate(self.before, self.before.copy())
        self.assertEqual(r2.kind, "none")

    def test_visible_reward_option_names_use_large_name_row_not_traits(self):
        # 13:46:17真实精锐奖励MaaOCR返回的形状（坐标相对奖励截取区域）。
        centers = [(1102, 29), (1397, 29), (1692, 29)]
        hits = [
            ("A阿戈尔", 0.871, (905, 235, 114, 34)),
            ("克莱门莎", 1.0, (950, 279, 129, 35)),
            ("CLOSURE × 5DPL", 0.875, (961, 325, 107, 31)),
            ("鳳协防干员", 0.815, (1199, 231, 142, 38)),
            ("缪尔赛思", 0.998, (1242, 273, 133, 44)),
            ("北突袭", 0.79, (1491, 198, 96, 42)),
            ("史尔特尔", 1.0, (1542, 279, 125, 35)),
        ]
        got = core.map_reward_ocr_visible_names(centers, hits)
        self.assertEqual([x[0] if x else None for x in got], ["克莱门莎", "缪尔赛思", "史尔特尔"])

    def test_visible_names_prefer_name_row_over_slightly_higher_scored_trait(self):
        # 2026-12-30 14:40:52实拍：第1项是真机械师；OCR把特性“派坚守”读成0.954，
        # 真名“机械师”0.945略低，但中心在名字基准行+3px（特性在-42px）。
        centers = [(1325, 956), (1620, 956), (1915, 956)]
        hits = [
            ("派坚守", 0.954, (1122, 1160, 97, 36)),
            ("协防干员", 0.946, (1124, 1124, 147, 40)),
            ("机械师", 0.945, (1168, 1200, 107, 46)),
            ("不屈", 0.99, (1417, 1155, 100, 45)),
            ("史尔特尔", 0.999, (1468, 1203, 132, 43)),
            ("CLOSURE x sDPL", 0.868, (1776, 1256, 100, 26)),
            ("耀骑士临光", 0.999, (1763, 1203, 161, 43)),
        ]
        got = core.map_reward_ocr_visible_names(centers, hits)
        self.assertEqual([x[0] if x else None for x in got], ["机械师", "史尔特尔", "耀骑士临光"])

    def test_detail_title_tolerates_one_ocr_character_error_for_long_name(self):
        # 奖励OCR：缪尔赛思→膠尔赛思(0.911)；截图详情OCR：缪尔赛思0.999。
        self.assertTrue(core.operator_title_ocr_close("缪尔赛思", "膠尔赛思"))
        self.assertTrue(core.same_reward_operator_name("缪尔赛思", "膠尔赛思"))
        self.assertFalse(core.operator_title_ocr_close("史尔特尔", "缪尔赛思"))
        self.assertFalse(core.operator_title_ocr_close("仇白", "仇黑"))  # 两字短名不允许错字
        hits = [("缪尔赛思", 0.999, (25, 354, 163, 46)),
                ("1486/1486", 0.969, (666, 631, 173, 36)),
                ("出售", 0.99, (1130, 659, 30, 23))]
        status, observed = core.classify_selected_operator_ocr(hits, "膠尔赛思", 1280, 800)
        self.assertEqual(status, "expected")
        self.assertEqual(observed, "缪尔赛思")


class _RewardSellGame:
    """600x200的假游戏：领奖前空/旧画面→领奖后一个变化格位。"""
    def __init__(self, before, after):
        self.origin = (20, 30)
        self.size = (600, 200)
        self.before = before.copy()
        self.after = after.copy()
        self.view = self.before.copy()
        self.selection = False
        self.sold = False
        self.clicks = []
        self.keys = []
        self.ocr_calls = 0

    def grab(self, bbox):
        l, t, w, h = bbox
        if (l, t, w, h) == (self.origin[0], self.origin[1], 600, 160):
            return self.view.copy()
        # full-window OCR snapshot 的像素内容无关紧要，假OCR按状态返回。
        return np.zeros((h, w, 3), dtype=np.uint8)

    def click(self, x, y):
        self.clicks.append((x, y))
        # 只有点在最强变化候选格位的中心附近才算选中奖励干员。
        r = core.find_reward_operator_candidate(self.before, self.after)
        ex, ey = self.origin[0] + r.x, self.origin[1] + r.y
        if abs(x - ex) <= 2 and abs(y - ey) <= 2:
            self.selection = True

    def key_tap(self, vk):
        self.keys.append(int(vk))
        if int(vk) == ord("X") and self.selection:
            self.sold = True
            self.selection = False
            self.view = self.before.copy()

    def is_foreground(self, title):
        return title == "MockGame"

    def client_origin(self, title):
        return self.origin if title == "MockGame" else None

    def client_size(self, title):
        return self.size if title == "MockGame" else None

    def ocr(self, shot):
        self.ocr_calls += 1
        if self.selection:
            return [("新奖励干员", 0.99, (24, 50, 120, 34)),
                    ("出售", 1.0, (130, 210, 70, 28))]
        return []


class RewardAutoSellEngineTests(unittest.TestCase):
    def _cfg(self, **overrides):
        cfg = core.ClickerConfig(
            target_window="MockGame", relative_to_window=True, foreground_only=True,
            reward_enabled=True, reward_auto_sell=True, corner_stop=False,
            sell_after_select_ms=5, sell_after_key_ms=5, sell_key="X",
            click_x=10, click_y=10, region_left=0, region_top=0,
            region_width=600, region_height=160,
            bench_region_left=0, bench_region_top=0,
            bench_region_width=600, bench_region_height=160,
            templates=["dummy.png"], template_enabled=[True], template_names=["测试干员"],
        )
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    def _game(self, *, ambiguous=False):
        rng = np.random.default_rng(20261230)
        before = rng.integers(15, 65, (160, 600, 3), dtype=np.uint8)
        after = before.copy()
        after[35:135, 220:320] = 220
        if ambiguous:
            after[35:135, 430:530] = 180
        return _RewardSellGame(before, after)

    def _engine(self, game, cfg, logs):
        eng = core.Engine(cfg, game, log_callback=logs.append, reward_ocr_reader=game.ocr)
        eng._stop_event = _FastStop()
        # 模拟 _handle_reward_screen 在正常画面时已经缓存过基线。
        eng._remember_reward_bench_baseline(cfg)
        game.view = game.after.copy()  # 领奖完成，备战区出现奖励干员后的正常画面
        return eng

    def test_dominant_changed_slot_is_clicked_name_verified_and_sold_with_x(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        r = core.find_reward_operator_candidate(game.before, game.after)
        eng._auto_sell_reward_operator(cfg, "新奖励干员")
        self.assertEqual(game.clicks, [(20 + r.x, 30 + r.y)])
        self.assertEqual(game.keys, [ord("X")])
        self.assertTrue(game.sold)
        self.assertEqual(game.ocr_calls, 2)  # 选中后校验一次 + 按X后确认关闭一次
        self.assertEqual(eng._last_reward_auto_sold_name, "新奖励干员")
        text = "\n".join(logs)
        self.assertIn("最主导变化格位是奖励干员候选", text)
        self.assertIn("详情OCR确认「新奖励干员」", text)
        self.assertIn("详情面板已关闭", text)
        self.assertIn("不按ESC", text)

    def test_no_reliable_candidate_never_clicks_or_presses_any_key(self):
        cfg = self._cfg()
        game = self._game()
        game.after = game.before.copy()  # 领奖后没有足够强的主导变化
        logs = []
        eng = self._engine(game, cfg, logs)
        eng._auto_sell_reward_operator(cfg, "新奖励干员")
        self.assertEqual(game.clicks, [])
        self.assertEqual(game.keys, [])
        self.assertFalse(game.sold)
        self.assertEqual(game.ocr_calls, 0)
        self.assertTrue(any("没有可靠的奖励干员候选" in x and "不点击、不出售" in x for x in logs))

    def test_missing_baseline_never_guesses_or_clicks(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = core.Engine(cfg, game, log_callback=logs.append, reward_ocr_reader=game.ocr)
        eng._stop_event = _FastStop()
        eng._auto_sell_reward_operator(cfg, "新奖励干员")
        self.assertEqual(game.clicks, [])
        self.assertEqual(game.keys, [])
        self.assertTrue(any("没有奖励出现前的备战区基线" in x for x in logs))

    def test_confirm_purchase_detail_is_not_sold(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        game.ocr = lambda shot: [("华法琳", 1.0, (24, 50, 120, 34)),
                                  ("确认购买", 1.0, (190, 240, 90, 28))]
        eng._reward_ocr_reader = game.ocr
        with self.assertRaisesRegex(RuntimeError, "确认购买"):
            eng._auto_sell_reward_operator(cfg, "克莱门莎")
        self.assertEqual(game.keys, [])  # 不出售、不按ESC

    def test_no_detail_after_click_stops_without_esc_or_x(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        eng._reward_ocr_reader = lambda shot: []
        with self.assertRaisesRegex(RuntimeError, "没有确认是刚领到的奖励干员"):
            eng._auto_sell_reward_operator(cfg, "克莱门莎")
        self.assertEqual(game.keys, [])
        self.assertFalse(game.sold)

    def test_wrong_operator_detail_does_not_match_chosen_reward_and_never_sells(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        # 最强候选若点开是别的干员，OCR详情名不是刚领到的奖励名，绝不按X/ESC。
        eng._reward_ocr_reader = lambda shot: (
            [("诗怀雅", 0.99, (24, 50, 120, 34)),
             ("出售", 1.0, (130, 210, 70, 28))] if game.selection else [])
        with self.assertRaisesRegex(RuntimeError, "没有确认是刚领到的奖励干员"):
            eng._auto_sell_reward_operator(cfg, "克莱门莎")
        r = core.find_reward_operator_candidate(game.before, game.after)
        self.assertEqual(game.clicks, [(20 + r.x, 30 + r.y)])
        self.assertEqual(game.keys, [])
        self.assertFalse(game.sold)

    def test_candidate_polling_recovers_after_transient_animation_frames(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        normal_grab = game.grab
        # 模拟实拍：候选先正常，随后一帧金光跳到别处/消失，再恢复同一候选。
        sequence = [game.after.copy(), game.before.copy(), game.after.copy(),
                    game.after.copy(), game.after.copy()]
        def flaky_grab(bbox):
            if tuple(bbox) == (20, 30, 600, 160) and sequence:
                return sequence.pop(0).copy()
            return normal_grab(bbox)
        game.grab = flaky_grab
        eng._auto_sell_reward_operator(cfg, "新奖励干员")
        self.assertTrue(game.sold)
        self.assertEqual(game.keys, [ord("X")])
        self.assertTrue(any("连续3次候选一致" in x for x in logs))

    def test_reward_name_misread_but_detail_title_correct_still_sells(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        # 领奖选项OCR错读首字：膠尔赛思；点开详情OCR正确：缪尔赛思→应确认并出售。
        eng._reward_ocr_reader = lambda shot: (
            [("缪尔赛思", 0.999, (24, 50, 120, 34)),
             ("1486/1486", 0.99, (300, 150, 120, 30)),
             ("出售", 1.0, (130, 210, 70, 28))] if game.selection else [])
        eng._auto_sell_reward_operator(cfg, "膠尔赛思")
        self.assertEqual(game.keys, [ord("X")])
        self.assertTrue(game.sold)
        self.assertTrue(any("详情OCR确认「缪尔赛思」" in x for x in logs))

    def test_jian_detail_title_misread_but_context_keyword_confirms_and_sells(self):
        cfg = self._cfg()
        game = self._game()
        logs = []
        eng = self._engine(game, cfg, logs)
        # 详情大字仍可能把锏读成铜；但目标配置的盟约词出现且有出售按钮，可确认身份。
        eng._reward_ocr_reader = lambda shot: (
            [("铜", 0.90, (24, 50, 70, 34)),
             ("谢拉格", 0.99, (24, 76, 100, 24)),
             ("出售", 1.0, (130, 210, 70, 28))] if game.selection else [])
        eng._auto_sell_reward_operator(cfg, "锏", "卡西米尔, 谢拉格, 莱塔尼亚")
        self.assertEqual(game.keys, [ord("X")])
        self.assertTrue(game.sold)
        self.assertTrue(any("盟约词「谢拉格」确认是所选奖励「锏」" in x for x in logs))

    def test_config_allows_reward_auto_sell_and_old_elite_sell_together(self):
        cfg = self._cfg(templates=["dummy.png"], template_enabled=[True])
        cfg.reward_enabled = False
        with self.assertRaisesRegex(ValueError, "需要同时开启"):
            cfg.validate()
        cfg.reward_enabled = True
        cfg.template_elite_sell = [True]
        cfg.template_bodies = ["dummy_body.png"]
        cfg.validate()  # v15: 两功能可同时开启，按先奖励干员、后模板精锐顺序卖
        cfg.template_elite_sell = [False]
        cfg.bench_region_left = cfg.bench_region_top = None
        cfg.bench_region_width = cfg.bench_region_height = None
        with self.assertRaisesRegex(ValueError, "请先标定「备战区区域」"):
            cfg.validate()

    def test_config_roundtrip_defaults_false_and_persists_true(self):
        self.assertFalse(core.ClickerConfig().reward_auto_sell)
        self.assertFalse(core.ClickerConfig.from_dict({}).reward_auto_sell)
        cfg = core.ClickerConfig.from_dict({"reward_auto_sell": True})
        self.assertTrue(cfg.reward_auto_sell)
        self.assertTrue(cfg.to_dict()["reward_auto_sell"])

    def test_same_name_reward_detection_prevents_double_selling_merged_elite(self):
        # 奖励OCR若漏首字，仍应与同名合成的模板精锐识别为同一名干员。
        self.assertTrue(core.same_reward_operator_name("械师", "机械师"))
        self.assertTrue(core.same_reward_operator_name("诗怀雅", "诗怀雅"))
        self.assertFalse(core.same_reward_operator_name("克莱门莎", "诗怀雅"))
        self.assertFalse(core.same_reward_operator_name("", "诗怀雅"))

    def test_ui_checkbox_defaults_off_and_persists_independently(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with patch.object(auto_clicker, "app_dir", return_value=tmp):
                root = tk.Tk(); root.withdraw()
                try:
                    app = auto_clicker.AutoClickerApp(root)
                    self.assertFalse(app.var_reward_auto_sell.get())
                    label = str(app.chk_reward_auto_sell.cget("text"))
                    self.assertIn("自动卖出奖励干员", label)
                    self.assertIn("可与精锐后再卖同时开启", label)
                    self.assertFalse(app._read_config_from_ui().reward_auto_sell)
                    app.var_reward_auto_sell.set(True)
                    self.assertTrue(app._read_config_from_ui().reward_auto_sell)
                    self.assertTrue(app._save_config_silent())
                    raw = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
                    self.assertIs(raw["reward_auto_sell"], True)
                finally:
                    app._closing = True
                    root.destroy()
                root2 = tk.Tk(); root2.withdraw()
                try:
                    app2 = auto_clicker.AutoClickerApp(root2)
                    self.assertTrue(app2.var_reward_auto_sell.get())
                    self.assertTrue(app2._read_config_from_ui().reward_auto_sell)
                finally:
                    app2._closing = True
                    root2.destroy()

    def test_combined_capture_reuses_one_wide_grab_without_slowing_shop_loop(self):
        cfg = self._cfg(
            click_x=10, click_y=10,
            region_left=0, region_top=100, region_width=600, region_height=160,
            bench_region_left=100, bench_region_top=20,
            bench_region_width=400, bench_region_height=100,
        )
        # _cfg 原先把宽600的检测区域也当备战区；这里用专门的真实布局覆盖。
        full = np.zeros((240, 600, 3), dtype=np.uint8)
        full[:, :, 0] = np.arange(600, dtype=np.uint8)[None, :]
        full[:, :, 1] = np.arange(240, dtype=np.uint8)[:, None]
        class GrabOnce:
            def __init__(self):
                self.calls = []
            def grab(self, bbox):
                self.calls.append(tuple(bbox))
                l, t, w, h = bbox
                # 屏幕原点(20,30)，本次union左上角=(20,50)，相对union(0,0)。
                return full[t - 50:t - 50 + h, l - 20:l - 20 + w].copy()
        backend = GrabOnce()
        eng = core.Engine(cfg, backend)
        region = (20, 130, 600, 160)
        shot, snapshot = eng._grab_shop_with_reward_baseline(cfg, region, (20, 30))
        self.assertEqual(backend.calls, [(20, 50, 600, 240)])  # 只调用一次grab
        self.assertEqual(shot.shape, (160, 600, 3))
        self.assertTrue(np.array_equal(shot, full[80:240, :, :]))
        self.assertIsNotNone(snapshot)
        bench_bbox, base = snapshot
        self.assertEqual(bench_bbox, (120, 50, 400, 100))
        self.assertEqual(base.shape, (100, 400, 3))
        self.assertTrue(np.array_equal(base, full[0:100, 100:500, :]))


if __name__ == "__main__":
    unittest.main()
