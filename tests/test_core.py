"""core.py / winapi.py 的离线测试（不需要真实游戏窗口）。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core  # noqa: E402
import winapi  # noqa: E402


# ---------------------------------------------------------------------------
# 假后端：一个 200x100 的小“屏幕”
# ---------------------------------------------------------------------------

BASE_SCREEN = (110, 210)
ORIGIN = (100, 200)


class FakeGame:
    """模拟“点刷新 → 有时会出现目标卡片 → 点卡片”的假游戏。"""

    def __init__(self, patch: np.ndarray, *, show_after: int = 3, auto_remove: bool = True):
        rng = np.random.default_rng(1234)
        self.screen = rng.integers(0, 255, size=(300, 300, 3), dtype=np.uint8)
        self.patch = patch.astype(np.uint8).copy()
        self.px, self.py = 50, 20              # patch 在截图（region）里的左上角
        self.show_after = show_after
        self.auto_remove = auto_remove
        self.visible = False
        self.used = False
        self.base_clicks = 0
        self.triggers: list[tuple[float, int, int]] = []
        self.events: list[tuple[float, int, int]] = []
        self.key_taps: list[tuple[float, int]] = []
        self.foreground = True
        self.origin = ORIGIN
        self._behind = rng.integers(0, 255, size=(300, 300, 3), dtype=np.uint8)
        self.cursor = (500, 500)

    @property
    def region(self):
        return (ORIGIN[0], ORIGIN[1], 200, 100)

    @property
    def base(self):
        return BASE_SCREEN

    @property
    def target_center(self):
        h, w = self.patch.shape[:2]
        return (ORIGIN[0] + self.px + w // 2, ORIGIN[1] + self.py + h // 2)

    def place(self):
        h, w = self.patch.shape[:2]
        self.screen[ORIGIN[1] + self.py:ORIGIN[1] + self.py + h,
                    ORIGIN[0] + self.px:ORIGIN[0] + self.px + w] = self.patch
        self.visible = True

    def remove(self):
        h, w = self.patch.shape[:2]
        self.screen[ORIGIN[1] + self.py:ORIGIN[1] + self.py + h,
                    ORIGIN[0] + self.px:ORIGIN[0] + self.px + w] = self._behind[
            ORIGIN[1] + self.py:ORIGIN[1] + self.py + h,
            ORIGIN[0] + self.px:ORIGIN[0] + self.px + w]
        self.visible = False

    # ---- Backend 接口 ----
    def grab(self, bbox):
        l, t, w, h = bbox
        return self.screen[t:t + h, l:l + w].copy()

    def click(self, x, y):
        now = time.perf_counter()
        self.events.append((now, x, y))
        if (x, y) == self.base:
            self.base_clicks += 1
            if not self.used and self.base_clicks >= self.show_after:
                self.used = True
                self.place()
        elif (x, y) == self.target_center and self.visible:
            self.triggers.append((now, x, y))
            if self.auto_remove:
                self.remove()

    def drag(self, x1, y1, x2, y2, **options):
        self.events.append((time.perf_counter(), x1, y1))

    def key_tap(self, vk):
        self.key_taps.append((time.perf_counter(), int(vk)))

    def cursor_pos(self):
        return self.cursor

    def client_origin(self, title_substring):
        if title_substring == "MockGame":
            return self.origin
        return None

    def client_size(self, title_substring):
        if title_substring == "MockGame":
            return (300, 300)
        return None

    def is_foreground(self, title_substring):
        return self.foreground and title_substring == "MockGame"


class TwoCardGame(FakeGame):
    """同一家商店里同时出现两张要买的牌（可以在不同位置）。"""

    def __init__(self, patch1: np.ndarray, patch2: np.ndarray):
        super().__init__(patch1)
        self.patch2 = patch2.astype(np.uint8).copy()
        self.px2, self.py2 = 110, 50
        h, w = self.patch2.shape[:2]
        t, l = ORIGIN[1] + self.py2, ORIGIN[0] + self.px2
        self._bg2 = self.screen[t:t + h, l:l + w].copy()
        self.visible2 = False
        self.triggers2: list[tuple[float, int, int]] = []

    @property
    def target_center2(self):
        h, w = self.patch2.shape[:2]
        return (ORIGIN[0] + self.px2 + w // 2, ORIGIN[1] + self.py2 + h // 2)

    def place(self):
        super().place()
        h, w = self.patch2.shape[:2]
        t, l = ORIGIN[1] + self.py2, ORIGIN[0] + self.px2
        self.screen[t:t + h, l:l + w] = self.patch2
        self.visible2 = True

    def click(self, x, y):
        if (x, y) == self.target_center2 and self.visible2:
            now = time.perf_counter()
            self.events.append((now, x, y))
            self.triggers2.append((now, x, y))
            h, w = self.patch2.shape[:2]
            t, l = ORIGIN[1] + self.py2, ORIGIN[0] + self.px2
            self.screen[t:t + h, l:l + w] = self._bg2
            self.visible2 = False
            return
        super().click(x, y)


class VanishingGame(FakeGame):
    """第一次检测时模板还在，但复核截图时商店已经刷新成别的牌了。"""

    def __init__(self, patch: np.ndarray):
        super().__init__(patch, auto_remove=False)
        self.used = True
        self.grabs = 0
        self.place()

    def grab(self, bbox):
        self.grabs += 1
        if self.grabs == 2:
            self.remove()
        return super().grab(bbox)


class AutoSellGame(FakeGame):
    """假游戏：买两次后在备战区出现本体；点本体再按 X 会把它卖掉。"""

    def __init__(self, shop_patch: np.ndarray, body_patch: np.ndarray):
        super().__init__(shop_patch, auto_remove=False)
        self.body = body_patch.astype(np.uint8).copy()
        # 本体在截图坐标（相对 200x100 的检测/备战区截图）的位置
        self.body_x, self.body_y = 130, 40
        self.body_visible = False
        self.body_clicks = 0
        self.sold = False
        self._body_bg = None

    @property
    def body_center(self):
        h, w = self.body.shape[:2]
        return (ORIGIN[0] + self.body_x + w // 2, ORIGIN[1] + self.body_y + h // 2)

    @property
    def select_point(self):
        # Engine 从 SIFT 中心向下偏 sell_select_offset_y（默认 80）再点击，避开上方装备槽。
        return (self.body_center[0], self.body_center[1] + 80)

    def place_body(self):
        h, w = self.body.shape[:2]
        l, t = ORIGIN[0] + self.body_x, ORIGIN[1] + self.body_y
        self._body_bg = self.screen[t:t + h, l:l + w].copy()
        self.screen[t:t + h, l:l + w] = self.body
        self.body_visible = True

    def remove_body(self):
        if not self.body_visible or self._body_bg is None:
            return
        h, w = self.body.shape[:2]
        l, t = ORIGIN[0] + self.body_x, ORIGIN[1] + self.body_y
        self.screen[t:t + h, l:l + w] = self._body_bg
        self.body_visible = False

    def click(self, x, y):
        if (x, y) == self.target_center and self.visible:
            super().click(x, y)          # 记录点击 + triggers（auto_remove=False，不会移走）
            if len(self.triggers) >= 2 and not self.body_visible:
                self.remove()            # 确认购买后再移走商店卡
                self.place_body()
            return
        # 引擎现在会从 SIFT 中心向下偏一点点击（避开装备槽），所以把可点击范围往下扩。
        if self.body_visible and (
                ORIGIN[0] + self.body_x <= x < ORIGIN[0] + self.body_x + self.body.shape[1]
                and ORIGIN[1] + self.body_y <= y < ORIGIN[1] + self.body_y + self.body.shape[0] + 120):
            self.body_clicks += 1
            self.events.append((time.perf_counter(), x, y))
            return
        super().click(x, y)

    def key_tap(self, vk):
        super().key_tap(vk)
        if int(vk) == ord("X") and self.body_visible:
            self.remove_body()
            self.sold = True


class CoinAutoSellGame(AutoSellGame):
    """假游戏：买到干员时会掉 N 枚金币；拖到刚买的干员身上才消失。"""

    def __init__(self, shop_patch: np.ndarray, body_patch: np.ndarray,
                 coin_patch: np.ndarray, num_coins: int = 2):
        super().__init__(shop_patch, body_patch)
        self.coin = coin_patch.astype(np.uint8).copy()
        self.num_coins = num_coins
        self.coin_spots = [(10, 55), (42, 62)]
        self.coin_visible = [False, False]
        self._coin_bgs = [None, None]
        self._coins_placed = False
        self.drags = []
        self.bad_drags = 0

    def _place_coins(self):
        if self._coins_placed or self.num_coins == 0:
            return
        self._coins_placed = True
        h, w = self.coin.shape[:2]
        for i in range(self.num_coins):
            x, y = self.coin_spots[i]
            l, t = ORIGIN[0] + x, ORIGIN[1] + y
            self._coin_bgs[i] = self.screen[t:t + h, l:l + w].copy()
            self.screen[t:t + h, l:l + w] = self.coin
            self.coin_visible[i] = True

    def click(self, x, y):
        super().click(x, y)
        if self.body_visible and not self._coins_placed:
            # 这是两次购买点击中的第二次：干员和金币一起出现。
            self._place_coins()

    def drag(self, x1, y1, x2, y2, **options):
        adjust = options.get("adjust_target")
        if adjust is not None:
            x2, y2 = adjust()
        self.drags.append((x1, y1, x2, y2, dict(options)))
        if not self.body_visible:
            return
        h, w = self.body.shape[:2]
        bx, by = ORIGIN[0] + self.body_x, ORIGIN[1] + self.body_y
        target_ok = (bx <= x2 < bx + w and by <= y2 < by + h)
        hc, wc = self.coin.shape[:2]
        for i in range(self.num_coins):
            if not self.coin_visible[i]:
                continue
            cx, cy = self.coin_spots[i]
            sx, sy = ORIGIN[0] + cx, ORIGIN[1] + cy
            if not (sx <= x1 < sx + wc and sy <= y1 < sy + hc):
                continue
            if not target_ok:
                self.bad_drags += 1
                return
            l, t = sx, sy
            self.screen[t:t + hc, l:l + wc] = self._coin_bgs[i]
            self.coin_visible[i] = False
            return
        self.bad_drags += 1

    def key_tap(self, vk):
        super().key_tap(vk)
        if int(vk) == ord("X") and self.body_visible:
            if any(self.coin_visible):
                self.bad_drags += 100     # 还有金币没使用就卖：测试会抓到


class ButtonSellGame(AutoSellGame):
    """键盘 X 不生效时，改点选中干员上方的黄色出售按钮。"""

    def __init__(self, shop_patch: np.ndarray, body_patch: np.ndarray):
        super().__init__(shop_patch, body_patch)
        self.button_point = (self.body_center[0], self.body_center[1] - 80)
        self.button_clicks = 0

    def key_tap(self, vk):
        self.key_taps.append((time.perf_counter(), int(vk)))

    def click(self, x, y):
        if (x, y) == self.button_point and self.body_visible:
            self.button_clicks += 1
            self.remove_body()
            self.sold = True
            return
        super().click(x, y)


class CoinDragSellGame(CoinAutoSellGame):
    """用币后点选中，干员会挪位；必须重新识别新位置再拖右下角才卖得掉。"""

    def __init__(self, shop_patch: np.ndarray, body_patch: np.ndarray,
                 coin_patch: np.ndarray, num_coins: int = 1):
        super().__init__(shop_patch, body_patch, coin_patch, num_coins=num_coins)
        self.sell_target = (ORIGIN[0] + int(round(300 * 0.926)),
                            ORIGIN[1] + int(round(300 * 0.854)))
        self.sell_drags = 0
        self.sell_drag_attempts = []
        self.shifted = False
        self.new_body_x = 60

    def click(self, x, y):
        super().click(x, y)
        if self.body_visible and not any(self.coin_visible) and not self.shifted:
            # 金币已用完，这次点击是选中干员：详情面板打开，干员本体挪到新位置。
            self.shifted = True
            self.remove_body()
            self.body_x = self.new_body_x
            self.place_body()

    def drag(self, x1, y1, x2, y2, **options):
        if not any(self.coin_visible):
            if not self.body_visible:
                return
            on_body = (
                ORIGIN[0] + self.body_x <= x1 < ORIGIN[0] + self.body_x + self.body.shape[1]
                and ORIGIN[1] + self.body_y <= y1 < ORIGIN[1] + self.body_y + self.body.shape[0] + 120
            )
            ok = on_body and (x2, y2) == self.sell_target
            self.sell_drag_attempts.append((x1, y1, x2, y2, ok))
            if ok:
                self.sell_drags += 1
                self.remove_body()
                self.sold = True
            return
        super().drag(x1, y1, x2, y2, **options)


class EliteSellGame(CoinAutoSellGame):
    """假游戏：同名干员买三次 → 出精锐奖励 → 领奖后出现在备战区 → 可被卖掉。"""

    def __init__(self, shop_patch, body_patch, coin_patch, num_coins=0):
        super().__init__(shop_patch, body_patch, coin_patch, num_coins=num_coins)
        self.purchases = 0
        self.reward_active = False
        self.reward_clicks = 0
        self.reward_shot = np.array(
            Image.open(ROOT / "tests" / "fixtures" / "reward_none_region.jpg").convert("RGB")
        )
        self.sold_at_purchases = None

    def client_size(self, title_substring):
        # 这个假场景的奖励选项坐标位于(1157,505)，给假窗口足够大的边界以验证
        # 真实生产后端会做的客户区范围检查；300x300的旧假窗口容不下奖励界面坐标。
        if title_substring == "MockGame":
            return (2000, 1200)
        return None

    def grab(self, bbox):
        if self.reward_active and tuple(bbox) == self.region:
            return self.reward_shot.copy()
        return super().grab(bbox)

    def click(self, x, y):
        if self.reward_active:
            # 精锐奖励界面：任意一次有效点击序列点两下后，界面消失并出现精锐干员。
            self.reward_clicks += 1
            if self.reward_clicks >= 2:
                self.reward_active = False
                self.place_body()
                self._place_coins()
            return
        if (x, y) == self.base:
            self.base_clicks += 1
            self.events.append((time.perf_counter(), x, y))
            if (not self.visible and not self.body_visible
                    and self.purchases < 3 and self.base_clicks >= 2):
                self.place()
            return
        if (x, y) == self.target_center and self.visible:
            now = time.perf_counter()
            self.triggers.append((now, x, y))
            self.events.append((now, x, y))
            if len(self.triggers) % 2 == 0:   # 连点两下才算买下一张
                self.remove()
                self.purchases += 1
                if self.purchases == 3:
                    self.reward_active = True
                    self.reward_clicks = 0
            return
        if self.body_visible:
            bx, by = ORIGIN[0] + self.body_x, ORIGIN[1] + self.body_y
            if (bx <= x < bx + self.body.shape[1]
                    and by <= y < by + self.body.shape[0] + 120):
                self.body_clicks += 1
                self.events.append((time.perf_counter(), x, y))
                return

    def key_tap(self, vk):
        super().key_tap(vk)
        if self.sold and self.sold_at_purchases is None:
            self.sold_at_purchases = self.purchases


def _make_patch(seed=42, h=12, w=16):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, size=(h, w, 3), dtype=np.uint8)


class CoreTests(unittest.TestCase):
    def test_parse_region_text(self):
        self.assertEqual(core.parse_region_text("1078, 1159, 1569, 306"), (1078, 1159, 1569, 306))
        self.assertEqual(core.parse_region_text(" 1，2；3 4 "), (1, 2, 3, 4))
        with self.assertRaises(ValueError):
            core.parse_region_text("")
        with self.assertRaises(ValueError):
            core.parse_region_text("1, 2, 3")
        with self.assertRaises(ValueError):
            core.parse_region_text("1, 2, -3, 4")

    def test_normalize_rect_any_corner_order(self):
        self.assertEqual(core.normalize_rect(100, 50, 20, 10), (20, 10, 80, 40))
        self.assertEqual(core.normalize_rect(20, 10, 100, 50), (20, 10, 80, 40))
        self.assertEqual(core.normalize_rect(100, 50, 20, 10), core.normalize_rect(20, 50, 100, 10))

    def test_match_one_best_match_and_score(self):
        patch = _make_patch()
        screen = np.random.default_rng(7).integers(0, 255, size=(100, 200, 3), dtype=np.uint8)
        screen[30:42, 70:86] = patch
        t = core.TemplateImage("x.png", patch)
        r = core.match_one(screen, t)
        self.assertGreater(r.score, 0.999)
        self.assertEqual((r.x, r.y), (70, 30))
        self.assertEqual(r.center, (78, 36))

        other = core.TemplateImage("other.png", _make_patch(seed=99))
        best = core.best_match(screen, [other, t])
        self.assertGreater(best.score, 0.999)
        self.assertEqual(best.template_index, 1)

    def test_match_skips_template_larger_than_region(self):
        screen = np.zeros((10, 10, 3), dtype=np.uint8)
        t = core.TemplateImage("big.png", _make_patch(h=30, w=30))
        self.assertEqual(core.match_one(screen, t).score, 0.0)
        self.assertEqual(core.best_match(screen, [t]).template_index, -1)

    def test_find_reward_option_centers_on_real_demo_screens(self):
        fixtures = ROOT / "tests" / "fixtures"
        target = np.array(Image.open(fixtures / "reward_target_region.jpg").convert("RGB"))
        none = np.array(Image.open(fixtures / "reward_none_region.jpg").convert("RGB"))
        target_centers = core.find_reward_option_centers(target)
        none_centers = core.find_reward_option_centers(none)
        self.assertEqual(len(target_centers), 3)
        self.assertEqual(len(none_centers), 3)
        self.assertLess(target_centers[0][0], target_centers[1][0])
        self.assertEqual(core.find_reward_option_centers(np.zeros((393, 1799, 3), np.uint8)), [])

    def test_reward_detector_rejects_ordinary_green_badges_false_positives(self):
        # 2026-12-27 群反馈：普通商店/队伍里成排的绿色等阶小标被旧版当成了
        # “0费晋升奖励”。奖励页必须恰好3个、等距、位于上方右侧；普通标记不能触发。
        rgb = tuple(int(v) for v in core.cv2.cvtColor(
            np.uint8([[[70, 230, 200]]]), core.cv2.COLOR_HSV2RGB)[0, 0])
        def make(centers, shape=(393, 1860, 3)):
            shot = np.zeros(shape, np.uint8)
            for cx, cy in centers:
                core.cv2.ellipse(shot, (cx, cy), (12, 14), 0, 0, 360, rgb, 4)
            return shot
        # 旧版“至少3个同一行”会接受的下方三连等阶标。
        self.assertEqual(core.find_reward_option_centers(
            make([(1000, 320), (1100, 321), (1200, 320)])), [])
        # 第一次群反馈的录像里误识别到4个：奖励三选一不可能有4个。
        self.assertEqual(core.find_reward_option_centers(
            make([(1119, 41), (1414, 42), (1709, 42), (1800, 42)])), [])
        # 在上方右侧但间距明显不等的三个绿点，也不是三张奖励卡。
        self.assertEqual(core.find_reward_option_centers(
            make([(1119, 41), (1320, 42), (1709, 42)])), [])
        # 真实的等距三选一布局应通过（合成正向样例，尺寸/位置仿 reward_none_region）。
        good = make([(1119, 41), (1414, 42), (1709, 42)])
        self.assertEqual([tuple(p) for p in core.find_reward_option_centers(good)],
                         [(1119, 41), (1414, 42), (1709, 42)])

    def test_verify_same_match_allows_refresh_glow_score_fade(self):
        # 22:31 视频 28.7s：诗怀雅刚刷新时 0.936；250ms 后光效渐暗只剩 0.844。
        # 旧复核要求仍 ≥ 0.88，于 29.0s 放弃并把这家店刷新掉。同模板允许降 0.10。
        fixtures = ROOT / "tests" / "fixtures"
        template = core.load_template(fixtures / "shi_huaiya_template.png")
        before = np.array(Image.open(fixtures / "miss_28_7_before_fade_region.jpg").convert("RGB"))
        after = np.array(Image.open(fixtures / "miss_28_7_after_fade_region.jpg").convert("RGB"))
        first = core.best_match(before, [template])
        check = core.best_match(after, [template])
        self.assertGreaterEqual(first.score, 0.88)
        self.assertLess(check.score, 0.88)
        self.assertTrue(core.verify_same_match(first, check, 0.88))
        self.assertFalse(core.verify_same_match(
            first, core.MatchResult(score=0.93, template_index=1), 0.88))
        self.assertFalse(core.verify_same_match(
            first, core.MatchResult(score=0.70, template_index=0), 0.88))

    def test_read_money_amount_from_real_regions(self):
        templates = core.load_money_digit_templates(
            [str(ROOT / "assets" / "money_digits" / f"{i}.png") for i in range(10)]
        )
        fixtures = ROOT / "tests" / "fixtures"
        for expected in (56, 9, 17, 38):
            arr = np.array(Image.open(fixtures / f"money_{expected}_region.png").convert("RGB"))
            got = core.read_money_amount(arr, templates, 0.80)
            self.assertIsNotNone(got)
            self.assertEqual(got[0], expected)
            self.assertGreaterEqual(got[1], 0.80)
        self.assertIsNone(core.read_money_amount(
            np.zeros((120, 320, 3), dtype=np.uint8), templates, 0.80))

    def test_template_kind_separates_operator_and_equipment(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name in ("op.png", "eq1.png", "eq2.png"):
                p = Path(d) / name
                Image.fromarray(_make_patch()).save(p)
                paths.append(str(p))
            cfg = core.ClickerConfig(
                click_x=1, click_y=2, templates=paths,
                template_enabled=[True, True, True],
                template_names=["干员", "装备1", "装备2"],
                template_kind=["operator", "equipment", "equipment"],
                threshold=0.85, region_left=0, region_top=0,
                region_width=100, region_height=100, relative_to_window=False,
            )
            self.assertEqual(cfg.operator_template_indices(), [0])
            self.assertEqual(cfg.equipment_template_indices(), [1, 2])
            cfg.validate()
            loaded = core.ClickerConfig.from_dict(cfg.to_dict())
            self.assertEqual(loaded.template_kind, ["operator", "equipment", "equipment"])
            self.assertEqual([loaded.template_kind_at(i) for i in range(3)],
                             ["operator", "equipment", "equipment"])

            # 没有 template_kind 的旧配置全部按干员模板处理。
            old = dict(cfg.to_dict())
            old.pop("template_kind")
            old_cfg = core.ClickerConfig.from_dict(old)
            self.assertEqual([old_cfg.template_kind_at(i) for i in range(3)],
                             ["operator", "operator", "operator"])

            # 装备模板不能进干员的卖牌/金币流程。
            bad = core.ClickerConfig.from_dict(cfg.to_dict())
            bad.template_auto_sell = [False, True, False]
            with self.assertRaises(ValueError):
                bad.validate()

    def test_elite_sell_config_requires_body_reward_and_allows_coins(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            tpl = tmp / "tpl.png"
            body = tmp / "body.png"
            Image.fromarray(_make_patch()).save(tpl)
            Image.fromarray(_make_patch(seed=77, h=48, w=48)).save(body)
            kwargs = dict(
                click_x=1, click_y=2, templates=[str(tpl)], template_bodies=[str(body)],
                template_elite_sell=[True], threshold=0.85, region_left=0, region_top=0,
                region_width=100, region_height=100, relative_to_window=False,
                bench_region_left=0, bench_region_top=0,
                bench_region_width=200, bench_region_height=100,
                coin_region_left=0, coin_region_top=0,
                coin_region_width=200, coin_region_height=100,
            )
            cfg = core.ClickerConfig(**kwargs)
            cfg.validate()
            self.assertEqual(cfg.elite_sell_template_indices(), [0])

            bad = core.ClickerConfig(**kwargs)
            bad.reward_enabled = False
            with self.assertRaisesRegex(ValueError, "精锐奖励"):
                bad.validate()
            bad = core.ClickerConfig(**kwargs)
            bad.template_bodies = [""]
            with self.assertRaisesRegex(ValueError, "本体模板"):
                bad.validate()
            bad = core.ClickerConfig(**kwargs)
            bad.template_auto_sell = [True]
            with self.assertRaisesRegex(ValueError, "不能同时"):
                bad.validate()

            # 「精锐后再卖」可以接「买后自动用金币」（诗怀雅：精锐+领奖→用币→卖）。
            coins = core.ClickerConfig(**kwargs)
            coins.template_use_coins = [True]
            coins.coin_templates = ["fake_coin.png"]
            coins.validate()
            self.assertIn(0, coins.use_coins_template_indices())

    def test_load_template_and_bad_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.png"
            Image.fromarray(_make_patch()).save(p)
            t = core.load_template(p)
            self.assertEqual((t.width, t.height), (16, 12))
            bad = Path(d) / "bad.png"
            bad.write_text("not an image", encoding="utf-8")
            with self.assertRaises(ValueError):
                core.load_template(bad)
            with self.assertRaises(FileNotFoundError):
                core.load_template(Path(d) / "missing.png")

    def test_config_roundtrip_and_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            cfg = core.ClickerConfig(
                click_x=12, click_y=34, click_interval_ms=120, templates=["t.png"],
                ui_font_scale=1.15,
                threshold=0.87, detect_interval_ms=90, after_trigger_ms=250,
                hit_clicks=1,
                offset_x=-2, offset_y=5, region_left=1, region_top=2, region_width=30,
                region_height=40, relative_to_window=False, target_window="X",
                hotkey_start="Ctrl+E", hotkey_stop="Space", foreground_only=False,
            )
            core.save_config_file(p, cfg)
            data = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(data["threshold"], 0.87)
            self.assertEqual(data["hit_clicks"], 1)
            self.assertEqual(data["ui_font_scale"], 1.15)
            loaded = core.load_config_file(p)
            self.assertEqual(loaded, cfg)
            # 未知字段忽略、缺字段用默认
            self.assertEqual(core.ClickerConfig.from_dict({"oops": 1}).threshold, 0.85)

        with self.assertRaises(ValueError):
            core.ClickerConfig().validate()  # 连空配置都不能直接跑

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.png"
            Image.fromarray(_make_patch()).save(p)
            good = core.ClickerConfig(
                click_x=1, click_y=2, templates=[str(p)], region_left=0, region_top=0,
                region_width=10, region_height=10, relative_to_window=False,
            )
            good.validate()
            bad = core.ClickerConfig.from_dict(good.to_dict())
            bad.threshold = 2
            with self.assertRaises(ValueError):
                bad.validate()
            bad = core.ClickerConfig.from_dict(good.to_dict())
            bad.hit_clicks = 0
            with self.assertRaises(ValueError):
                bad.validate()
            bad = core.ClickerConfig.from_dict(good.to_dict())
            bad.ui_font_scale = 1.8
            with self.assertRaises(ValueError):
                bad.validate()

    def test_template_enabled_roundtrip_and_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            cfg = core.ClickerConfig(
                click_x=10, click_y=20, templates=["a.png", "b.png"],
                template_enabled=[True, False], region_left=0, region_top=0,
                region_width=100, region_height=100, relative_to_window=False,
                template_names=["逻各斯", "锏"],
            )
            cfg.validate()
            self.assertEqual(cfg.enabled_template_indices(), [0])
            core.save_config_file(p, cfg)
            loaded = core.load_config_file(p)
            self.assertEqual(loaded.template_enabled, [True, False])
            self.assertEqual(loaded.template_names, ["逻各斯", "锏"])
            self.assertEqual(loaded.enabled_template_indices(), [0])

            # 旧配置没有 template_enabled 字段：默认所有模板都参与识别
            legacy_data = cfg.to_dict()
            legacy_data.pop("template_enabled")
            legacy_data.pop("template_names")
            legacy = core.ClickerConfig.from_dict(legacy_data)
            self.assertEqual(legacy.enabled_template_indices(), [0, 1])
            self.assertEqual(legacy.template_names, [])
            legacy.validate()

            cfg.template_enabled = [False, False]
            with self.assertRaises(ValueError):
                cfg.validate()

    def test_winapi_hotkey_parse_format(self):
        s = winapi.parse_hotkey("ctrl+shift+e")
        self.assertEqual(s.vk, ord("E"))
        self.assertEqual(s.mods, frozenset({"ctrl", "shift"}))
        self.assertEqual(winapi.format_hotkey(s), "Ctrl+Shift+E")
        self.assertEqual(winapi.parse_hotkey("F8").vk, 0x77)
        self.assertEqual(winapi.parse_hotkey("space").vk, 0x20)
        self.assertEqual(winapi.normalize_hotkey_text("f9"), "F9")
        with self.assertRaises(ValueError):
            winapi.parse_hotkey("")


class EngineTests(unittest.TestCase):
    def _config(self, tmp: Path, **overrides):
        p = tmp / "tpl.png"
        Image.fromarray(_make_patch()).save(p)
        cfg = core.ClickerConfig(
            click_x=10, click_y=10, click_interval_ms=20, templates=[str(p)],
            threshold=0.85, detect_interval_ms=10, after_trigger_ms=20,
            offset_x=0, offset_y=0, region_left=0, region_top=0, region_width=200,
            region_height=100, relative_to_window=True, target_window="MockGame",
            foreground_only=True, corner_stop=False, single_trigger=True, verify_click=False,
            stop_on_error=True,  # 旧测试验证出错会停止；不停止模式单独测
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

    def test_low_resolution_warning_is_logged_without_blocking_run(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), stop_on_error=False)
            game = FakeGame(_make_patch())
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            try:
                self.assertTrue(self._run_until(
                    eng, lambda s: any("分辨率提醒" in line for line in logs), timeout=1.0))
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)
        warning = next(line for line in logs if "分辨率提醒" in line)
        self.assertIn("300×300", warning)
        self.assertIn("1920×1080", warning)
        self.assertIn("重新截模板", warning)

    def test_reward_screen_picks_enabled_target_or_leftmost(self):
        class RewardBackend:
            def __init__(self, shot):
                self.shot = shot.copy()
                self.clicks = []

            def is_foreground(self, title):
                return True

            def click(self, x, y):
                self.clicks.append((x, y))
                if len(self.clicks) >= 2:
                    self.shot[:] = 0

            def grab(self, bbox):
                return self.shot

        fixtures = ROOT / "tests" / "fixtures"
        target = np.array(Image.open(fixtures / "reward_target_region.jpg").convert("RGB"))
        none = np.array(Image.open(fixtures / "reward_none_region.jpg").convert("RGB"))
        template = core.load_template(fixtures / "reward_target_momwang_template.png")
        region = (207, 915, target.shape[1], target.shape[0])
        cfg = core.ClickerConfig(foreground_only=False, click_interval_ms=1,
                                 reward_confirm_delay_ms=20)

        # 目标案例：有「魔王」模板，应该选中间那个匹配的选项。
        b = RewardBackend(target)
        logs = []
        eng = core.Engine(cfg, b, log_callback=logs.append)
        handled = eng._handle_reward_screen(cfg, target, region, [template], ["魔王"])
        self.assertTrue(handled)
        m = core.best_match(target, [template])
        expected = (region[0] + m.center[0], region[1] + m.center[1])
        self.assertEqual(b.clicks, [expected, expected])
        self.assertTrue(any("优先选启用目标「魔王」" in line for line in logs))
        self.assertTrue(any("复核仍有 3 个0费选项" in line for line in logs))

        # 无目标案例：同一模板在「酒神/帕拉斯/史尔特尔」里不达门槛，选最左。
        b2 = RewardBackend(none)
        logs2 = []
        eng2 = core.Engine(cfg, b2, log_callback=logs2.append)
        handled2 = eng2._handle_reward_screen(cfg, none, region, [template], ["魔王"])
        self.assertTrue(handled2)
        zero_x, zero_y = core.find_reward_option_centers(none)[0]
        leftmost = (region[0] + zero_x - 62, region[1] + zero_y + 264)
        self.assertEqual(b2.clicks, [leftmost, leftmost])
        self.assertTrue(any("默认选最左边第1个" in line for line in logs2))

    def test_reward_screen_excludes_operator_and_never_picks_its_option(self):
        class RewardBackend:
            def __init__(self, shot):
                self.shot = shot.copy()
                self.clicks = []
            def is_foreground(self, title):
                return True
            def click(self, x, y):
                self.clicks.append((x, y))
                if len(self.clicks) >= 2:
                    self.shot[:] = 0
            def grab(self, bbox):
                return self.shot

        fixtures = ROOT / "tests" / "fixtures"
        shot = np.array(Image.open(fixtures / "reward_target_region.jpg").convert("RGB"))
        template = core.load_template(fixtures / "reward_target_momwang_template.png")
        centers = core.find_reward_option_centers(shot)
        # 「魔王」这张模板真实匹配的是最左边第1个选项卡，旧版会直接优先选它。
        by_option = core.match_reward_options(shot, [template], centers)
        self.assertGreaterEqual(by_option[0].score, 0.82)
        self.assertEqual(by_option[0].template_index, 0)

        cfg = core.ClickerConfig(foreground_only=False, click_interval_ms=1,
                                 reward_confirm_delay_ms=0)
        region = (207, 915, shot.shape[1], shot.shape[0])
        backend = RewardBackend(shot); logs = []
        eng = core.Engine(cfg, backend, log_callback=logs.append)
        handled = eng._handle_reward_screen(
            cfg, shot, region, [template], ["魔王"],
            excluded_templates=[template], excluded_labels=["魔王"],
        )
        self.assertTrue(handled)
        # 被排除的最左选项绝不能点；应自动改选最左边未被排除的第2个。
        zero_x, zero_y = centers[1]
        expected = (region[0] + zero_x - 62, region[1] + zero_y + 264)
        self.assertEqual(backend.clicks, [expected, expected])
        self.assertTrue(any("命中排除干员「魔王」" in line for line in logs))
        self.assertTrue(any("默认选左边数第2个" in line for line in logs))

    def test_reward_screen_all_options_excluded_blocks_without_clicking(self):
        class RewardBackend:
            def __init__(self, shot):
                self.shot = shot.copy(); self.clicks = []
            def is_foreground(self, title): return True
            def click(self, x, y): self.clicks.append((x, y))
            def grab(self, bbox): return self.shot
        fixtures = ROOT / "tests" / "fixtures"
        shot = np.array(Image.open(fixtures / "reward_none_region.jpg").convert("RGB"))
        centers = core.find_reward_option_centers(shot)
        # 用三张奖励卡各自的一小块真实卡面做排除模板，构造“三个都被排除”的场景。
        excluded = []
        for k, (zx, zy) in enumerate(centers):
            cx, cy = zx - 62, zy + 264
            excluded.append(core.TemplateImage(
                path=f"exclude_{k}.png", rgb=shot[cy - 60:cy + 60, cx - 60:cx + 60].copy()))
        cfg = core.ClickerConfig(foreground_only=False, click_interval_ms=1,
                                 reward_confirm_delay_ms=0)
        backend = RewardBackend(shot); logs = []
        eng = core.Engine(cfg, backend, log_callback=logs.append)
        with self.assertRaises(core.RewardOptionsExcluded):
            eng._handle_reward_screen(
                cfg, shot, (0, 0, shot.shape[1], shot.shape[0]), [], [],
                excluded_templates=excluded, excluded_labels=["甲", "乙", "丙"],
            )
        self.assertEqual(backend.clicks, [])   # 任一项有歧义都不能乱点
        self.assertEqual(sum("命中排除干员" in line for line in logs), 3)

    def test_reward_exclusion_config_roundtrip(self):
        cfg = core.ClickerConfig.from_dict({
            "reward_exclude_templates": ["templates/exclude甲.png", "templates/exclude乙.png"],
            "reward_exclude_enabled": [True, False],
            "reward_exclude_names": ["不想领甲", "乙"],
        })
        self.assertEqual(cfg.reward_exclude_templates,
                         ["templates/exclude甲.png", "templates/exclude乙.png"])
        self.assertEqual(cfg.reward_exclude_enabled, [True, False])
        self.assertEqual(cfg.reward_exclude_names, ["不想领甲", "乙"])
        self.assertEqual(cfg.enabled_reward_exclude_indices(), [0])
        # 旧配置没有三个新字段时不应报错，且不启用任何排除。
        old = core.ClickerConfig.from_dict({"threshold": 0.86})
        self.assertEqual(old.reward_exclude_templates, [])
        self.assertEqual(old.enabled_reward_exclude_indices(), [])

    def test_builtin_coin_templates_detect_1920x1080_coin_but_not_empty_slot(self):
        # 2026-12-27 用户把游戏从2560宽改到1920×1080后，旧内置5张金币模板
        # 正常对局最高分只有0.65~0.69，达不到0.70，表现为“装备槽没有金币”。
        # 新增的 1920×1080 动画状态模板应能在真实录屏帧命中，而空槽帧不得误触。
        templates = core.load_templates(sorted((ROOT / "assets" / "coin_templates").glob("*.png")))
        self.assertGreaterEqual(len(templates), 8)
        fixture = ROOT / "tests" / "fixtures"
        with_coin = np.array(Image.open(fixture / "coin_lowres_20261227_region.png").convert("RGB"))
        no_coin = np.array(Image.open(fixture / "coin_lowres_20261227_no_coin_region.png").convert("RGB"))
        hits = core.find_template_matches(with_coin, templates, threshold=0.70,
                                          max_results=8, nms_radius=24)
        self.assertTrue(hits)
        self.assertTrue(any(abs(h.center[0] - (1067 - 786)) <= 4
                            and abs(h.center[1] - (640 - 552)) <= 4
                            for h in hits), [h.center for h in hits])
        self.assertTrue(any(h.template_index >= 5 for h in hits))
        self.assertEqual(core.find_template_matches(no_coin, templates, threshold=0.70,
                                                    max_results=8, nms_radius=24), [])

    def test_run_handles_reward_screen_before_normal_shop_detection(self):
        class RewardLoopBackend:
            def __init__(self, shot):
                self.shot = shot.copy()
                self.clicks = []

            def grab(self, bbox):
                l, t, w, h = bbox
                return self.shot[t:t + h, l:l + w]

            def click(self, x, y):
                self.clicks.append((x, y))
                if len(self.clicks) == 2:
                    self.shot[:] = 0

            def cursor_pos(self):
                return (500, 500)

            def is_foreground(self, title):
                return True

        fixtures = ROOT / "tests" / "fixtures"
        shot = np.array(Image.open(fixtures / "reward_target_region.jpg").convert("RGB"))
        tpl = fixtures / "reward_target_momwang_template.png"
        cfg = core.ClickerConfig(
            click_x=10, click_y=10, click_interval_ms=10, templates=[str(tpl)],
            template_enabled=[True], template_names=["魔王"], threshold=0.88,
            detect_interval_ms=10, after_trigger_ms=10,
            region_left=0, region_top=0, region_width=shot.shape[1],
            region_height=shot.shape[0], relative_to_window=False,
            foreground_only=False, corner_stop=False, verify_click=False,
            reward_confirm_delay_ms=0,
        )
        game = RewardLoopBackend(shot)
        logs = []
        eng = core.Engine(cfg, game, log_callback=logs.append)
        eng.start()
        self.assertTrue(self._run_until(
            eng, lambda s: any("晋升奖励：已选好" in line for line in logs), timeout=2.0))
        eng.request_stop("test")
        eng.join(timeout=2)
        snap = eng.snapshot()
        center = core.best_match(shot, [core.load_template(tpl)]).center
        self.assertEqual(snap.last_error, "")
        self.assertEqual(game.clicks[:2], [center, center])
        self.assertEqual(snap.hits, 0)   # 奖励不是普通命中
        self.assertTrue(any("优先选启用目标「魔王」" in line for line in logs))

    def test_run_loads_reward_exclude_list_and_skips_excluded_option(self):
        class RewardLoopBackend:
            def __init__(self, shot):
                self.shot = shot.copy(); self.clicks = []
            def grab(self, bbox):
                l, t, w, h = bbox
                return self.shot[t:t + h, l:l + w]
            def click(self, x, y):
                self.clicks.append((x, y))
                if len(self.clicks) == 2:
                    self.shot[:] = 0
            def cursor_pos(self): return (500, 500)
            def is_foreground(self, title): return True

        fixtures = ROOT / "tests" / "fixtures"
        shot = np.array(Image.open(fixtures / "reward_target_region.jpg").convert("RGB"))
        tpl = fixtures / "reward_target_momwang_template.png"
        cfg = core.ClickerConfig(
            click_x=10, click_y=10, click_interval_ms=10, templates=[str(tpl)],
            template_enabled=[True], template_names=["魔王"], threshold=0.88,
            detect_interval_ms=10, after_trigger_ms=10,
            region_left=0, region_top=0, region_width=shot.shape[1],
            region_height=shot.shape[0], relative_to_window=False,
            foreground_only=False, corner_stop=False, verify_click=False,
            reward_confirm_delay_ms=0,
            reward_exclude_templates=[str(tpl)], reward_exclude_enabled=[True],
            reward_exclude_names=["不想领魔王"],
        )
        game = RewardLoopBackend(shot); logs = []
        eng = core.Engine(cfg, game, log_callback=logs.append)
        eng.start()
        self.assertTrue(self._run_until(
            eng, lambda s: len(game.clicks) >= 2 and any(
                "默认选左边数第2个" in line for line in logs), timeout=2.0))
        eng.request_stop("test"); eng.join(timeout=2)
        centers = core.find_reward_option_centers(shot)
        zero_x, zero_y = centers[1]
        expected = (zero_x - 62, zero_y + 264)
        self.assertEqual(game.clicks[:2], [expected, expected])  # 没点被排除的第1项
        self.assertTrue(any("领奖排除干员已启用：不想领魔王" in line for line in logs))
        self.assertEqual(eng.snapshot().last_error, "")

    def test_stop_during_reward_selection_does_not_claim_reward_or_start_selling(self):
        # 2026-12-27 录像：按F9时奖励处理被中断，旧代码仍记录“精锐奖励已领取”。
        # 停止就是停止：不能把“中途返回”当作奖励已经确认，更不能开始卖牌。
        class RewardBackend:
            def __init__(self, shot):
                self.shot = shot.copy()
                self.clicks = []
            def grab(self, bbox):
                return self.shot
            def click(self, x, y):
                self.clicks.append((x, y))
            def cursor_pos(self):
                return (500, 500)
            def is_foreground(self, title):
                return True
        fixtures = ROOT / "tests" / "fixtures"
        shot = np.array(Image.open(fixtures / "reward_none_region.jpg").convert("RGB"))
        tpl = fixtures / "reward_target_momwang_template.png"
        cfg = core.ClickerConfig(
            click_x=10, click_y=10, click_interval_ms=10, templates=[str(tpl)],
            template_enabled=[True], template_names=["魔王"], threshold=0.88,
            detect_interval_ms=10, after_trigger_ms=10,
            region_left=0, region_top=0, region_width=shot.shape[1],
            region_height=shot.shape[0], relative_to_window=False,
            foreground_only=False, corner_stop=False, verify_click=False,
            reward_confirm_delay_ms=0,
        )
        game = RewardBackend(shot); logs = []
        eng = core.Engine(cfg, game, log_callback=logs.append)
        def interrupted(c, *args, **kwargs):
            # 模拟用户正好在奖励选择过程中按了F9。handler按约定返回True（看到了界面）。
            eng._stop_event.set()
            return True
        eng._handle_reward_screen = interrupted
        eng.start(); eng.join(timeout=2)
        self.assertFalse(eng.is_alive())
        self.assertEqual(game.clicks, [])
        self.assertFalse(any("精锐奖励已领取" in line for line in logs))
        self.assertFalse(any("开始在备战区出售" in line for line in logs))

    def test_equipment_templates_are_excluded_from_reward_matching(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d))
            eq_path = Path(d) / "equip.png"
            Image.fromarray(_make_patch()).save(eq_path)
            cfg.templates = [cfg.templates[0], str(eq_path)]
            cfg.template_enabled = [True, True]
            cfg.template_names = ["干员", "装备候选"]
            cfg.template_kind = ["operator", "equipment"]
            game = FakeGame(_make_patch())
            calls = []
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)

            def fake_reward(c, shot, region, templates, labels=(),
                            excluded_templates=(), excluded_labels=(),
                            reward_ocr_reader=None):
                calls.append(([Path(t.path).name for t in templates], list(labels)))
                return True

            eng._handle_reward_screen = fake_reward
            eng.start()
            try:
                self.assertTrue(self._run_until(
                    eng, lambda s: bool(calls), timeout=2.0))
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)
            self.assertEqual(calls[0], (["tpl.png"], ["干员"]))

    def test_min_funds_gate_blocks_below_threshold_and_hits_at_or_above(self):
        class MoneyGame(FakeGame):
            def __init__(self, patch, money_img):
                super().__init__(patch)
                self.money_img = money_img.copy()
                self.money_bbox = (ORIGIN[0], ORIGIN[1], 320, 120)
                self.money_grabs = 0

            def grab(self, bbox):
                if tuple(bbox) == self.money_bbox:
                    self.money_grabs += 1
                    return self.money_img.copy()
                return super().grab(bbox)

        fixtures = ROOT / "tests" / "fixtures"
        money_img = np.array(Image.open(fixtures / "money_56_region.png").convert("RGB"))
        money_templates = [str(ROOT / "assets" / "money_digits" / f"{i}.png") for i in range(10)]
        common = dict(
            money_region_left=0, money_region_top=0, money_region_width=320,
            money_region_height=120, money_templates=money_templates,
        )
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), template_min_funds=[57], **common)
            logs = []
            game = MoneyGame(_make_patch(), money_img)
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            time.sleep(0.35)
            eng.request_stop("test")
            eng.join(timeout=2)
            low = eng.snapshot()
            self.assertEqual(low.hits, 0)
            self.assertEqual(game.triggers, [])
            self.assertGreater(game.money_grabs, 0)
            self.assertEqual(low.funds, 56)
            self.assertTrue(any("当前资金 56" in line and "57" in line for line in logs))

            cfg2 = self._config(Path(d), template_min_funds=[56], **common)
            game2 = MoneyGame(_make_patch(), money_img)
            eng2 = core.Engine(cfg2, game2)
            eng2.start()
            self.assertTrue(self._run_until(eng2, lambda s: s.hits >= 1, timeout=1.5))
            eng2.request_stop("test")
            eng2.join(timeout=2)
            self.assertGreaterEqual(len(game2.triggers), 1)

    def test_min_funds_switches_to_affordable_lower_score_target(self):
        class MoneyTwoGame(TwoCardGame):
            def __init__(self, patch1, patch2, money_img):
                super().__init__(patch1, patch2)
                self.money_img = money_img.copy()
                self.money_bbox = (ORIGIN[0], ORIGIN[1], 320, 120)

            def grab(self, bbox):
                if tuple(bbox) == self.money_bbox:
                    return self.money_img.copy()
                return super().grab(bbox)

        fixtures = ROOT / "tests" / "fixtures"
        money_img = np.array(Image.open(fixtures / "money_56_region.png").convert("RGB"))
        money_templates = [str(ROOT / "assets" / "money_digits" / f"{i}.png") for i in range(10)]
        patch1, patch2 = _make_patch(), _make_patch(seed=99)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            p2 = tmp / "tpl2.png"
            Image.fromarray(patch2).save(p2)
            cfg = self._config(
                tmp, template_min_funds=[999, 0],
                money_region_left=0, money_region_top=0, money_region_width=320,
                money_region_height=120, money_templates=money_templates,
                verify_click=True, verify_delay_ms=1,
            )
            cfg.templates.append(str(p2))
            cfg.template_enabled = [True, True]
            cfg.template_names = ["资金不足的牌", "资金够的牌"]
            logs = []
            game = MoneyTwoGame(patch1, patch2, money_img)
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1, timeout=1.5))
            eng.request_stop("test")
            eng.join(timeout=2)
        self.assertEqual(game.triggers, [])
        self.assertGreaterEqual(len(game.triggers2), 1)
        self.assertTrue(any("改选" in line and "资金够的牌" in line for line in logs))

    def test_equipment_template_auto_buys_and_never_drags(self):
        class EquipmentBuyGame(FakeGame):
            def __init__(self, patch):
                super().__init__(patch, show_after=2, auto_remove=False)
                self.dragged = False
                self.key_used = False

            def drag(self, *args, **kwargs):
                self.dragged = True
                return super().drag(*args, **kwargs)

            def key_tap(self, vk):
                self.key_used = True
                return super().key_tap(vk)

        with tempfile.TemporaryDirectory() as d:
            game = EquipmentBuyGame(_make_patch())
            cfg = self._config(Path(d), template_kind=["equipment"],
                               template_names=["驮兽储蓄罐"])
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            try:
                self.assertTrue(self._run_until(
                    eng, lambda s: len(game.triggers) >= 2, timeout=2.0))
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)
            self.assertEqual(len(game.triggers), 2)
            self.assertTrue(any("命中 #1" in line for line in logs))
            self.assertFalse(game.dragged)   # 只买装备，不拖拽使用
            self.assertFalse(game.key_used)

    def test_click_loop_triggers_on_template_and_clicks_center(self):
        patch = _make_patch()
        game = FakeGame(patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d))
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            # 等它回到常规连点，再停
            time.sleep(0.12)
            eng.request_stop("测试停止")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertFalse(snap.running)
        self.assertEqual(snap.hits, 1)
        self.assertEqual(len(game.triggers), 1)
        self.assertEqual((game.triggers[0][1], game.triggers[0][2]), game.target_center)
        # 默认 hit_clicks=2：第一次选中卡片，第二次确认购买（两次都点模板中心）
        center_clicks = [e for e in game.events if (e[1], e[2]) == game.target_center]
        self.assertEqual(len(center_clicks), 2)
        self.assertGreaterEqual(center_clicks[1][0] - center_clicks[0][0], 0.015)
        self.assertGreater(game.base_clicks, 3)
        self.assertEqual(snap.stop_reason, "测试停止")
        self.assertTrue(any("命中 #1" in l for l in logs))
        self.assertTrue(any("已停止" in l for l in logs))

    def test_after_trigger_wait_pauses_clicking(self):
        patch = _make_patch()
        game = FakeGame(patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), after_trigger_ms=60)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            # 命中后第 1 下选中、第 2 下确认（间隔=连点间隔 20ms）；之后至少等约 60ms 才回到常规连点
            center_clicks = [e for e in game.events if (e[1], e[2]) == game.target_center]
            trigger_t = center_clicks[0][0]
            time.sleep(0.18)
            eng.request_stop("test")
            eng.join(timeout=2)
            center_clicks = [e for e in game.events if (e[1], e[2]) == game.target_center]
            last_center_t = center_clicks[-1][0]
            later = [e[0] - trigger_t for e in game.events if e[0] > last_center_t + 1e-5]
        self.assertTrue(later)
        self.assertEqual(len(center_clicks), 2)
        self.assertGreaterEqual(min(later), 0.050, later[:3])

    def test_hit_clicks_one_only_clicks_once_at_target(self):
        patch = _make_patch()
        game = FakeGame(patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), hit_clicks=1, after_trigger_ms=10)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            time.sleep(0.08)
            eng.request_stop("test")
            eng.join(timeout=2)
            center_clicks = [e for e in game.events if (e[1], e[2]) == game.target_center]
            self.assertEqual(len(center_clicks), 1)

    def test_foreground_gate_blocks_all_clicks(self):
        game = FakeGame(_make_patch())
        game.foreground = False
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d))
            eng = core.Engine(cfg, game)
            eng.start()
            time.sleep(0.15)
            snap = eng.snapshot()
            eng.request_stop("test")
            eng.join(timeout=2)
        self.assertEqual(game.events, [])
        self.assertEqual(snap.hits, 0)
        self.assertTrue(snap.running is True)  # 停之前还在等前台

    def test_single_trigger_requires_score_to_drop(self):
        patch = _make_patch()
        game = FakeGame(patch, auto_remove=False)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), after_trigger_ms=10)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            time.sleep(0.15)
            self.assertEqual(eng.snapshot().hits, 1, "模板一直在时 single_trigger 应该只算一次命中")
            game.remove()
            time.sleep(0.08)   # 分数回落 → 重新武装
            game.place()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 2))
            eng.request_stop("test")
            eng.join(timeout=2)
            self.assertEqual(eng.snapshot().hits, 2)

    def test_without_single_trigger_repeatedly_triggers(self):
        patch = _make_patch()
        game = FakeGame(patch, auto_remove=False)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), after_trigger_ms=5, single_trigger=False)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 2))
            eng.request_stop("test")
            eng.join(timeout=2)
            self.assertGreaterEqual(eng.snapshot().hits, 2)

    def test_two_target_cards_in_same_shop_are_both_bought(self):
        patch1, patch2 = _make_patch(42), _make_patch(43)
        game = TwoCardGame(patch1, patch2)
        with tempfile.TemporaryDirectory() as d:
            p2 = Path(d) / "tpl2.png"
            Image.fromarray(patch2).save(p2)
            cfg = self._config(Path(d), after_trigger_ms=30, hit_clicks=2)
            cfg.templates = [cfg.templates[0], str(p2)]
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 2))
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertGreaterEqual(snap.hits, 2)
        self.assertEqual(len(game.triggers), 1)   # 第一张牌买下（第一次点中）
        self.assertEqual(len(game.triggers2), 1)  # 第一张消失后还能继续买第二张

    def test_duplicate_same_card_in_two_slots_are_all_bought(self):
        patch = _make_patch(42)
        game = TwoCardGame(patch, patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), after_trigger_ms=30, hit_clicks=2)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 2))
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertGreaterEqual(snap.hits, 2)
        self.assertEqual(len(game.triggers), 1)
        self.assertEqual(len(game.triggers2), 1)

    def test_verify_click_accepts_stable_match(self):
        patch = _make_patch()
        game = FakeGame(patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), verify_click=True, verify_delay_ms=15, after_trigger_ms=30)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            time.sleep(0.08)   # 让第二次“确认购买”的点击发出去
            eng.request_stop("test")
            eng.join(timeout=2)
            center_clicks = [e for e in game.events if (e[1], e[2]) == game.target_center]
            self.assertGreaterEqual(len(center_clicks), 2)   # 稳定确认后才做 2 次购买点击
            self.assertGreaterEqual(eng.snapshot().hits, 1)

    def test_verify_click_rejects_vanished_match_and_does_not_click(self):
        patch = _make_patch()
        game = VanishingGame(patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), verify_click=True, verify_delay_ms=15, after_trigger_ms=30)
            eng = core.Engine(cfg, game)
            eng.start()
            time.sleep(0.18)
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
            center_clicks = [e for e in game.events if (e[1], e[2]) == game.target_center]
        self.assertEqual(snap.hits, 0)
        self.assertEqual(center_clicks, [])
        self.assertGreaterEqual(game.grabs, 3)

    def test_verify_click_accepts_same_template_after_settle_shift(self):
        # 22:08 视频里 9.47s 的 诗怀雅：识别时中心 (448,319)，250ms 后稳定到
        # (448,295)，差24px。旧逻辑因复核坐标 ±5px 容差把同模板、同高分
        # 的卡片直接放弃，漏掉了这次刷新。这里用向下移动12px模拟落位动画。
        class SettlingGame(FakeGame):
            def __init__(self, patch):
                super().__init__(patch)
                self.visible_grabs = 0

            def grab(self, bbox):
                if self.visible:
                    self.visible_grabs += 1
                    if self.visible_grabs == 2:
                        h, w = self.patch.shape[:2]
                        old = (slice(ORIGIN[1] + self.py, ORIGIN[1] + self.py + h),
                               slice(ORIGIN[0] + self.px, ORIGIN[0] + self.px + w))
                        self.screen[old] = self._behind[old]
                        self.py += 12
                        self.place()
                    elif self.visible_grabs == 3:
                        self.remove()
                return super().grab(bbox)

        patch = _make_patch()
        game = SettlingGame(patch)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), verify_click=True, verify_delay_ms=15,
                               after_trigger_ms=30)
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1, timeout=1.0))
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.hits, 1)
        shifted_center = (ORIGIN[0] + game.px + patch.shape[1] // 2,
                         ORIGIN[1] + game.py + patch.shape[0] // 2)
        old_center = (shifted_center[0], shifted_center[1] - 12)
        clicked = [e[1:] for e in game.events]
        self.assertIn(shifted_center, clicked)
        self.assertNotIn(old_center, clicked)
        self.assertTrue(any("仍是同一张" in line for line in logs))

    def test_detection_is_forced_right_before_each_refresh_click(self):
        # 识别间隔故意设得很大；如果刷新前不强制识别，模板出现后要等 5 秒才会被发现。
        game = FakeGame(_make_patch())
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), detect_interval_ms=5000, click_interval_ms=20,
                               after_trigger_ms=10, hit_clicks=1)
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1, timeout=0.8),
                            "刷新前强制识别没有生效")
            eng.request_stop("test")
            eng.join(timeout=2)
        self.assertGreaterEqual(eng.snapshot().hits, 1)

    def test_detection_interval_is_measured_from_scan_start_not_after_work(self):
        # 每一轮截图约慢60ms 时，旧排期是「做完再等80ms」→约140ms一轮；
        # 现在从开始时刻计时，80ms后就能开始下一轮，避免只显示约230ms的牌被漏。
        class SlowGrabGame(FakeGame):
            def __init__(self, patch):
                super().__init__(patch)
                self.grabs = 0

            def grab(self, bbox):
                self.grabs += 1
                time.sleep(0.06)
                return super().grab(bbox)

        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), detect_interval_ms=80, click_interval_ms=60000)
            game = SlowGrabGame(_make_patch())
            eng = core.Engine(cfg, game)
            eng.start()
            time.sleep(0.6)
            eng.request_stop("test")
            eng.join(timeout=2)
            grabs = game.grabs
        self.assertGreaterEqual(grabs, 5)

    def test_only_enabled_templates_participate_in_matching(self):
        # 两张模板都出现在画面里；若停用筛选失效，排在前面的 tpl.png 会被先选中。
        patch1 = _make_patch(seed=42)
        patch2 = _make_patch(seed=99)
        game = TwoCardGame(patch1, patch2)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = self._config(tmp)
            p2 = tmp / "tpl2.png"
            Image.fromarray(patch2).save(p2)
            cfg.templates = [str(tmp / "tpl.png"), str(p2)]
            cfg.template_enabled = [False, True]
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            time.sleep(0.08)
            eng.request_stop("test")
            eng.join(timeout=2)
            self.assertEqual(eng.snapshot().hits, 1)
        self.assertEqual(game.triggers, [])             # 停用的第一张不应被点击
        self.assertEqual(len(game.triggers2), 1)        # 只点击启用的第二张

    def test_buy_then_immediately_sell_via_x(self):
        shop_patch = _make_patch(seed=42)
        body_patch = _make_patch(seed=77, h=48, w=48)
        game = AutoSellGame(shop_patch, body_patch)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, coin_sell_use_drag=True)
            body_path = tmp / "body.png"
            Image.fromarray(body_patch).save(body_path)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=3.5))
            time.sleep(0.05)
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertGreaterEqual(game.body_clicks, 1)
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])
        self.assertFalse(game.body_visible)
        self.assertTrue(any("买后立即卖" in line for line in logs))

    def test_elite_sell_keeps_first_two_and_sells_after_reward_on_third(self):
        shop_patch = _make_patch(seed=42)
        body_patch = _make_patch(seed=77, h=48, w=48)
        game = EliteSellGame(shop_patch, body_patch, _make_patch(seed=88, h=18, w=20),
                             num_coins=0)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            Image.fromarray(body_patch).save(body_path)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, reward_confirm_delay_ms=0)
            cfg.template_bodies = [str(body_path)]
            cfg.template_elite_sell = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            try:
                self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=6.0))
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertEqual(game.sold_at_purchases, 3)   # 前两张没有被卖
        self.assertEqual(game.purchases, 3)
        self.assertEqual(len(game.triggers), 6)       # 三次购买各点两下
        self.assertGreaterEqual(game.body_clicks, 1)
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])
        self.assertFalse(game.body_visible)
        self.assertEqual(game.drags, [])
        self.assertTrue(any("精锐后再卖" in line for line in logs))
        self.assertTrue(any("精锐奖励已领取" in line for line in logs))

    def test_elite_sell_uses_coins_after_reward_then_sells_elite(self):
        shop_patch = _make_patch(seed=42)
        body_patch = _make_patch(seed=77, h=48, w=48)
        coin_patch = _make_patch(seed=88, h=18, w=20)
        game = EliteSellGame(shop_patch, body_patch, coin_patch, num_coins=2)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            coin_path = tmp / "coin.png"
            Image.fromarray(body_patch).save(body_path)
            Image.fromarray(coin_patch).save(coin_path)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, reward_confirm_delay_ms=0,
                               coin_after_drag_ms=5, coin_zoom_scale=1.0,
                               coin_drop_offset_y=0)
            cfg.template_bodies = [str(body_path)]
            cfg.template_elite_sell = [True]
            cfg.template_use_coins = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            cfg.coin_templates = [str(coin_path)]
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            try:
                self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=7.0))
            finally:
                eng.request_stop("test")
                eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertEqual(game.sold_at_purchases, 3)
        self.assertEqual(len(game.drags), 2)
        self.assertEqual(game.bad_drags, 0)
        self.assertEqual(game.coin_visible, [False, False])
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])
        self.assertTrue(any("已使用 2 枚金币" in line for line in logs))
        self.assertTrue(any("精锐奖励已领取" in line for line in logs))

    def test_after_coins_refind_shifted_operator_and_drag_sell(self):
        shop_patch = _make_patch(seed=42)
        body_patch = _make_patch(seed=77, h=48, w=48)
        coin_patch = _make_patch(seed=88, h=18, w=20)
        game = CoinDragSellGame(shop_patch, body_patch, coin_patch, num_coins=1)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, coin_sell_use_drag=True,
                               coin_after_drag_ms=5, coin_zoom_scale=1.0,
                               coin_drop_offset_y=0)
            body_path = tmp / "body.png"
            coin_path = tmp / "coin.png"
            Image.fromarray(body_patch).save(body_path)
            Image.fromarray(coin_patch).save(coin_path)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.template_use_coins = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            cfg.coin_templates = [str(coin_path)]
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=6.0))
            self.assertTrue(self._run_until(
                eng, lambda s: any("确认售出" in line for line in logs), timeout=2.0))
            time.sleep(0.05)
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertTrue(game.shifted)
        self.assertEqual(game.body_x, game.new_body_x)
        self.assertEqual(game.sell_drags, 1)
        self.assertEqual(game.key_taps, [])
        self.assertEqual(len(game.sell_drag_attempts), 1)
        x1, y1, x2, y2, ok = game.sell_drag_attempts[0]
        self.assertTrue(ok)
        self.assertLessEqual(abs(x1 - game.body_center[0]), 10)
        self.assertLessEqual(abs(y1 - game.body_center[1]), 20,
                             f"拖动点应落在移位后重新找到的本体上: {y1} vs {game.body_center[1]}")
        self.assertEqual((x2, y2), game.sell_target)
        self.assertTrue(any("选中后干员移位" in line and "重新定位到" in line for line in logs))
        self.assertTrue(any("确认售出" in line for line in logs))
        self.assertTrue(any("已使用 1 枚金币" in line for line in logs))

    def test_auto_sell_config_requires_bench_region_and_body_template(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), template_auto_sell=[True])
            with self.assertRaisesRegex(ValueError, "备战区"):
                cfg.validate()
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            with self.assertRaisesRegex(ValueError, "本体模板"):
                cfg.validate()

    def test_auto_sell_stops_when_body_is_not_found(self):
        game = AutoSellGame(_make_patch(seed=42), _make_patch(seed=77, h=48, w=48))
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=100)   # 故意高于匹配内点，模拟本体模板不对
            body_path = tmp / "body.png"
            Image.fromarray(_make_patch(seed=77, h=48, w=48)).save(body_path)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            eng = core.Engine(cfg, game)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: not s.running, timeout=2.0))
            snap = eng.snapshot()
            eng.join(timeout=2)
        self.assertIn("没找到", snap.last_error)
        self.assertIn("备战区", snap.last_error)
        self.assertFalse(game.sold)
        self.assertEqual(game.body_clicks, 0)
        self.assertTrue(game.key_taps == [])

    def test_error_skips_and_keeps_running_when_stop_on_error_is_false(self):
        game = AutoSellGame(_make_patch(seed=42), _make_patch(seed=77, h=48, w=48))
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=100,   # 模拟本体模板不匹配
                               stop_on_error=False)    # 出错不停止：跳过本次，继续刷新
            body_path = tmp / "body.png"
            Image.fromarray(_make_patch(seed=77, h=48, w=48)).save(body_path)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(
                eng, lambda s: any("已跳过并继续刷新" in line for line in logs), timeout=2.0))
            self.assertTrue(self._run_until(eng, lambda s: s.running, timeout=0.2))
            before = game.base_clicks
            time.sleep(0.15)
            after = game.base_clicks
            snap = eng.snapshot()
            eng.request_stop("test")
            eng.join(timeout=2)
        self.assertEqual(snap.last_error, "")
        self.assertTrue(snap.running is True)   # 出错的瞬间没有停下来
        self.assertGreater(after, before)      # 之后继续常规刷新点击
        self.assertFalse(game.sold)
        self.assertTrue(any("没找到" in line and "已跳过并继续刷新" in line for line in logs))

    def test_buy_uses_all_coins_then_sells_the_new_operator(self):
        shop_patch = _make_patch(seed=42)
        body_patch = _make_patch(seed=77, h=48, w=48)
        coin_patch = _make_patch(seed=88, h=18, w=20)
        game = CoinAutoSellGame(shop_patch, body_patch, coin_patch, num_coins=2)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            coin_path = tmp / "coin.png"
            Image.fromarray(body_patch).save(body_path)
            Image.fromarray(coin_patch).save(coin_path)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, coin_after_drag_ms=5,
                               coin_zoom_scale=1.0, coin_drop_offset_y=0)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.template_use_coins = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            cfg.coin_templates = [str(coin_path)]
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=5.0))
            time.sleep(0.05)
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertEqual(len(game.drags), 2)
        self.assertEqual(game.bad_drags, 0)
        self.assertEqual(game.coin_visible, [False, False])
        self.assertGreaterEqual(game.body_clicks, 1)
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])
        self.assertFalse(game.body_visible)
        self.assertTrue(any("已使用 2 枚金币" in line for line in logs))
        self.assertTrue(all("买后自动用金币" in line for line in logs if "拖到新干员" in line))

    def test_auto_use_coins_missing_due_to_occlusion_still_sells_operator(self):
        game = CoinAutoSellGame(
            _make_patch(seed=42), _make_patch(seed=77, h=48, w=48),
            _make_patch(seed=88, h=18, w=20), num_coins=0,
        )
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            coin_path = tmp / "coin.png"
            Image.fromarray(game.body).save(body_path)
            Image.fromarray(game.coin).save(coin_path)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, coin_after_drag_ms=5)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.template_use_coins = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            cfg.coin_templates = [str(coin_path)]
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=5.0))
            time.sleep(0.05)
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertFalse(game.body_visible)
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])
        self.assertEqual(game.drags, [])
        self.assertGreaterEqual(game.body_clicks, 1)
        self.assertTrue(any("没找到可用盟约之币" in x and "遮挡" in x for x in logs))
        self.assertTrue(any("放弃本次用金币" in x and "继续卖刚买的干员" in x for x in logs))

    def test_auto_use_coins_partial_then_stuck_still_sells_operator(self):
        class OneCoinThenOccludedGame(CoinAutoSellGame):
            def drag(self, x1, y1, x2, y2, **options):
                if sum(self.coin_visible) == self.num_coins:
                    super().drag(x1, y1, x2, y2, **options)
                # 第一枚用掉后，其余金币被遮挡：后续拖动不再生效。

        game = OneCoinThenOccludedGame(
            _make_patch(seed=42), _make_patch(seed=77, h=48, w=48),
            _make_patch(seed=88, h=18, w=20), num_coins=2,
        )
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            coin_path = tmp / "coin.png"
            Image.fromarray(game.body).save(body_path)
            Image.fromarray(game.coin).save(coin_path)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, coin_after_drag_ms=5,
                               coin_zoom_scale=1.0, coin_drop_offset_y=0)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.template_use_coins = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            cfg.coin_templates = [str(coin_path)]
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=5.0))
            time.sleep(0.05)
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertFalse(game.body_visible)
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])
        self.assertTrue(any("已使用 1 枚金币" in x and "放弃本次用金币" in x for x in logs))
        self.assertTrue(any("继续卖刚买的干员" in x for x in logs))

    def test_coin_drop_falls_back_to_a_lower_point_when_center_does_not_consume(self):
        game = CoinAutoSellGame(
            _make_patch(seed=42), _make_patch(seed=77, h=48, w=48),
            _make_patch(seed=88, h=18, w=20), num_coins=1,
        )
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            coin_path = tmp / "coin.png"
            Image.fromarray(game.body).save(body_path)
            Image.fromarray(game.coin).save(coin_path)
            cfg = self._config(tmp, after_trigger_ms=20, sell_after_buy_ms=5,
                               sell_after_select_ms=5, sell_after_key_ms=5,
                               sell_min_inliers=3, coin_after_drag_ms=5,
                               coin_zoom_scale=1.0, coin_drop_offset_y=90)
            cfg.template_bodies = [str(body_path)]
            cfg.template_auto_sell = [True]
            cfg.template_use_coins = [True]
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            cfg.coin_templates = [str(coin_path)]
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            self.assertTrue(self._run_until(eng, lambda s: s.hits >= 1))
            self.assertTrue(self._run_until(eng, lambda s: game.sold, timeout=5.0))
            eng.request_stop("test")
            eng.join(timeout=2)
            snap = eng.snapshot()
        self.assertEqual(snap.last_error, "")
        self.assertTrue(game.sold)
        self.assertGreater(len(game.drags), 1, "第一次落点无效时应该重试另一个偏移")
        self.assertGreater(game.bad_drags, 0)
        self.assertTrue(any("没有减少" in line for line in logs))
        self.assertEqual([vk for _t, vk in game.key_taps], [ord("X")])

    def test_auto_use_coins_requires_region_templates_and_auto_sell(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = self._config(tmp, template_auto_sell=[True], template_use_coins=[True])
            cfg.bench_region_left = 0
            cfg.bench_region_top = 0
            cfg.bench_region_width = 200
            cfg.bench_region_height = 100
            body_path = tmp / "body.png"
            Image.fromarray(_make_patch(seed=77, h=48, w=48)).save(body_path)
            cfg.template_bodies = [str(body_path)]
            with self.assertRaisesRegex(ValueError, "装备槽区域"):
                cfg.validate()
            cfg.coin_region_left = 0
            cfg.coin_region_top = 0
            cfg.coin_region_width = 200
            cfg.coin_region_height = 100
            with self.assertRaisesRegex(ValueError, "金币模板"):
                cfg.validate()
            cfg.coin_templates = [str(tmp / "coin.png")]
            cfg.template_auto_sell = [False]
            with self.assertRaisesRegex(ValueError, "买后立即卖"):
                cfg.validate()

    def test_zoom_adjusted_target_relocates_body_after_mouse_down(self):
        body_patch = _make_patch(seed=77, h=48, w=48)
        game = AutoSellGame(_make_patch(seed=42), body_patch)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            body_path = tmp / "body.png"
            Image.fromarray(body_patch).save(body_path)
            cfg = self._config(tmp)
            body = core.load_body_template(body_path)
            old_center = game.body_center
            # 模拟按住金币后画面放大/平移：干员的下半身跟着移到了下方的新位置，
            # 预缩放公式预测的中心也相应下移；SIFT 应在预测框里找到它。
            game.body_x -= 20
            game.body_y += 12
            game.place_body()
            eng = core.Engine(cfg, game)
            got = eng._adjust_coin_target_after_zoom(cfg, body, *old_center)
            self.assertNotEqual(got, old_center)
            self.assertLessEqual(abs(got[0] - game.body_center[0]), 12)
            self.assertLessEqual(abs(got[1] - game.body_center[1]), 12)
            self.assertTrue(game.body_visible)

    def test_corner_stop(self):
        game = FakeGame(_make_patch())
        game.cursor = (0, 0)
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), corner_stop=True)
            eng = core.Engine(cfg, game)
            eng.start()
            eng.join(timeout=2)
        snap = eng.snapshot()
        self.assertFalse(snap.running)
        self.assertEqual(game.events, [])
        self.assertIn("左上角", snap.stop_reason)

    def test_missing_window_is_reported(self):
        game = FakeGame(_make_patch())
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), target_window="NoSuchWindow", relative_to_window=True)
            logs = []
            eng = core.Engine(cfg, game, log_callback=logs.append)
            eng.start()
            eng.join(timeout=2)
        snap = eng.snapshot()
        self.assertIn("NoSuchWindow", snap.last_error)
        self.assertEqual(game.events, [])
        self.assertTrue(any("出错" in l for l in logs))

    def test_template_larger_than_region_is_reported(self):
        game = FakeGame(_make_patch())
        with tempfile.TemporaryDirectory() as d:
            cfg = self._config(Path(d), region_width=8, region_height=8)
            eng = core.Engine(cfg, game)
            eng.start()
            eng.join(timeout=2)
        self.assertIn("比检测区域", eng.snapshot().last_error)
        self.assertEqual(game.events, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
