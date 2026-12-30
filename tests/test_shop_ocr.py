"""实验版：商店识别直接使用 MaaOCR 名字，不再用卡面模板分数。"""
from __future__ import annotations

import sys
import tempfile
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

ORIGIN = (100, 200)
BASE = (110, 210)

# 2026-12-29 真实1920×1080录屏第64帧的OCR名字行（去掉顶部特性词）。
FRAME64_HITS = [
    ("远见", 0.955, (586, 166, 42, 32)),
    ("寻呼模块", 1.0, (390, 1008, 122, 48)),
    ("远见", 0.973, (608, 978, 64, 22)),
    ("凯瑟琳", 1.0, (604, 1012, 104, 40)),
    ("Miss.Christine", 1.0, (842, 1018, 152, 30)),
    ("入迷迭香", 0.983, (1036, 1018, 98, 30)),
    ("水风絮", 0.801, (1244, 1005, 84, 51)),
    ("$远见", 0.976, (1460, 974, 70, 28)),
    ("妮芙", 0.999, (1476, 1018, 66, 30)),
]


class ShopOcrMatchTests(unittest.TestCase):
    def test_operator_keyword_map_keeps_unfiltered_template_indices(self):
        # 实拍日志：模板顺序为 干员A、干员B、装备C、装备D、干员E(雪猎)、干员F(诗怀雅)。
        # MatchResult.template_index=4/5 时，旧代码用只含4个干员的词表[4]/[5]取值→
        # list index out of range，买后立即卖整段被跳过。映射必须保留原局部下标。
        all_enabled_keywords = ["卡西米尔", "谢拉格", "", "", "雪猎关键词", "诗怀雅关键词"]
        mapped = core.map_enabled_operator_keywords(all_enabled_keywords, [0, 1, 4, 5])
        self.assertEqual(mapped[4], "雪猎关键词")
        self.assertEqual(mapped[5], "诗怀雅关键词")
        self.assertNotIn(2, mapped)
        self.assertNotIn(3, mapped)
        self.assertEqual(mapped.get(2, ""), "")

    def test_real_frame_hits_match_six_names_and_reject_trait_decoys(self):
        labels = ["寻呼模块", "凯瑟琳", "Miss.Christine", "迷迭香", "风絮", "妮芙", "远见", "炎"]
        results = core.match_shop_ocr_cards(FRAME64_HITS, labels)
        matched = [(labels[i], r.ocr_text, r.score, r.center)
                   for i, r in enumerate(results) if r.template_index >= 0]
        self.assertEqual([x[0] for x in matched], labels[:6])
        self.assertEqual([x[1] for x in matched], ["寻呼模块", "凯瑟琳", "Miss.Christine", "入迷迭香", "水风絮", "妮芙"])
        self.assertAlmostEqual(matched[4][2], 0.801)
        # 顶部特性远见/炎绝不能被当作干员名；否则配置单字/特性同名会误买。
        self.assertLess(results[6].score, 0.75)
        self.assertEqual(results[7].template_index, -1)

    def test_center_is_ocr_text_box_center_and_no_template_pixels_required(self):
        results = core.match_shop_ocr_cards(
            [("帕拉斯", 0.997, (1263, 289, 101, 39))], ["帕拉斯"])
        r = results[0]
        self.assertEqual(r.template_index, 0)
        self.assertEqual(r.center, (1263 + 101 // 2, 289 + 39 // 2))
        self.assertEqual(r.ocr_text, "帕拉斯")
        self.assertEqual((r.template_width, r.template_height), (0, 0))

    def test_suffix_noise_single_char_safety_and_confidence_gate(self):
        labels = ["迷迭香", "风絮", "遥", "余", "忍冬"]
        hits = [
            ("入迷迭香", 0.98, (100, 100, 130, 40)),
            ("水风絮", 0.80, (300, 100, 100, 40)),
            ("N遥", 0.90, (500, 100, 70, 40)),
            ("多余", 0.99, (700, 100, 70, 40)),       # 单字名余不能子串模糊
            ("么忍冬", 0.79, (900, 100, 100, 40)),
            ("米泥美", 0.74, (1100, 100, 70, 40)),    # 置信度不足
        ]
        results = core.match_shop_ocr_cards(hits, labels)
        self.assertEqual([r.template_index for r in results], [0, 1, 2, -1, 4])
        self.assertAlmostEqual(results[4].score, 0.79)

    def test_single_character_names_use_lower_threshold_and_accept_noisy_prefix(self):
        # 2026-12-29 22:52 录屏：锏真正出现时OCR置信度只有0.499~0.821，旧门槛0.75
        # 会完全认不出。单字候选下探到0.50，但不允许双字名降门槛。
        hits = [
            ("锏", 0.566, (1307, 273, 39, 37)),
            ("N遥", 0.683, (1229, 270, 58, 51)),
            ("山", 0.65, (100, 270, 42, 37)),
            ("锏", 0.499, (500, 270, 39, 37)),
            ("逻冬斯", 0.74, (700, 270, 103, 37)),
        ]
        labels = ["锏", "遥", "山", "逻各斯"]
        results = core.match_shop_ocr_cards(hits, labels)
        self.assertEqual([r.template_index for r in results], [0, 1, 2, -1])
        self.assertAlmostEqual(results[0].score, 0.566)
        self.assertAlmostEqual(results[1].score, 0.683)
        # 同一模板有多个候选（0.566和0.499）时取置信度更高且过门槛的那个。
        self.assertEqual(results[1].ocr_text, "N遥")

    def test_footer_lines_under_a_real_name_do_not_discard_it(self):
        # 2026-12-29 23:17新录屏：锏=0.694分/h35；下面英文卡脚注OCR=0.858分/h26。
        # v6的0.70字高比例仍被0.74的脚注误当“另一行人名”而把真正的锏丢弃。
        # 脚注是CLOSURE/SOPL系ASCII噪声，与上方特性词/其它干员名不同，必须跳过。
        for footer in ["CLOsURE × s0PL", "CLOsuRE × s0PL", "CL05URE × s0PL", "CLosuRE × SPL"]:
            results = core.match_shop_ocr_cards([
                ("锏", 0.694, (1534, 259, 34, 35)),
                (footer, 0.858, (1542, 309, 101, 26)),
            ], ["锏"])
            self.assertEqual(results[0].template_index, 0, footer)
            self.assertEqual(results[0].ocr_text, "锏")
            self.assertEqual(results[0].center, (1551, 276))

    def test_footer_does_not_disable_trait_word_rejection(self):
        # 上面一行“远见”特性、下面真正名字是“凯瑟琳”：顶部候选必须仍被拒绝。
        hits = [
            ("远见", 0.98, (608, 0, 64, 22)),
            ("凯瑟琳", 1.0, (604, 41, 104, 40)),
            ("CLOSURE × SOPL", 1.0, (604, 100, 100, 25)),
        ]
        results = core.match_shop_ocr_cards(hits, ["远见", "凯瑟琳"])
        self.assertEqual(results[0].template_index, -1)
        self.assertEqual(results[1].template_index, 1)

    def test_context_keywords_recover_copper_misread_as_jian(self):
        # 2026-12-29 23:34录屏 t=5.75s：锏字被OCR读成“铜”仅0.582分，但同一张卡
        # 上方三个盟约词清晰：卡西米尔1.0、谢拉格1.0、梁莱塔尼亚0.821（多一前缀字）。
        hits = [
            ("卡西米尔", 0.999, (1495, 163, 141, 33)),
            ("谢拉格", 1.0, (1495, 194, 118, 35)),
            ("梁莱塔尼亚", 0.821, (1495, 227, 142, 35)),
            ("铜", 0.582, (1546, 272, 35, 37)),
            ("CLOSURE × 50PL", 0.848, (1553, 323, 109, 27)),
        ]
        r = core.match_shop_ocr_cards(
            hits, ["锏"], template_keywords=["卡西米尔,谢拉格,莱塔尼亚"])[0]
        self.assertEqual(r.template_index, 0)
        self.assertEqual(r.ocr_source, "context")
        self.assertEqual(r.ocr_text, "铜")
        self.assertEqual(r.center, (1563, 290))
        self.assertAlmostEqual(r.score, 0.821)
        self.assertEqual(r.ocr_context, "卡西米尔、谢拉格、莱塔尼亚")

    def test_context_keywords_require_all_words_in_same_card_column(self):
        complete = [
            ("卡西米尔", 1.0, (1495, 163, 141, 33)),
            ("谢拉格", 1.0, (1495, 194, 118, 35)),
            ("梁莱塔尼亚", .86, (1495, 227, 142, 35)),
            ("铜", .58, (1546, 272, 35, 37)),
        ]
        kw = ["卡西米尔,谢拉格,莱塔尼亚"]
        self.assertEqual(core.match_shop_ocr_cards(complete, ["锏"], template_keywords=kw)[0].template_index, 0)
        # 少一个词 -> 不用盟约猜。
        self.assertEqual(core.match_shop_ocr_cards(complete[:2]+complete[3:], ["锏"], template_keywords=kw)[0].template_index, -1)
        # 三个词分属不同列（x中心差约300px）-> 不是同一张卡。
        spread = [
            ("卡西米尔", 1.0, (1495, 163, 141, 33)),
            ("谢拉格", 1.0, (1190, 194, 118, 35)),
            ("梁莱塔尼亚", .86, (895, 227, 142, 35)),
            ("铜", .58, (1546, 272, 35, 37)),
        ]
        self.assertEqual(core.match_shop_ocr_cards(spread, ["锏"], template_keywords=kw)[0].template_index, -1)
        # 一个关键词低于0.75门槛 -> 不可信，不猜。
        low = list(complete)
        low[2] = ("梁莱塔尼亚", .74, (1495, 227, 142, 35))
        self.assertEqual(core.match_shop_ocr_cards(low, ["锏"], template_keywords=kw)[0].template_index, -1)

    def test_name_plus_context_same_frame_marks_dual_confirmation(self):
        hits = [
            ("卡西米尔", 1.0, (1497, 159, 135, 28)),
            ("谢拉格", 1.0, (1495, 188, 116, 34)),
            ("黑莱塔尼亚", .864, (1495, 218, 142, 41)),
            ("锏", .856, (1546, 264, 35, 37)),
        ]
        r = core.match_shop_ocr_cards(
            hits, ["锏"], template_keywords=["卡西米尔,谢拉格,莱塔尼亚"])[0]
        self.assertEqual(r.ocr_source, "name+context")
        self.assertEqual(r.ocr_text, "锏")
        self.assertEqual(r.center, (1563, 282))
        self.assertEqual(r.ocr_context, "卡西米尔、谢拉格、莱塔尼亚")
        self.assertAlmostEqual(r.score, 0.864)
        # 不配置盟约词时行为完全不变，仍是纯名字命中。
        plain = core.match_shop_ocr_cards(hits, ["锏"])[0]
        self.assertEqual(plain.ocr_source, "name")
        self.assertEqual(plain.ocr_context, "")

    def test_context_only_when_name_unreadable_predicts_click_point(self):
        hits = [
            ("卡西米尔", 1.0, (1497, 159, 135, 28)),
            ("谢拉格", 1.0, (1495, 188, 116, 34)),
            ("黑莱塔尼亚", .864, (1495, 218, 142, 41)),
        ]
        r = core.match_shop_ocr_cards(hits, ["锏"], template_keywords="卡西米尔;谢拉格;莱塔尼亚")[0]
        self.assertEqual(r.ocr_source, "context")
        self.assertEqual(r.ocr_text, "")
        self.assertEqual(r.center, (1561, 284))

    def test_single_keyword_can_be_an_alias_without_renaming(self):
        hits = [("铜", .82, (1546, 272, 35, 37))]
        r = core.match_shop_ocr_cards(hits, ["锏"], template_keywords=["铜"])[0]
        self.assertEqual(r.template_index, 0)
        self.assertEqual(r.ocr_source, "context")
        self.assertEqual(r.ocr_text, "铜")
        self.assertEqual(r.center, (1563, 290))

    def test_keyword_config_roundtrip_and_parse(self):
        cfg = core.ClickerConfig.from_dict({"template_ocr_keywords": ["卡西米尔,谢拉格,莱塔尼亚", ""]})
        self.assertEqual(cfg.template_ocr_keywords, ["卡西米尔,谢拉格,莱塔尼亚", ""])
        self.assertEqual(core.parse_ocr_keywords("卡西米尔，谢拉格、莱塔尼亚; 卡西米尔 "),
                         ["卡西米尔", "谢拉格", "莱塔尼亚"])

    def test_duplicate_hits_choose_highest_confidence(self):
        results = core.match_shop_ocr_cards([
            ("凯瑟琳", 0.82, (100, 100, 100, 40)),
            ("凯瑟琳", 0.96, (400, 100, 100, 40)),
        ], ["凯瑟琳"])
        self.assertEqual(results[0].score, 0.96)
        self.assertEqual(results[0].center, (450, 120))

    @unittest.skipUnless((ROOT / "maafw_lab" / "runtime" / "maa" / "bin" / "MaaFramework.dll").is_file(),
                         "本机没有 MaaFW 实验运行库")
    def test_real_maafw_ocr_reads_all_shop_names_from_frame64(self):
        from maa_money_ocr import MaaMoneyOCR
        hwnd = next(h for h, _title in winapi.enum_visible_windows())
        reader = MaaMoneyOCR(runtime_dir=ROOT / "maafw_lab" / "runtime", hwnd=hwnd)
        frame = np.array(Image.open(ROOT / "maafw_lab" / "samples" / "full_64.jpg").convert("RGB"))
        hits = reader.recognize_texts(np.ascontiguousarray(frame[970:1065, :]))
        labels = ["寻呼模块", "凯瑟琳", "Miss.Christine", "迷迭香", "风絮", "妮芙", "远见"]
        results = core.match_shop_ocr_cards(hits, labels)
        self.assertEqual([r.template_index for r in results], [0, 1, 2, 3, 4, 5, -1])
        self.assertTrue(all(r.score >= core.SHOP_OCR_NAME_MIN_CONFIDENCE for r in results[:6]))


class _OcrShopGame:
    """模拟：点刷新后出现卡牌；OCR reader 返回给定文字框；点中名字框中心两次才买下。"""

    def __init__(self, hits, *, remove_after_clicks=True, dynamic_confidence=False):
        self.screen = np.zeros((300, 300, 3), dtype=np.uint8)
        self.hits = list(hits)
        self.visible = False
        self.clicks = []
        self.target_clicks = []
        self.base_clicks = 0
        self.remove_after_clicks = remove_after_clicks
        self.dynamic_confidence = dynamic_confidence
        self.ocr_visible_calls = 0

    @property
    def targets(self):
        return {(ORIGIN[0] + x + w // 2, ORIGIN[1] + y + h // 2)
                for _t, _s, (x, y, w, h) in self.hits}

    def grab(self, bbox):
        l, t, w, h = bbox
        return self.screen[t:t + h, l:l + w].copy()

    def click(self, x, y):
        self.clicks.append((x, y))
        if (x, y) == BASE:
            self.base_clicks += 1
            if self.base_clicks >= 1:
                self.visible = True
                self.screen[ORIGIN[1] + 1:ORIGIN[1] + 99, ORIGIN[0] + 1:ORIGIN[0] + 199] = 180
        elif self.visible and (x, y) in self.targets:
            self.target_clicks.append((x, y))
            if self.remove_after_clicks and len(self.target_clicks) >= 2:
                self.visible = False
                self.screen[:] = 0

    def ocr(self, shot):
        if not self.visible or not np.any(shot):
            return []
        self.ocr_visible_calls += 1
        out = list(self.hits)
        if self.dynamic_confidence and self.target_clicks:
            out = [(t, 0.76 if s > 0.80 else s, b) for t, s, b in out]
        return out

    def cursor_pos(self):
        return (500, 500)

    def client_origin(self, title):
        return ORIGIN if title == "MockGame" else None

    def client_size(self, title):
        # OCR实拍文字框坐标有1500+px；假窗口也要有相应的真实边界，才能配合
        # 生产代码的鼠标客户区安全校验（它的截图仍是300x300的裁剪素材）。
        return (2400, 1600) if title == "MockGame" else None

    def is_foreground(self, title):
        return title == "MockGame"

    def drag(self, *args, **kwargs):
        raise AssertionError("OCR shop buying must not drag")

    def key_tap(self, vk):
        raise AssertionError("OCR shop buying must not press keys")


class ShopOcrEngineTests(unittest.TestCase):
    def _config(self, tmp: Path, names, **overrides):
        images = []
        for i, _name in enumerate(names):
            p = tmp / f"tpl_{i}.png"
            Image.fromarray(np.full((60, 40, 3), 80 + i, dtype=np.uint8)).save(p)
            images.append(str(p))
        cfg = core.ClickerConfig(
            click_x=10, click_y=10, click_interval_ms=20, detect_interval_ms=10,
            templates=images, template_names=list(names), template_enabled=[True] * len(names),
            threshold=0.95, after_trigger_ms=20, offset_x=0, offset_y=0,
            region_left=0, region_top=0, region_width=200, region_height=100,
            relative_to_window=True, target_window="MockGame",
            foreground_only=True, corner_stop=False, single_trigger=True,
            verify_click=True, verify_delay_ms=20, stop_on_error=True,
            reward_enabled=False, hit_clicks=2,
        )
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    def _run_until(self, engine, predicate, timeout=2.0):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            if predicate(engine.snapshot()):
                return True
            time.sleep(0.005)
        return False

    def test_run_buys_by_ocr_name_and_never_calls_template_matching(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), ["迷迭香"])
            game = _OcrShopGame([("入迷迭香", 0.96, (60, 50, 100, 40))])
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append, shop_ocr_reader=game.ocr)
            with patch.object(core, "best_match", side_effect=AssertionError("must not use template match")), \
                    patch.object(core, "match_one", side_effect=AssertionError("must not verify by template")):
                eng.start()
                try:
                    self.assertTrue(self._run_until(eng, lambda s: len(game.target_clicks) >= 2, timeout=2.0))
                    self.assertGreaterEqual(eng.snapshot().hits, 1)
                finally:
                    eng.request_stop("test")
                    eng.join(timeout=2)
            snap = eng.snapshot()
            self.assertEqual(snap.last_error, "")
            self.assertEqual(len(game.target_clicks), 2)
            self.assertGreaterEqual(game.ocr_visible_calls, 2)  # 首次识别 + 复核
            self.assertTrue(any("不再用卡面模板匹配" in line for line in logs))
            self.assertTrue(any("命中 #1：MaaOCR 名字「入迷迭香」 → 目标「迷迭香」" in line
                                and "置信度 0.960" in line for line in logs))

    def test_single_trigger_not_reset_by_ocr_confidence_dip_or_box_jitter(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), ["迷迭香"])
            game = _OcrShopGame([("迷迭香", 0.96, (60, 50, 100, 40))],
                                remove_after_clicks=False, dynamic_confidence=True)
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append, shop_ocr_reader=game.ocr)
            eng.start()
            try:
                self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1, timeout=1.5))
                time.sleep(0.25)
                self.assertEqual(eng.snapshot().hits, 1)
                self.assertEqual(len(game.target_clicks), 2)
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)

    def test_ocr_failure_logs_once_and_never_clicks_card_or_crashes(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), ["迷迭香"], stop_on_error=True)
            game = _OcrShopGame([("迷迭香", 0.96, (60, 50, 100, 40))])

            def broken(_shot):
                if game.visible:
                    raise RuntimeError("OCR模型临时故障")
                return []

            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append, shop_ocr_reader=broken)
            eng.start()
            try:
                end = time.perf_counter() + 1.5
                while time.perf_counter() < end and not any("读取商店牌名失败" in x for x in logs):
                    time.sleep(0.01)
                time.sleep(0.08)
                self.assertEqual(eng.snapshot().hits, 0)
                self.assertEqual(game.target_clicks, [])
                self.assertEqual(sum("读取商店牌名失败" in x for x in logs), 1)
                self.assertTrue(eng.is_alive())
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)

    def test_engine_clicks_context_confirmed_card_without_second_ocr_wait(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), ["锏"],
                               template_ocr_keywords=["卡西米尔,谢拉格,莱塔尼亚"])
            hits = [
                ("卡西米尔", 0.999, (1495, 163, 141, 33)),
                ("谢拉格", 1.0, (1495, 194, 118, 35)),
                ("梁莱塔尼亚", 0.821, (1495, 227, 142, 35)),
                ("铜", 0.582, (1546, 272, 35, 37)),
                ("CLOSURE × 50PL", 0.848, (1553, 323, 109, 27)),
            ]
            game = _OcrShopGame(hits)
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append, shop_ocr_reader=game.ocr)
            with patch.object(core, "best_match", side_effect=AssertionError("must not use template match")):
                eng.start()
                try:
                    self.assertTrue(self._run_until(eng, lambda s: len(game.target_clicks) >= 2, timeout=2.0))
                finally:
                    eng.request_stop("test")
                    eng.join(timeout=2)
            expected = (ORIGIN[0] + 1546 + 35 // 2, ORIGIN[1] + 272 + 37 // 2)
            self.assertEqual(game.target_clicks, [expected, expected])
            self.assertEqual(game.ocr_visible_calls, 1)  # 不再等待250ms重读第二次
            self.assertTrue(any("MaaOCR 用盟约词" in x and "确认目标「锏」" in x
                                and "OCR名字原文「铜」" in x for x in logs))
            self.assertTrue(any("直接按OCR框中心" in x and "不再等待重读" in x for x in logs))

    def test_min_funds_uses_same_ocr_snapshot_to_choose_affordable_name(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(
                Path(d), ["诗怀雅", "酒神"], template_min_funds=[10, 30],
                money_region_left=0, money_region_top=0, money_region_width=40, money_region_height=40,
                money_templates=[f"dummy_{i}.png" for i in range(10)],
            )
            hits = [("诗怀雅", 0.95, (20, 50, 70, 30)),
                    ("酒神", 0.99, (120, 55, 60, 30))]
            game = _OcrShopGame(hits)
            logs = []
            money_calls = []

            def fake_money(_shot):
                money_calls.append(1)
                return 20, 0.99

            eng = core.Engine(cfg, game, log_callback=logs.append,
                              shop_ocr_reader=game.ocr, money_ocr_reader=fake_money)
            with patch.object(core, "best_match", side_effect=AssertionError("must not use template match")):
                eng.start()
                try:
                    self.assertTrue(self._run_until(eng, lambda s: len(game.target_clicks) >= 2, timeout=2.0))
                    self.assertGreaterEqual(eng.snapshot().hits, 1)
                finally:
                    eng.request_stop("test")
                    eng.join(timeout=2)
            expected = (ORIGIN[0] + 20 + 70 // 2, ORIGIN[1] + 50 + 30 // 2)
            self.assertEqual(game.target_clicks, [expected, expected])
            self.assertGreaterEqual(len(money_calls), 2)  # 初次读资金 + 复核资金
            self.assertTrue(any("跳过资金不足的「酒神」" in x and "改选「诗怀雅」" in x for x in logs))


if __name__ == "__main__":
    unittest.main()
