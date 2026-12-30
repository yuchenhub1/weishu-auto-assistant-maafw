"""实验版：晋升奖励三选一用 MaaOCR 读干员名，优先于模板分数。"""
from __future__ import annotations

import sys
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

FIX = ROOT / "tests" / "fixtures"


class _RewardBackend:
    def __init__(self, shot):
        self.shot = shot.copy()
        self.clicks = []
        self.ocr_screens = []

    def is_foreground(self, title):
        return True

    def grab(self, bbox):
        return self.shot

    def click(self, x, y):
        self.clicks.append((x, y))
        if len(self.clicks) >= 2:
            self.shot[:] = 0


class RewardOcrNameTests(unittest.TestCase):
    def setUp(self):
        self.none = np.array(Image.open(FIX / "reward_none_region.jpg").convert("RGB"))
        self.target = np.array(Image.open(FIX / "reward_target_region.jpg").convert("RGB"))
        self.momwang = core.load_template(FIX / "reward_target_momwang_template.png")
        self.cfg = core.ClickerConfig(foreground_only=False, click_interval_ms=1,
                                      reward_confirm_delay_ms=0)
        self.region = (207, 915, self.none.shape[1], self.none.shape[0])
        self.none_hits = [
            ("酒神", 1.0, (972, 292, 66, 36)),
            ("帕拉斯", 0.996, (1263, 289, 101, 39)),
            ("史尔特尔", 1.0, (1561, 291, 127, 37)),
        ]

    def test_map_three_real_ocr_boxes_to_correct_options_and_labels(self):
        centers = core.find_reward_option_centers(self.none)
        mapped = core.map_reward_ocr_names(
            centers, self.none_hits, ["酒神", "帕拉斯", "史尔特尔"])
        self.assertEqual([x[0] for x in mapped], ["酒神", "帕拉斯", "史尔特尔"])
        self.assertAlmostEqual(mapped[1][1], 0.996)
        self.assertEqual(mapped[0][1], 1.0)

    def test_name_normalization_fuzzy_prefix_suffix_and_single_char_safety(self):
        self.assertEqual(core.normalize_reward_ocr_name(" Miss. Christine "), "misschristine")
        centers = core.find_reward_option_centers(self.none)
        hits = [
            ("入迷迭香", 0.98, (970, 292, 130, 36)),        # 真实录屏里OCR多一前缀
            ("水风絮", 0.95, (1260, 290, 108, 38)),         # 多一前缀
            ("多余", 0.99, (1560, 291, 100, 37)),           # 单字名“余”不能被模糊匹配
        ]
        mapped = core.map_reward_ocr_names(centers, hits, ["迷迭香", "风絮", "余"])
        self.assertEqual(mapped[0][0], "迷迭香")
        self.assertEqual(mapped[1][0], "风絮")
        self.assertIsNone(mapped[2])

    def test_low_confidence_trait_words_and_far_boxes_are_ignored(self):
        centers = core.find_reward_option_centers(self.none)
        hits = [
            ("帕拉斯", 0.79, (1263, 289, 101, 39)),         # 置信度不足
            ("维多利亚", 1.0, (920, 245, 140, 30)),           # 已配置词之外
            ("酒神", 1.0, (20, 20, 60, 30)),                 # 位置不在三选一卡片
        ]
        mapped = core.map_reward_ocr_names(centers, hits, ["帕拉斯", "酒神"])
        self.assertEqual(mapped, [None, None, None])

    def test_jian_misread_as_tong_is_recovered_by_configured_context_keywords(self):
        # 评论反馈实拍：奖励选项把锏读成铜，但同一张卡的盟约词仍清晰。
        # 锏模板即使当前没启用，它的OCR辅助词也应能帮助认回正式名。
        centers = core.find_reward_option_centers(self.none)
        hits = [
            ("卡西米尔", 0.999, (990, 163, 141, 33)),
            ("谢拉格", 1.0, (995, 194, 118, 35)),
            ("梁莱塔尼亚", 0.821, (989, 227, 142, 35)),
            ("铜", 0.92, (1038, 292, 39, 37)),
            ("帕拉斯", 0.996, (1263, 289, 101, 39)),
            ("史尔特尔", 1.0, (1561, 291, 127, 37)),
        ]
        ctx = core.map_reward_ocr_keyword_names(
            centers, hits, [("锏", "卡西米尔, 谢拉格, 莱塔尼亚")])
        self.assertIsNotNone(ctx[0])
        self.assertEqual(ctx[0][0], "锏")
        self.assertIn("谢拉格", ctx[0][2])
        self.assertIsNone(ctx[1])
        self.assertIsNone(ctx[2])

        cfg = core.ClickerConfig(
            foreground_only=False, click_interval_ms=1, reward_confirm_delay_ms=0,
            reward_auto_sell=True,
            templates=["fake0.png", "fake1.png", "fake2.png"],
            template_names=["酒神", "帕拉斯", "锏"],
            template_ocr_keywords=["", "", "卡西米尔, 谢拉格, 莱塔尼亚"],
        )
        backend = _RewardBackend(self.none)
        logs = []
        eng = core.Engine(cfg, backend, log_callback=logs.append)
        with patch.object(eng, "_auto_sell_reward_operator") as sell:
            handled = eng._handle_reward_screen(
                cfg, self.none, self.region, [], [], reward_ocr_reader=lambda shot: hits)
        self.assertTrue(handled)
        zx, zy = centers[0]
        expected = (self.region[0] + zx - 62, self.region[1] + zy + 264)
        self.assertEqual(backend.clicks, [expected, expected])
        self.assertTrue(any("OCR盟约词确认选项" in line and "第1个=锏" in line for line in logs))
        # 自动卖出必须拿到还原后的正式名「锏」和它的盟约词，不能拿误读的「铜」去核对详情。
        sell.assert_called_once()
        self.assertEqual(sell.call_args.args[0], cfg)
        self.assertEqual(sell.call_args.args[1], "锏")
        self.assertIn("谢拉格", sell.call_args.args[2])

    def test_ocr_name_target_overrides_low_template_score_and_clicks_middle_card(self):
        backend = _RewardBackend(self.none)
        logs = []
        eng = core.Engine(self.cfg, backend, log_callback=logs.append)
        handled = eng._handle_reward_screen(
            self.cfg, self.none, self.region, [self.momwang], ["帕拉斯"],
            [], [], reward_ocr_reader=lambda shot: self.none_hits,
        )
        self.assertTrue(handled)
        centers = core.find_reward_option_centers(self.none)
        zx, zy = centers[1]
        expected = (self.region[0] + zx - 62, self.region[1] + zy + 264)
        self.assertEqual(backend.clicks, [expected, expected])
        self.assertTrue(any("MaaOCR 认到干员名" in line and "帕拉斯" in line for line in logs))
        self.assertTrue(any("优先选启用目标「帕拉斯」（MaaOCR 名字" in line for line in logs))

    def test_ocr_exclusion_overrides_target_name_and_picks_next_allowed_left(self):
        backend = _RewardBackend(self.none)
        logs = []
        eng = core.Engine(self.cfg, backend, log_callback=logs.append)
        # 用户同时启用“帕拉斯”为目标又把它放排除名单：排除必须优先。
        handled = eng._handle_reward_screen(
            self.cfg, self.none, self.region, [self.momwang], ["帕拉斯"],
            [self.momwang], ["帕拉斯"],
            reward_ocr_reader=lambda shot: self.none_hits,
        )
        self.assertTrue(handled)
        centers = core.find_reward_option_centers(self.none)
        zx, zy = centers[0]  # 左边的酒神没被排除
        expected = (self.region[0] + zx - 62, self.region[1] + zy + 264)
        self.assertEqual(backend.clicks, [expected, expected])
        self.assertTrue(any("OCR 名字「帕拉斯」命中排除干员" in line for line in logs))
        self.assertTrue(any("MaaOCR 认到干员名" in line for line in logs))

    def test_all_three_names_excluded_by_ocr_blocks_without_click(self):
        backend = _RewardBackend(self.none)
        logs = []
        eng = core.Engine(self.cfg, backend, log_callback=logs.append)
        with self.assertRaises(core.RewardOptionsExcluded):
            eng._handle_reward_screen(
                self.cfg, self.none, self.region, [], [],
                [self.momwang] * 3, ["酒神", "帕拉斯", "史尔特尔"],
                reward_ocr_reader=lambda shot: self.none_hits,
            )
        self.assertEqual(backend.clicks, [])
        self.assertEqual(sum("OCR 名字" in line and "命中排除干员" in line for line in logs), 3)

    def test_ocr_exception_falls_back_to_existing_template_selection(self):
        backend = _RewardBackend(self.target)
        logs = []
        eng = core.Engine(self.cfg, backend, log_callback=logs.append)

        def broken(shot):
            raise RuntimeError("OCR模型临时异常")

        handled = eng._handle_reward_screen(
            self.cfg, self.target, self.region, [self.momwang], ["魔王"],
            reward_ocr_reader=broken,
        )
        self.assertTrue(handled)
        m = core.best_match(self.target, [self.momwang])
        expected = (self.region[0] + m.center[0], self.region[1] + m.center[1])
        self.assertEqual(backend.clicks, [expected, expected])
        self.assertTrue(any("MaaOCR 认名字失败，继续用模板分数" in line for line in logs))

    def test_engine_returning_no_match_keeps_old_default_leftmost(self):
        backend = _RewardBackend(self.none)
        logs = []
        eng = core.Engine(self.cfg, backend, log_callback=logs.append)
        handled = eng._handle_reward_screen(
            self.cfg, self.none, self.region, [], [],
            reward_ocr_reader=lambda shot: [("维多利亚", 1.0, (920, 245, 146, 35))],
        )
        self.assertTrue(handled)
        centers = core.find_reward_option_centers(self.none)
        zx, zy = centers[0]
        expected = (self.region[0] + zx - 62, self.region[1] + zy + 264)
        self.assertEqual(backend.clicks, [expected, expected])
        self.assertTrue(any("没有读到已配置的干员名" in line for line in logs))

    @unittest.skipUnless((ROOT / "maafw_lab" / "runtime" / "maa" / "bin" / "MaaFramework.dll").is_file(),
                         "本机没有 MaaFW 实验运行库")
    def test_real_maafw_ocr_reads_both_real_reward_name_sets(self):
        from maa_money_ocr import MaaMoneyOCR
        hwnd = next(h for h, _title in winapi.enum_visible_windows())
        reader = MaaMoneyOCR(runtime_dir=ROOT / "maafw_lab" / "runtime", hwnd=hwnd)
        reader.wait_ready(30)  # 若之前没start，这里返回False；直接同步读也行
        for image, expected in [
            (self.none, ["酒神", "帕拉斯", "史尔特尔"]),
            (self.target, ["魔王", "引星棘刺", "真言"]),
        ]:
            hits = reader.recognize_texts(image)
            centers = core.find_reward_option_centers(image)
            mapped = core.map_reward_ocr_names(centers, hits, expected)
            self.assertEqual([x[0] if x else None for x in mapped], expected)
            self.assertTrue(all(x and x[1] >= 0.99 for x in mapped))


if __name__ == "__main__":
    unittest.main()
