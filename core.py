"""卫戍自动倒转助手 —— 与界面无关的核心逻辑。

这个模块只负责三件事：
1. 保存/读取配置（ClickerConfig）。
2. 在截图里找模板（best_match / load_template）。
3. 识别 + 连点的调度引擎（Engine）。

Windows 的截图、鼠标、窗口操作由 winapi.WindowsBackend 提供，测试时
可以换成任意实现相同方法的假后端，所以核心逻辑可以完全离线测试。
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Callable, Optional, Protocol, Sequence

import cv2
import numpy as np

APP_NAME = "卫戍自动倒转助手"
EDITION = "实验版"
VERSION = "1.0.2"

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class TemplateImage:
    """一张已经读入内存的模板图（RGB, uint8）。"""

    path: str
    rgb: np.ndarray

    @property
    def width(self) -> int:
        return int(self.rgb.shape[1])

    @property
    def height(self) -> int:
        return int(self.rgb.shape[0])


@dataclass
class MatchResult:
    score: float = 0.0
    x: int = 0                 # 匹配区域的左上角（相对于截图）
    y: int = 0
    template_index: int = -1
    template_width: int = 0
    template_height: int = 0
    # 仅商店名称OCR模式使用：OCR实际读到的原文（模板匹配时为空）。
    ocr_text: str = ""
    # 商店OCR命中来源："name"=直接读到显示名；"context"=名称不稳定，用配置的OCR盟约/辅助词共同确认。
    ocr_source: str = ""
    ocr_context: str = ""

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.template_width // 2, self.y + self.template_height // 2)


class RewardOptionsExcluded(RuntimeError):
    """Reward screen was recognised, but every one of its three choices is excluded."""


class RewardAutoSellError(RuntimeError):
    """奖励后自动卖出在已经点击格位之后无法安全确认；必须停止而不是继续刷新。"""


class CoinUseIncomplete(RuntimeError):
    """本次金币没找到或被遮挡/没拖成功；仅放弃用币，不阻止继续出售已买下的干员。"""


@dataclass
class ClickerConfig:
    """全部可调参数。坐标的含义由 relative_to_window 决定。"""

    # ---- 连点 ----
    click_x: Optional[int] = None
    click_y: Optional[int] = None
    click_interval_ms: int = 150
    # 仅影响界面的字号倍率（不影响识别/点击）。旧配置没有该字段时按 1.0 处理。
    ui_font_scale: float = 1.0

    # ---- 识别 ----
    templates: list[str] = field(default_factory=list)
    # 与 templates 一一对应："operator"（干员图像识别）或 "equipment"（装备图像识别）。
    # 旧配置没有这个字段时，全部按干员模板处理。
    template_kind: list[str] = field(default_factory=list)
    # 与 templates 一一对应；缺省/长度不足时视为全部启用（兼容旧配置）。
    # 停用的模板仍保留在列表中，只是不参与匹配。
    template_enabled: list[bool] = field(default_factory=list)
    # 与 templates 一一对应的显示名（可自己重命名，留空则用原文件名）。
    template_names: list[str] = field(default_factory=list)
    # 【MaaFW实验版】与 templates 一一对应的OCR辅助词/盟约词（逗号分隔；全部出现才算命中）。
    # 独立于显示名，不需要把干员名改成“锏+卡西米尔…”之类；留空则只按显示名识别。
    template_ocr_keywords: list[str] = field(default_factory=list)
    threshold: float = 0.85
    detect_interval_ms: int = 80
    after_trigger_ms: int = 301
    hit_clicks: int = 2             # 命中后点几次匹配中心：2 = 选中卡片 + 确认购买
    offset_x: int = 0
    offset_y: int = 0

    # ---- 检测区域：left, top, width, height ----
    region_left: Optional[int] = None
    region_top: Optional[int] = None
    region_width: Optional[int] = None
    region_height: Optional[int] = None

    # ---- 高级设置 ----
    relative_to_window: bool = True
    target_window: str = "明日方舟"
    hotkey_start: str = "F8"
    hotkey_stop: str = "F9"
    foreground_only: bool = True     # 只有目标窗口在前台时才点击
    corner_stop: bool = True         # 鼠标移到屏幕左上角紧急停止
    single_trigger: bool = True      # 同一次出现只触发一次（分数回落后才重新允许）
    verify_click: bool = True        # 点击前先等待并复核画面，防止刷新瞬间点错牌
    verify_delay_ms: int = 250       # 复核前等待多久（让刷新后的商店画面稳定）
    stop_on_error: bool = False      # 买后处理出错时是否停止整轮；False=记录错误并继续刷新
    reward_enabled: bool = True      # 自动处理精锐后的晋升奖励弹窗
    reward_match_threshold: float = 0.82  # 奖励选项里匹配"启用目标干员"的分数门槛
    reward_confirm_delay_ms: int = 800    # 先等画面停稳并复核，再决定选哪一个
    # 实验功能：领完精锐奖励后，自动卖掉刚获得的奖励干员。默认关闭。
    # 只信任领奖前后备战区画面中“唯一显著变化的格位”；歧义/动画未稳就只报日志不出售。
    reward_auto_sell: bool = False
    # ---- 领精锐奖励时主动避开的干员（独立于上面的买牌模板） ----
    reward_exclude_templates: list[str] = field(default_factory=list)
    reward_exclude_enabled: list[bool] = field(default_factory=list)
    reward_exclude_names: list[str] = field(default_factory=list)

    # ---- 买后立即卖 ----
    # 以下列表与 templates 一一对应，缺省/长度不足时按“无/未启用”处理。
    template_bodies: list[str] = field(default_factory=list)   # 干员本体模板（在备战区里找）
    template_auto_sell: list[bool] = field(default_factory=list)  # 买后是否立即卖
    # 是否「精锐后再卖」：先留着，累计三张合成精锐；领完精锐奖励后在备战区卖掉这张精锐。
    template_elite_sell: list[bool] = field(default_factory=list)
    template_use_coins: list[bool] = field(default_factory=list)  # 买后是否自动用装备槽里的金币
    bench_region_left: Optional[int] = None
    bench_region_top: Optional[int] = None
    bench_region_width: Optional[int] = None
    bench_region_height: Optional[int] = None
    sell_key: str = "X"
    coin_sell_use_drag: bool = False    # 用完金币后是否拖到右下角出售；False=按X（默认，更稳定）
    sell_select_offset_y: int = 80      # 点击/拖动选中点的向下偏移（避开上方的装备槽）
    sell_min_inliers: int = 8           # 本体特征匹配的最少内点数
    sell_after_buy_ms: int = 500        # 购买后等多久再去备战区找本体
    sell_after_select_ms: int = 1000    # 点击本体后等多久再按出售键/拖拽（太短时无效）
    sell_after_key_ms: int = 250        # 按出售键后等多久再检查是否卖出去
    # ---- 买后自动用金币（备战区上方的装备槽） ----
    coin_region_left: Optional[int] = None
    coin_region_top: Optional[int] = None
    coin_region_width: Optional[int] = None
    coin_region_height: Optional[int] = None
    # 自定义金币模板；空列表表示使用随程序附带的内置金币模板。
    # 修改分辨率/窗口大小后内置模板可能不匹配，可在界面「金币识别模板」重新截取。
    coin_templates: list[str] = field(default_factory=list)
    coin_match_threshold: float = 0.70
    coin_drag_hold_ms: int = 120        # 按住金币后先停多久再拖动
    coin_drag_steps: int = 12           # 分几步移动到干员
    coin_drag_step_ms: int = 20         # 每步之间间隔
    coin_after_drag_ms: int = 350       # 放开鼠标后等多久再检查金币是否消失
    coin_zoom_scale: float = 1.195      # 拿起装备时游戏会放大现场（视频实测约 1.195 倍）
    coin_drop_offset_y: int = 90        # 落点相对于本体 SIFT 中心的向下偏移（更靠近脚下位置）
    # ---- 自动读资金 / 每张模板的最低资金条件（v2.6.0） ----
    # 与 templates 一一对应；缺省/长度不足按 0 处理（0=不限制，始终可买）。
    template_min_funds: list[int] = field(default_factory=list)
    money_region_left: Optional[int] = None
    money_region_top: Optional[int] = None
    money_region_width: Optional[int] = None
    money_region_height: Optional[int] = None
    money_templates: list[str] = field(default_factory=list)  # 由界面用内置数字模板填充
    money_digit_threshold: float = 0.80  # 单个数字与内置 0~9 模板的相关系数门槛

    # ---- 序列化 ----
    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict) -> "ClickerConfig":
        cfg = cls()
        if not isinstance(data, dict):
            return cfg
        valid = {f.name for f in fields(cls)}
        for key, value in data.items():
            if key not in valid:
                continue
            try:
                if key in ("click_x", "click_y", "click_interval_ms", "detect_interval_ms",
                           "after_trigger_ms", "hit_clicks", "verify_delay_ms",
                           "offset_x", "offset_y", "region_left",
                           "region_top", "region_width", "region_height",
                           "bench_region_left", "bench_region_top", "bench_region_width",
                           "bench_region_height", "sell_min_inliers", "sell_after_buy_ms",
                           "sell_after_select_ms", "sell_after_key_ms",
                           "coin_region_left", "coin_region_top", "coin_region_width",
                           "coin_region_height", "coin_drag_hold_ms", "coin_drag_steps",
                           "coin_drag_step_ms", "coin_after_drag_ms", "coin_drop_offset_y",
                           "sell_select_offset_y", "reward_confirm_delay_ms",
                           "money_region_left", "money_region_top", "money_region_width",
                           "money_region_height"):
                    value = None if value is None else int(value)
                elif key in ("threshold", "coin_match_threshold", "coin_zoom_scale",
                             "reward_match_threshold", "money_digit_threshold",
                             "ui_font_scale"):
                    value = float(value)
                elif key == "templates":
                    value = [str(x) for x in (value or [])]
                elif key == "template_enabled":
                    value = [bool(x) for x in (value or [])]
                elif key == "template_names":
                    value = [str(x) for x in (value or [])]
                elif key == "template_ocr_keywords":
                    value = [str(x) for x in (value or [])]
                elif key == "template_kind":
                    value = ["equipment" if str(x).strip().lower() == "equipment" else "operator"
                             for x in (value or [])]
                elif key == "template_bodies":
                    value = [str(x) for x in (value or [])]
                elif key == "template_auto_sell":
                    value = [bool(x) for x in (value or [])]
                elif key == "template_elite_sell":
                    value = [bool(x) for x in (value or [])]
                elif key == "template_use_coins":
                    value = [bool(x) for x in (value or [])]
                elif key == "template_min_funds":
                    value = [max(0, int(x)) for x in (value or [])]
                elif key == "coin_templates":
                    value = [str(x) for x in (value or [])]
                elif key == "money_templates":
                    value = [str(x) for x in (value or [])]
                elif key == "reward_exclude_templates":
                    value = [str(x) for x in (value or [])]
                elif key == "reward_exclude_names":
                    value = [str(x) for x in (value or [])]
                elif key == "reward_exclude_enabled":
                    value = [bool(x) for x in (value or [])]
                elif key in ("relative_to_window", "foreground_only", "corner_stop", "single_trigger",
                             "verify_click", "coin_sell_use_drag", "stop_on_error",
                             "reward_enabled", "reward_auto_sell"):
                    value = bool(value)
                else:
                    value = str(value)
            except (TypeError, ValueError):
                continue
            setattr(cfg, key, value)
        return cfg

    def clone(self) -> "ClickerConfig":
        return ClickerConfig.from_dict(self.to_dict())

    def enabled_template_indices(self) -> list[int]:
        """返回参与识别的模板下标；旧配置没有 template_enabled 时默认全部启用。"""
        flags = self.template_enabled
        return [i for i in range(len(self.templates))
                if i >= len(flags) or bool(flags[i])]

    def template_kind_at(self, index: int) -> str:
        """返回模板属于「干员图像识别」还是「装备图像识别」。"""
        if 0 <= index < len(self.template_kind):
            raw = str(self.template_kind[index]).strip().lower()
            return "equipment" if raw == "equipment" else "operator"
        return "operator"

    def operator_template_indices(self) -> list[int]:
        return [i for i in range(len(self.templates))
                if self.template_kind_at(i) == "operator"]

    def equipment_template_indices(self) -> list[int]:
        return [i for i in range(len(self.templates))
                if self.template_kind_at(i) == "equipment"]

    def auto_sell_template_indices(self) -> list[int]:
        """返回已开启“买后立即卖”的模板下标；旧配置没有该列表时全部为关。"""
        flags = self.template_auto_sell
        return [i for i in range(len(self.templates)) if i < len(flags) and bool(flags[i])]

    def elite_sell_template_indices(self) -> list[int]:
        """返回已开启“精锐后再卖”的模板下标；旧配置没有该列表时全部为关。"""
        flags = self.template_elite_sell
        return [i for i in range(len(self.templates)) if i < len(flags) and bool(flags[i])]

    def use_coins_template_indices(self) -> list[int]:
        """返回已开启“买后自动用金币”的模板下标；旧配置默认全关。"""
        flags = self.template_use_coins
        return [i for i in range(len(self.templates)) if i < len(flags) and bool(flags[i])]

    def enabled_reward_exclude_indices(self) -> list[int]:
        """返回领奖时要主动避开的干员模板下标；旧配置缺 enabled 列表时全部视为启用。"""
        return [i for i in range(len(self.reward_exclude_templates))
                if i >= len(self.reward_exclude_enabled) or bool(self.reward_exclude_enabled[i])]

    # ---- 校验 ----
    def region_tuple(self) -> Optional[tuple[int, int, int, int]]:
        if None in (self.region_left, self.region_top, self.region_width, self.region_height):
            return None
        return (int(self.region_left), int(self.region_top),
                int(self.region_width), int(self.region_height))

    def bench_region_tuple(self) -> Optional[tuple[int, int, int, int]]:
        if None in (self.bench_region_left, self.bench_region_top,
                    self.bench_region_width, self.bench_region_height):
            return None
        return (int(self.bench_region_left), int(self.bench_region_top),
                int(self.bench_region_width), int(self.bench_region_height))

    def coin_region_tuple(self) -> Optional[tuple[int, int, int, int]]:
        if None in (self.coin_region_left, self.coin_region_top,
                    self.coin_region_width, self.coin_region_height):
            return None
        return (int(self.coin_region_left), int(self.coin_region_top),
                int(self.coin_region_width), int(self.coin_region_height))

    def money_region_tuple(self) -> Optional[tuple[int, int, int, int]]:
        if None in (self.money_region_left, self.money_region_top,
                    self.money_region_width, self.money_region_height):
            return None
        return (int(self.money_region_left), int(self.money_region_top),
                int(self.money_region_width), int(self.money_region_height))

    def validate(self) -> None:
        """检查是否可以开始运行；不合法时抛出带中文说明的 ValueError。"""
        if self.click_x is None or self.click_y is None:
            raise ValueError("请先设置「连点位置」（可以点右侧的「拾取」）。")
        if not (10 <= self.click_interval_ms <= 60000):
            raise ValueError("「连点间隔」需要在 10 ~ 60000 毫秒之间。")
        if not (10 <= self.detect_interval_ms <= 60000):
            raise ValueError("「识别间隔」需要在 10 ~ 60000 毫秒之间。")
        if not (0 <= self.after_trigger_ms <= 60000):
            raise ValueError("「触发后等待」需要在 0 ~ 60000 毫秒之间。")
        if not (1 <= self.hit_clicks <= 10):
            raise ValueError("「命中后点击次数」需要在 1 ~ 10 之间（购买干员用 2 次）。")
        if not (0 <= self.verify_delay_ms <= 5000):
            raise ValueError("「复核等待」需要在 0 ~ 5000 毫秒之间。")
        if not (0.0 <= self.threshold <= 1.0):
            raise ValueError("「匹配阈值」需要在 0.00 ~ 1.00 之间。")
        if not (0.0 < self.reward_match_threshold <= 1.0):
            raise ValueError("「晋升奖励目标匹配阈值」需要在 0.00 ~ 1.00 之间。")
        if not (0 <= self.reward_confirm_delay_ms <= 5000):
            raise ValueError("「晋升奖励复核等待」需要在 0 ~ 5000 毫秒之间。")
        if not self.templates:
            raise ValueError("请先添加至少一张「识别图像」。")
        if not self.enabled_template_indices():
            raise ValueError("「干员图像识别」和「装备图像识别」里还没有启用的模板，请至少启用一张。")
        for i in self.equipment_template_indices():
            name = (str(self.template_names[i]).strip()
                    if i < len(self.template_names) and str(self.template_names[i]).strip()
                    else Path(self.templates[i]).stem)
            if ((i < len(self.template_auto_sell) and self.template_auto_sell[i])
                    or (i < len(self.template_elite_sell) and self.template_elite_sell[i])):
                raise ValueError(f"模板「{name}」在「装备图像识别」里，不能开启卖干员策略。")
            if i < len(self.template_use_coins) and self.template_use_coins[i]:
                raise ValueError(f"模板「{name}」在「装备图像识别」里，不能开启「买后自动用金币」。")
        if self.region_tuple() is None:
            raise ValueError("请先标定「检测区域」（或者手动填入 左, 上, 宽, 高）。")
        r = self.region_tuple()
        assert r is not None
        if r[2] <= 0 or r[3] <= 0:
            raise ValueError("检测区域的宽和高必须大于 0。")
        auto_sell = self.auto_sell_template_indices()
        elite_sell = self.elite_sell_template_indices()
        for i in auto_sell:
            if i < len(self.template_elite_sell) and self.template_elite_sell[i]:
                raise ValueError(f"模板「{Path(self.templates[i]).name}」不能同时开启「买后立即卖」和「精锐后再卖」。")
        sell_like = sorted(set(auto_sell) | set(elite_sell))
        if sell_like:
            if self.hit_clicks != 2:
                raise ValueError("已开启卖干员策略时，「命中后点击」必须是 2 次（选中 + 确认购买）。")
            if self.bench_region_tuple() is None:
                raise ValueError("已开启卖干员策略，请先标定「备战区区域」（或者手动填入 左, 上, 宽, 高）。")
            b = self.bench_region_tuple()
            assert b is not None
            if b[2] <= 0 or b[3] <= 0:
                raise ValueError("备战区区域的宽和高必须大于 0。")
            if not (1 <= self.sell_min_inliers <= 100):
                raise ValueError("「本体识别匹配点」需要在 1 ~ 100 之间。")
            if not (0 <= self.sell_after_buy_ms <= 5000):
                raise ValueError("「买后等待」需要在 0 ~ 5000 毫秒之间。")
            if not (0 <= self.sell_after_select_ms <= 5000):
                raise ValueError("「选中后等待」需要在 0 ~ 5000 毫秒之间。")
            if not (0 <= self.sell_after_key_ms <= 5000):
                raise ValueError("「出售键后等待」需要在 0 ~ 5000 毫秒之间。")
            if not (-100 <= self.sell_select_offset_y <= 300):
                raise ValueError("「出售选中点偏移」需要在 -100 ~ 300 之间。")
            key = str(self.sell_key or "").strip().upper()
            if len(key) != 1 or not (key.isascii() and key.isalnum()):
                raise ValueError("「出售键」需要是单个字母或数字，例如 X。")
            if elite_sell and not self.reward_enabled:
                raise ValueError("已开启「精锐后再卖」，需要开启「自动处理精锐晋升奖励」（精锐奖励领完才算精锐）。")
            for i in sell_like:
                body = str(self.template_bodies[i]).strip() if i < len(self.template_bodies) else ""
                if not body:
                    how = "买后立即卖" if i in auto_sell else "精锐后再卖"
                    raise ValueError(f"模板「{Path(self.templates[i]).name}」已开启「{how}」，但还没设置干员本体模板。")
        use_coins = self.use_coins_template_indices()
        if use_coins:
            if self.coin_region_tuple() is None:
                raise ValueError("已开启「买后自动用金币」，请先标定「装备槽区域」（或者手动填入 左, 上, 宽, 高）。")
            cr = self.coin_region_tuple()
            assert cr is not None
            if cr[2] <= 0 or cr[3] <= 0:
                raise ValueError("装备槽区域的宽和高必须大于 0。")
            if not self.coin_templates:
                raise ValueError("没有可用的金币模板（请在「金币识别模板」截屏添加，或点「用内置」）。")
            if not (0.0 < self.coin_match_threshold <= 1.0):
                raise ValueError("金币匹配阈值需要在 0.00 ~ 1.00 之间。")
            if not (1 <= self.coin_drag_steps <= 200):
                raise ValueError("金币拖动步数需要在 1 ~ 200 之间。")
            if not (10 <= self.coin_drag_hold_ms <= 5000):
                raise ValueError("金币按住时间需要在 10 ~ 5000 毫秒之间。")
            if not (1 <= self.coin_drag_step_ms <= 1000):
                raise ValueError("金币拖动步间隔需要在 1 ~ 1000 毫秒之间。")
            if not (0 <= self.coin_after_drag_ms <= 5000):
                raise ValueError("金币拖完后等待需要在 0 ~ 5000 毫秒之间。")
            if not (0.8 <= self.coin_zoom_scale <= 1.5):
                raise ValueError("金币拖拽取景缩放系数需要在 0.80 ~ 1.50 之间。")
            if not (-100 <= self.coin_drop_offset_y <= 300):
                raise ValueError("金币落点向下偏移需要在 -100 ~ 300 之间。")
            for i in use_coins:
                auto_ok = i < len(self.template_auto_sell) and self.template_auto_sell[i]
                elite_ok = i < len(self.template_elite_sell) and self.template_elite_sell[i]
                if not (auto_ok or elite_ok):
                    raise ValueError(
                        f"模板「{Path(self.templates[i]).name}」已开启「买后自动用金币」，"
                        "请同时开启「买后立即卖」或「精锐后再卖」。"
                    )
        min_fund_indices = []
        for i in self.enabled_template_indices():
            amount = int(self.template_min_funds[i]) if i < len(self.template_min_funds) else 0
            if amount < 0:
                raise ValueError(f"模板「{Path(self.templates[i]).name}」的「最低资金」不能小于 0。")
            if amount > 0:
                min_fund_indices.append(i)
        if min_fund_indices:
            mr = self.money_region_tuple()
            if mr is None:
                raise ValueError("有模板设置了「最低资金」条件，请先在高级设置里标定「资金数字区域」。")
            if mr[2] <= 0 or mr[3] <= 0:
                raise ValueError("资金数字区域的宽和高必须大于 0。")
            if not (0.0 < self.money_digit_threshold <= 1.0):
                raise ValueError("「资金数字匹配阈值」需要在 0.00 ~ 1.00 之间。")
            if len(self.money_templates) < 10:
                raise ValueError("资金数字模板不完整（需要 0~9 共10张内置模板）。")
        if self.relative_to_window and not self.target_window.strip():
            raise ValueError("已勾选「坐标相对目标窗口」，请填写目标窗口标题（例如：明日方舟）。")
        if self.foreground_only and not self.target_window.strip():
            raise ValueError("已开启「仅当目标窗口在前台时点击」，请填写目标窗口标题。")
        if not (0.80 <= self.ui_font_scale <= 1.40):
            raise ValueError("「界面字号」需要在 0.80 ~ 1.40 之间。")
        if self.reward_auto_sell:
            if not self.reward_enabled:
                raise ValueError("已开启「自动卖出奖励干员」，需要同时开启「自动处理精锐晋升奖励」。")
            if self.bench_region_tuple() is None:
                raise ValueError("已开启「自动卖出奖励干员」，请先标定「备战区区域」。")

    def geometry_problems(self, window_width: int, window_height: int) -> list[str]:
        """检查当前窗口客户区是否还容得下已标定的区域/点击点。

        相对窗口坐标保存的是物理像素。窗口被拖动改小/分辨率改了以后，旧坐标可能
        落到游戏窗口之外，继续点击就会点到桌面或其它程序窗口（甚至拖到窗口边框）。
        这里在启动前和运行中每次实际点击前都做硬校验；只允许很小的边缘裁切误差。
        """
        if not self.relative_to_window:
            return []
        w, h = int(window_width), int(window_height)
        if w <= 0 or h <= 0:
            return [f"无法获取有效游戏客户区大小（{w}×{h}），拒绝自动点击。"]
        tolerance = max(20, int(max(w, h) * 0.015))
        problems: list[str] = []
        if self.click_x is not None and self.click_y is not None:
            x, y = int(self.click_x), int(self.click_y)
            if not (0 <= x < w and 0 <= y < h):
                problems.append(
                    f"连点/刷新位置 ({x},{y}) 超出当前游戏客户区 {w}×{h}；"
                    "继续会点到其它窗口。"
                )

        def check_region(label: str, rect: Optional[tuple[int, int, int, int]]) -> None:
            if rect is None:
                return
            l, t, rw, rh = rect
            right, bottom = l + rw, t + rh
            if l < 0 or t < 0 or right > w + tolerance or bottom > h + tolerance:
                problems.append(
                    f"{label} ({l},{t},{rw},{rh}) 右下角({right},{bottom}) 超出"
                    f"当前游戏客户区 {w}×{h}。"
                )

        check_region("检测区域", self.region_tuple())
        enabled = self.enabled_template_indices()
        needs_money = any(
            i < len(self.template_min_funds) and int(self.template_min_funds[i]) > 0
            for i in enabled
        )
        if needs_money:
            check_region("资金数字区域", self.money_region_tuple())
        if (self.auto_sell_template_indices() or self.elite_sell_template_indices()
                or self.reward_auto_sell):
            check_region("备战区区域", self.bench_region_tuple())
        if self.use_coins_template_indices():
            check_region("装备槽区域", self.coin_region_tuple())
        return problems


@dataclass
class EngineState:
    running: bool = False
    hits: int = 0
    started_at: float = 0.0
    elapsed: float = 0.0
    score: float = 0.0
    funds: Optional[int] = None      # 最近一次读到的资金；None=还没读过/当前不可用
    stop_reason: str = ""
    last_error: str = ""


# ---------------------------------------------------------------------------
# 文本 / 数值辅助函数
# ---------------------------------------------------------------------------

_REGION_SPLIT = re.compile(r"[,，;；\s]+")


def parse_region_text(text: str) -> tuple[int, int, int, int]:
    """把 “1078, 1159, 1569, 306” 这类的文本解析成 (left, top, width, height)。"""
    text = (text or "").strip()
    if not text:
        raise ValueError("检测区域还没有设置。")
    parts = [p for p in _REGION_SPLIT.split(text) if p]
    if len(parts) != 4:
        raise ValueError("检测区域需要 4 个数字，用逗号分隔：左, 上, 宽, 高。")
    try:
        left, top, width, height = (int(p) for p in parts)
    except ValueError as exc:
        raise ValueError("检测区域的 4 项都必须是整数。") from exc
    if width <= 0 or height <= 0:
        raise ValueError("检测区域的宽和高必须大于 0。")
    return left, top, width, height


def format_region_text(left: int, top: int, width: int, height: int) -> str:
    return f"{int(left)}, {int(top)}, {int(width)}, {int(height)}"


def normalize_rect(x1: int, y1: int, x2: int, y2: int) -> tuple[int, int, int, int]:
    """由鼠标两次记录的任意对角坐标得到规范化的 (left, top, width, height)。"""
    left, right = sorted((int(x1), int(x2)))
    top, bottom = sorted((int(y1), int(y2)))
    return left, top, right - left, bottom - top


def clamp_score(score: float) -> float:
    if not math.isfinite(score):
        return 0.0
    return max(0.0, min(1.0, float(score)))


# ---------------------------------------------------------------------------
# 模板读取 / 匹配
# ---------------------------------------------------------------------------


def load_template(path: str | Path) -> TemplateImage:
    """读取一张图片为 RGB 模板。

    - 带透明通道的 png（比如截图工具抠的图）会铺在深色底上再转 RGB；
    - 不存在 / 损坏 / 不支持的文件会抛出带说明的异常。
    """
    from PIL import Image, UnidentifiedImageError

    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到模板图片：{p}")
    try:
        with Image.open(p) as im:
            im.load()
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (24, 24, 24, 255))
                bg.alpha_composite(rgba)
                rgb = bg.convert("RGB")
            else:
                rgb = im.convert("RGB")
            arr = np.ascontiguousarray(np.asarray(rgb, dtype=np.uint8))
    except UnidentifiedImageError as exc:
        raise ValueError(f"不是可识别的图片：{p.name}") from exc
    if arr.ndim != 3 or arr.shape[0] < 2 or arr.shape[1] < 2:
        raise ValueError(f"模板图片太小或格式异常：{p.name}")
    return TemplateImage(path=str(p), rgb=arr)


def load_templates(paths: Sequence[str | Path]) -> list[TemplateImage]:
    return [load_template(p) for p in paths]


def match_one(screen_rgb: np.ndarray, template: TemplateImage) -> MatchResult:
    """用归一化互相关 (TM_CCOEFF_NORMED) 找一张模板的最佳位置。"""
    if screen_rgb is None:
        return MatchResult()
    sh, sw = screen_rgb.shape[:2]
    th, tw = template.height, template.width
    if th > sh or tw > sw:
        return MatchResult()
    result = cv2.matchTemplate(screen_rgb, template.rgb, cv2.TM_CCOEFF_NORMED)
    _min_v, max_v, _min_l, max_l = cv2.minMaxLoc(result)
    score = float(max_v)
    if not math.isfinite(score):
        score = 0.0
    return MatchResult(score=score, x=int(max_l[0]), y=int(max_l[1]),
                       template_width=tw, template_height=th)


def best_match(screen_rgb: np.ndarray,
               templates: Sequence[TemplateImage]) -> MatchResult:
    """在所有模板中取分数最高的一个。"""
    best = MatchResult()
    for idx, template in enumerate(templates):
        r = match_one(screen_rgb, template)
        if r.score > best.score:
            r.template_index = idx
            best = r
    return best


def find_template_matches(screen_rgb: np.ndarray,
                          templates: Sequence[TemplateImage],
                          threshold: float = 0.0,
                          max_results: int = 8,
                          nms_radius: int = 24) -> list[MatchResult]:
    """找出所有分数 ≥ threshold 的匹配位置（非极大值抑制后按分数从高到低）。

    金币一次可能掉多枚，装备槽也可能有多枚并存；`best_match()` 只返回最高分，
    不够用来判断“拖完一枚以后还剩几枚”。这里对每个模板分别取多个峰值再合并。
    """
    if screen_rgb is None or not templates:
        return []
    candidates: list[MatchResult] = []
    for idx, template in enumerate(templates):
        if template.height > screen_rgb.shape[0] or template.width > screen_rgb.shape[1]:
            continue
        try:
            heat = cv2.matchTemplate(screen_rgb, template.rgb, cv2.TM_CCOEFF_NORMED)
        except cv2.error:
            continue
        for _ in range(max_results):
            _min_v, max_v, _min_l, max_l = cv2.minMaxLoc(heat)
            score = float(max_v)
            if not math.isfinite(score) or score < threshold:
                break
            candidates.append(MatchResult(
                score=score, x=int(max_l[0]), y=int(max_l[1]), template_index=idx,
                template_width=template.width, template_height=template.height,
            ))
            px, py = int(max_l[0]), int(max_l[1])
            heat[max(0, py - nms_radius):py + nms_radius + 1,
                 max(0, px - nms_radius):px + nms_radius + 1] = -1.0

    chosen: list[MatchResult] = []
    for candidate in sorted(candidates, key=lambda r: r.score, reverse=True):
        cx, cy = candidate.center
        if any((cx - old.center[0]) ** 2 + (cy - old.center[1]) ** 2
               < nms_radius * nms_radius for old in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) >= max_results:
            break
    return chosen


def find_reward_option_centers(shot: np.ndarray) -> list[tuple[int, int]]:
    """在商店区域截图里找「精锐晋升奖励」的三个免费选项（0 费徽章）。

    奖励界面长得像商店，但只有右半边三个选项，每个右上角都有青绿色的 0。
    先按颜色找这些青绿色小数字，再要求它们组成**真实的奖励页布局**：
    恰好 3 个、都在画面上部靠右、在同一行且左右等距。普通商店里成排的绿色
    等阶小标（III 等）曾经被旧版“≥3 个同一行”条件误认成奖励页，导致默认
    点击最左边而乱买牌/死循环，所以这里宁可认不出，也不能把普通画面当奖励。
    返回按 x 从左到右排序的圆心（相对于 shot）。
    """
    if shot is None or shot.ndim != 3 or shot.shape[0] < 50 or shot.shape[1] < 200:
        return []
    try:
        hsv = cv2.cvtColor(shot, cv2.COLOR_RGB2HSV)
        mask = cv2.inRange(
            hsv, np.array([60, 80, 80], dtype=np.uint8),
            np.array([82, 255, 255], dtype=np.uint8),
        )
        count, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask, 8)
    except cv2.error:
        return []
    dots: list[tuple[int, int]] = []
    for i in range(1, count):
        area = int(stats[i, cv2.CC_STAT_AREA])
        width = int(stats[i, cv2.CC_STAT_WIDTH])
        height = int(stats[i, cv2.CC_STAT_HEIGHT])
        if 130 <= area <= 500 and 15 <= width <= 42 and 18 <= height <= 38:
            dots.append((int(round(float(centroids[i][0]))),
                         int(round(float(centroids[i][1])))))
    if len(dots) < 3:
        return []
    h, w = shot.shape[:2]
    # 用不同的 y 值各试一行；必须恰好3个。4个（或更多）不在奖励页，直接不认。
    for _x, y in sorted(set(dots), key=lambda p: (p[1], p[0])):
        row = sorted(p for p in dots if abs(p[1] - y) <= 10)
        if len(row) != 3:
            continue
        xs = [p[0] for p in row]
        # 真实奖励三选一在商店区域右侧、靠近顶部；普通商店的等阶标多在下方队伍里。
        if xs[0] < w * 0.55 or xs[-1] > w * 0.995:
            continue
        if sum(p[1] for p in row) / 3.0 > h * 0.22:
            continue
        # 三张奖励卡等宽等距，徽章圆心也应近似等距；三个随机绿点不能凑巧蒙混过关。
        gap1 = xs[1] - xs[0]
        gap2 = xs[2] - xs[1]
        if abs(gap1 - gap2) > max(4, int(round((gap1 + gap2) / 2.0 * 0.04))):
            continue
        span = xs[2] - xs[0]
        if not (w * 0.22 <= span <= w * 0.42):
            continue
        return row
    return []


def match_reward_options(shot: np.ndarray,
                         templates: Sequence[TemplateImage],
                         centers: Sequence[tuple[int, int]]) -> list[MatchResult]:
    """把一组模板分别匹配到三个奖励选项，返回每个选项上的最佳匹配。

    奖励选项的卡面中心可由青绿色0费徽章的位置推算：徽章往左62px、往下264px
    就是卡面中部的可点击位置（现有 reward_target 测试模板的实测匹配中心也
    落在同一张卡的范围内）。普通商店/场上其它位置的强匹配不会算到选项上。
    template_index 是传入 templates 的下标；没有匹配时保持 -1 / score=0。
    """
    results = [MatchResult() for _ in centers]
    if shot is None or not templates or len(centers) != 3:
        return results
    expected_x = [x - 62 for x, _y in centers]
    pitch = max(1.0, (expected_x[-1] - expected_x[0]) / 2.0)
    max_dy = max(140.0, shot.shape[0] * 0.45)
    for idx, template in enumerate(templates):
        r = match_one(shot, template)
        r.template_index = idx
        cx, cy = r.center
        k = min(range(len(centers)), key=lambda i: abs(cx - expected_x[i]))
        if abs(cx - expected_x[k]) > pitch * 0.50:
            continue
        if abs(cy - (centers[k][1] + 264)) > max_dy:
            continue
        if r.score > results[k].score:
            results[k] = r
    return results


REWARD_OCR_NAME_MIN_CONFIDENCE = 0.80
# 商店名称条实测OCR置信度会略低（水风絮0.801、么忍冬0.798），名称量更大，
# 下探到0.75；仍会做完整名称匹配与“必须是底部名字行”的过滤，低置信度噪声不买。
SHOP_OCR_NAME_MIN_CONFIDENCE = 0.75
# 单字名（锏/山/余/遥/年/夕/令/黍等）的OCR置信度天然偏低：2026-12-29实测
# “锏”正确识别时仅0.56~0.82，旧门槛0.75导致始终不买。仅对单字候选下探到
# 0.50；仍要求与配置名全等（最多一个ASCII前缀噪声）且通过底部名字行过滤。
SHOP_OCR_SINGLE_CHAR_MIN_CONFIDENCE = 0.50


def normalize_reward_ocr_name(text: object) -> str:
    """干员名OCR比较用：只保留字母/数字/汉字并小写，去掉空格、标点。"""
    return "".join(ch.lower() for ch in str(text or "") if ch.isalnum())


def same_reward_operator_name(a: object, b: object) -> bool:
    """判断奖励OCR名与模板名是否同一名干员，用于避免两个卖出策略重复找同一精锐。"""
    ka, kb = normalize_reward_ocr_name(a), normalize_reward_ocr_name(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    # OCR偶发漏首字（实拍机械师→“械师”），允许二字以上的包含关系以防重复出售。
    return ((len(ka) >= 2 and len(kb) >= 2 and (ka in kb or kb in ka))
            or operator_title_ocr_close(ka, kb))


def operator_title_ocr_close(a: object, b: object) -> bool:
    """详情大字名与领奖选项名是否仅差一个OCR字形错误（长名才允许，至少4字）。

    实拍：奖励选项把「缪尔赛思」读成「膠尔赛思」(0.911)，点开后的详情大字却
    清楚读回「缪尔赛思」(0.999)。若不比较近似字形，会把已正确选中的人误判为
    非目标而停止。只对长度≥4的归一化干员名允许Levenshtein距离≤1，短名仍从严。
    """
    ka, kb = normalize_reward_ocr_name(a), normalize_reward_ocr_name(b)
    if ka == kb:
        return bool(ka)
    if min(len(ka), len(kb)) < 4 or abs(len(ka) - len(kb)) > 1:
        return False
    # 单次插入/删除/替换距离：短字符串动态规划即可。
    prev = list(range(len(kb) + 1))
    for i, ca in enumerate(ka, 1):
        cur = [i]
        for j, cb in enumerate(kb, 1):
            cur.append(min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= 1


def is_shop_card_footer_ocr_text(text: object) -> bool:
    """卡片名字下方那行很小的英文字卡脚注（CLOSURE × SOPL / SYSTEM…的OCR噪声）。

    它不是另一张卡或另一行干员名，不能用于“候选上方特性词”的排除判定。
    OCR常把L读成1/把O读成0，这里只认ASCII且前几个字符为C-L-O近形的脚注。
    """
    key = normalize_reward_ocr_name(text)
    return (len(key) >= 5 and key.isascii()
            and key[0] == "c" and key[1] in ("l", "1", "i")
            and key[2] in ("o", "0"))


def parse_ocr_keywords(value: object) -> list[str]:
    """把用户填写的OCR辅助词/盟约词拆成去重列表；逗号、顿号、分号、空格都兼容。"""
    if isinstance(value, (list, tuple)):
        parts = [str(x) for x in value]
    else:
        parts = re.split(r"[,，、;；\s]+", str(value or ""))
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        text = str(part).strip()
        key = normalize_reward_ocr_name(text)
        if key and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def map_enabled_operator_keywords(template_keywords: Sequence[str],
                                  operator_local_indices: Sequence[int]) -> dict[int, str]:
    """把OCR辅助词按“全部启用模板”的局部下标建映射，供买卖流程取用。

    MatchResult.template_index包含装备模板；干员过滤列表的下标不能拿来直接索引。
    模板顺序里夹着装备时（例如 干员A、干员B、装备C、装备D、干员E、干员F），
    直接索引过滤后的干员词表会在E/F购买时越界，导致买后出售被跳过。
    """
    return {
        int(local_i): template_keywords[int(local_i)]
        for local_i in operator_local_indices
        if 0 <= int(local_i) < len(template_keywords)
    }


def match_ocr_candidate_name(text: object, normalized: dict[str, str]) -> Optional[str]:
    """把OCR文字对到配置显示名；允许OCR多一两个前后缀噪声，单字名必须全等。"""
    key = normalize_reward_ocr_name(text)
    if not key:
        return None
    canonical = normalized.get(key)
    if canonical is not None:
        return canonical
    # 单字名不允许中文前缀模糊，但OCR偶尔会在名字前多识一个拉丁/数字噪声
    # （实拍80帧“N遥”）；仅剥一个ASCII字符后全等才接受。
    if len(key) == 2 and key[0].isascii() and key[0].isalnum():
        single = normalized.get(key[1])
        if single is not None and len(normalize_reward_ocr_name(single)) == 1:
            return single
    # OCR前后多一两个噪声字（实拍曾见“入迷迭香”“水风絮”“4妮芙”“N魔王”）。
    longer = [candidate for candidate in normalized if len(candidate) >= 2 and candidate in key]
    shorter = ([candidate for candidate in normalized
                if len(key) >= 2 and key in candidate] if not longer else [])
    choices = longer or shorter
    if not choices:
        return None
    best_len = max(len(candidate) for candidate in choices)
    best = [candidate for candidate in choices if len(candidate) == best_len]
    if len(best) != 1:
        return None  # 多个相同长度的候选，有歧义就不猜
    return normalized[best[0]]


def classify_selected_operator_ocr(
    ocr_hits: Sequence[tuple[str, float, Sequence[int]]],
    expected_name: str,
    screen_width: int,
    screen_height: int,
    target_keywords: Sequence[str] = (),
) -> tuple[str, str]:
    """检查刚点击后游戏左侧详情面板是否真的是目标干员。

    返回 (状态, 看到的名字)：
    expected=左上角是目标名且出现了“出售/撤退”详情按钮；
    keyword_only=详情名没读准，但详情里读到了目标的OCR盟约辅助词（如锏的谢拉格）；
    shop_card=下栏出现“确认购买”（点到商店牌）；
    wrong_operator=出现了“出售/撤退”按钮但左上角不是目标/没读对；
    none=没有发现任何选中详情界面（这次点击大概根本没点中干员）。

    2026-12-30 12:47 再次实拍确认：即使 wrong_operator 确实看到了详情/出售按钮，
    ESC仍可能弹出退出模拟。因此分类只用于决定是否继续出售；Engine 在任何非
    expected/keyword_only 状态下都不会按ESC，只会停手并把取消交给用户。
    """
    expected_key = normalize_reward_ocr_name(expected_name)
    if not expected_key or screen_width <= 0 or screen_height <= 0:
        return "none", ""
    confirm_buy = False
    has_detail_button = False
    matched_keywords: list[str] = []
    keyword_terms = [
        (normalize_reward_ocr_name(k), str(k).strip())
        for k in parse_ocr_keywords(target_keywords)
        if normalize_reward_ocr_name(k)
    ]
    matched_title = ""
    titles: list[tuple[float, str]] = []
    for hit in ocr_hits:
        try:
            text, raw_score, raw_box = hit
            score = float(raw_score)
            x, y, w, h = (int(v) for v in raw_box[:4])
        except (TypeError, ValueError):
            continue
        text = str(text).strip()
        if not text or w <= 0 or h <= 0:
            continue
        norm = normalize_reward_ocr_name(text)
        if score >= 0.75 and norm == "确认购买":
            confirm_buy = True
        if score >= 0.75 and norm in ("出售", "撤退"):
            has_detail_button = True
        # 详情面板的干员名在左上方大字区域（实拍1920宽在x~24,y~325）。
        if (score >= 0.50 and x <= screen_width * 0.30
                and screen_height * 0.16 <= y <= screen_height * 0.48):
            titles.append((score, text))
            if (match_ocr_candidate_name(text, {expected_key: str(expected_name)}) is not None
                    or operator_title_ocr_close(text, expected_name)):
                matched_title = text
            for key_norm, key_display in keyword_terms:
                if (norm == key_norm or
                        (len(norm) > len(key_norm) and key_norm in norm)):
                    matched_keywords.append(key_display)
    if matched_title and has_detail_button:
        return "expected", matched_title
    if confirm_buy:
        # 此时详情名通常就是误点到的商店干员名，取置信度最高的大字用于日志。
        observed = max(titles, default=(0.0, ""))[1]
        return "shop_card", observed
    if has_detail_button:
        if matched_keywords:
            # 2026-12-30实拍：选中真锏后大字名没读出，但OCR在详情区域读到
            # “谢拉格”。它是目标自己配置的盟约辅助词，不是“选了别人的证据”。
            return "keyword_only", "、".join(dict.fromkeys(matched_keywords))
        observed = max(titles, default=(0.0, ""))[1]
        return "wrong_operator", observed
    return "none", ""


def match_shop_ocr_cards(
    ocr_hits: Sequence[tuple[str, float, Sequence[int]]],
    template_labels: Sequence[str],
    min_confidence: float = SHOP_OCR_NAME_MIN_CONFIDENCE,
    template_keywords: Optional[Sequence[str]] = None,
) -> list[MatchResult]:
    """实验版：用MaaOCR读到的商店卡名匹配启用的模板显示名，完全不比较模板图片。

    返回与 template_labels 等长的 MatchResult 列表；命中的结果 center 是OCR文字框
    中心（卡片名称条在卡片内部，点它即可选中卡），score 是OCR名字置信度，
    ocr_text 是OCR原文。未命中的为默认 MatchResult()。

    防误识：多字名只接受置信度≥0.75且与配置显示名对得上的文字；单字名因
    实测OCR分天然偏低，门槛单独下探到0.50，但必须全等并通过底行过滤。排除
    “卡面上方特性词恰好与某个单字干员名相同”等误匹配——候选框下方同一列
    若还有同等级文字，它就不是最底部的名字行。低置信度噪声、特性/职业/阵营
    文字不会参与。

    template_keywords（【MaaFW实验版】OCR辅助关键词/盟约词）：与模板一一对应，
    逗号分隔，全部词都出现在同一张卡上才算该模板命中；独立于显示名，不必重命名。
    名称OCR稳定读到显示名时直接用名字（source=name）；名字读错/分数低时，才用
    全部盟约词在同列共同确认（source=context）。例如锏的“卡西米尔、谢拉格、
    莱塔尼亚”在多个帧里名字被读成“铜”或读不出，但这三项仍清晰可见。
    """
    results = [MatchResult() for _ in template_labels]
    if not template_labels or not ocr_hits:
        return results
    normalized: dict[str, str] = {}
    label_to_index: dict[str, int] = {}
    for i, raw_label in enumerate(template_labels):
        key = normalize_reward_ocr_name(raw_label)
        if not key:
            continue
        normalized.setdefault(key, str(raw_label))
        label_to_index.setdefault(key, i)
    if not normalized:
        return results

    # 先整理出可用于“下方是否还有文字”判定的有效OCR框（含不匹配的普通文字）。
    boxes: list[tuple[str, float, int, int, int, int]] = []
    for hit in ocr_hits:
        try:
            text, raw_score, raw_box = hit
            score = float(raw_score)
            x, y, w, h = (int(v) for v in raw_box[:4])
        except (TypeError, ValueError):
            continue
        if w > 0 and h > 0 and score >= SHOP_OCR_SINGLE_CHAR_MIN_CONFIDENCE and str(text).strip():
            boxes.append((str(text), score, x, y, w, h))

    for text, score, x, y, w, h in boxes:
        canonical = match_ocr_candidate_name(text, normalized)
        if canonical is None:
            continue
        key = normalize_reward_ocr_name(canonical)
        required_confidence = (min(float(min_confidence), SHOP_OCR_SINGLE_CHAR_MIN_CONFIDENCE)
                               if len(key) == 1 else float(min_confidence))
        if score < required_confidence:
            continue
        # 排除卡面顶部特性/职业文字恰好等于目标名的情形：同一列下面还有更大或
        # 相近字号的OCR文字，就说明这个框不是底部大字的干员名。
        cy = y + h / 2.0
        has_lower_text_same_column = False
        for _otext, oscore, ox, oy, ow, oh in boxes:
            if oscore < 0.65:
                continue
            if is_shop_card_footer_ocr_text(_otext):
                continue
            # 名字行下方可能还有一行很小的英文字卡底“CLOSURE X SOPL…”；
            # 它只有名字字高约一半，不能把真正的名字误判成“上面一行”。
            if oh < max(10.0, h * 0.70):
                continue
            if oy + oh / 2.0 <= cy + max(4.0, h * 0.35):
                continue
            overlap = min(x + w, ox + ow) - max(x, ox)
            if overlap >= min(w, ow) * 0.30:
                has_lower_text_same_column = True
                break
        if has_lower_text_same_column:
            continue
        idx = label_to_index[key]
        previous = results[idx]
        if score > previous.score:
            cx, cy_i = x + w // 2, y + h // 2
            results[idx] = MatchResult(
                score=float(score), x=cx, y=cy_i, template_index=idx,
                template_width=0, template_height=0, ocr_text=text,
                ocr_source="name",
            )

    # ---- OCR辅助词/盟约词：名称读不出或被误认成别的字时的第二条识别依据 ----
    if isinstance(template_keywords, str):
        template_keywords = [template_keywords]
    if template_keywords:
        for idx, raw_keywords in enumerate(template_keywords):
            if idx >= len(results):
                continue
            tokens = parse_ocr_keywords(raw_keywords)
            if not tokens:
                continue
            wanted = [(normalize_reward_ocr_name(tok), tok) for tok in tokens]
            keyword_hits: list[list[tuple[float, str, int, int, int, int]]] = []
            for key, tok in wanted:
                hits_for: list[tuple[float, str, int, int, int, int]] = []
                for text, score, x, y, w, h in boxes:
                    if match_ocr_candidate_name(text, {key: tok}) is not None:
                        hits_for.append((score, text, x, y, w, h))
                keyword_hits.append(hits_for)
            if any(not hits for hits in keyword_hits):
                continue
            # 选命中数最少的关键词作锚，枚举它在某一列的命中框；其余每个关键词都必须
            # 在该列的横向范围内找到，否则不算同一张卡。
            anchor_pos = min(range(len(wanted)), key=lambda i: len(keyword_hits[i]))
            best_context: Optional[tuple[float, list[tuple[float, str, int, int, int, int]]]] = None
            for anchor in keyword_hits[anchor_pos]:
                anchor_cx = anchor[2] + anchor[4] / 2.0
                chosen: list[Optional[tuple[float, str, int, int, int, int]]] = [
                    None for _ in keyword_hits
                ]
                chosen[anchor_pos] = anchor
                for j, hits_for in enumerate(keyword_hits):
                    if j == anchor_pos:
                        continue
                    candidates = [
                        hit for hit in hits_for
                        if abs((hit[2] + hit[4] / 2.0) - anchor_cx) <= 80.0
                    ]
                    if not candidates:
                        break
                    chosen[j] = min(candidates, key=lambda hit: abs((hit[2] + hit[4] / 2.0) - anchor_cx))
                if any(hit is None for hit in chosen):
                    continue
                picked = [hit for hit in chosen if hit is not None]
                # 同一个OCR框不能同时充当你要求的两个不同关键词。
                if len({(hit[2], hit[3], hit[4], hit[5]) for hit in picked}) != len(picked):
                    continue
                min_score = min(hit[0] for hit in picked)
                if min_score < float(min_confidence):
                    continue
                if best_context is None or min_score > best_context[0]:
                    best_context = (min_score, picked)
            if best_context is None:
                continue
            min_score, picked = best_context
            if len(wanted) == 1:
                # 单关键词可以是名称OCR的别名（例如把常被误读成的字填进来）。
                hit = picked[0]
                click_x = hit[2] + hit[4] // 2
                click_y = hit[3] + hit[5] // 2
                raw_name = hit[1]
            else:
                # 多个盟约词位于名字上方：优先取同列中它们下方的那行OCR框中心
                # （哪怕名字被误读成“铜”，框的位置仍是正确的点击中心）。
                cluster_x = sum(hit[2] + hit[4] / 2.0 for hit in picked) / len(picked)
                context_bottom = max(hit[3] + hit[5] for hit in picked)
                below = [
                    hit for hit in boxes
                    if hit[1] >= 0.30 and not is_shop_card_footer_ocr_text(hit[0])
                    and abs((hit[2] + hit[4] / 2.0) - cluster_x) <= 20.0
                    and hit[3] >= context_bottom - 4 and hit[5] >= 20
                ]
                raw_name = ""
                if below:
                    # 名字行通常是该列最下面、宽度较宽的文字（误读成铜也算）。
                    name_hit = max(below, key=lambda hit: (hit[3], hit[1]))
                    click_x = name_hit[2] + name_hit[4] // 2
                    click_y = name_hit[3] + name_hit[5] // 2
                    raw_name = name_hit[0]
                else:
                    # 名字行OCR完全漏掉时，由盟约词在卡内的位置推算名称条中心。
                    click_x = int(round(cluster_x))
                    click_y = int(round(context_bottom + 25.0))
            cx, cy_i = int(click_x), int(click_y)
            context_result = MatchResult(
                score=float(min_score), x=cx, y=cy_i, template_index=idx,
                template_width=0, template_height=0, ocr_text=raw_name,
                ocr_source="context", ocr_context="、".join(tok for _k, tok in wanted),
            )
            if results[idx].template_index >= 0:
                # 名称和盟约同一帧同时命中：双重确认。保留名字框的点击中心/原文，
                # 记下盟约信息供日志和“无需再等250ms”的快速复核使用。
                results[idx].ocr_source = "name+context"
                results[idx].ocr_context = context_result.ocr_context
                results[idx].score = max(results[idx].score, context_result.score)
            else:
                results[idx] = context_result
    return results


def map_reward_ocr_names(
    centers: Sequence[tuple[int, int]],
    ocr_hits: Sequence[tuple[str, float, Sequence[int]]],
    candidate_names: Sequence[str],
    min_confidence: float = REWARD_OCR_NAME_MIN_CONFIDENCE,
) -> list[Optional[tuple[str, float]]]:
    """把奖励截图的OCR文字对到三张选项卡，返回每张卡匹配到的配置名。

    ocr_hits: [(识别文字, 置信度, [x,y,w,h]), ...]，坐标相对奖励截取区域。
    candidate_names: 当前启用的目标/排除模板显示名。只接受与配置名对得上的高
    置信度文字；普通特性字（维多利亚、助力等）与低置信度噪声不会参与。
    允许OCR前后多一个字（实拍曾见“入迷迭香”“水风絮”），但单字名必须全等。
    """
    result: list[Optional[tuple[str, float]]] = [None for _ in centers]
    if len(centers) != 3:
        return result
    normalized: dict[str, str] = {}
    for label in candidate_names:
        key = normalize_reward_ocr_name(label)
        if key and key not in normalized:
            normalized[key] = str(label)
    if not normalized:
        return result
    expected_x = [x - 62 for x, _y in centers]
    expected_y = [y + 264 for _x, y in centers]
    pitch = max(1.0, (expected_x[-1] - expected_x[0]) / 2.0)
    for hit in ocr_hits:
        try:
            raw_text, raw_score, raw_box = hit
            score = float(raw_score)
            x, y, w, h = (int(v) for v in raw_box[:4])
        except (TypeError, ValueError):
            continue
        if score < float(min_confidence) or w <= 0 or h <= 0:
            continue
        text = normalize_reward_ocr_name(raw_text)
        if not text:
            continue
        canonical = match_ocr_candidate_name(text, normalized)
        if canonical is None:
            continue
        cx, cy = x + w / 2.0, y + h / 2.0
        k = min(range(len(centers)), key=lambda i: abs(cx - expected_x[i]))
        if abs(cx - expected_x[k]) > pitch * 0.50:
            continue
        if abs(cy - expected_y[k]) > 180:
            continue
        old = result[k]
        if old is None or score > old[1]:
            result[k] = (canonical, score)
    return result


@dataclass
class BenchChangeResult:
    """领奖前后备战区截图的格位变化判定（实验：自动卖出奖励干员）。"""
    kind: str = "none"       # changed / none / ambiguous
    x: int = 0               # 变化区域的能量加权中心（相对备战区截图）
    y: int = 0
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)  # x0,y0,x1,y1（x1/y1不含）
    changed_pixels: int = 0
    regions: list[tuple[int, int, int, int]] = field(default_factory=list)
    reason: str = ""


def analyze_reward_bench_change(before: np.ndarray, after: np.ndarray) -> BenchChangeResult:
    """找领奖前后备战区中唯一显著的图像变化格位；有歧义时绝不给可点击结果。

    只在“奖励出现之前的正常画面”和“奖励消失后的正常画面”之间比较。
    新干员入队=空位变有人；同名合成=原格位图像变化。两者都表现为一块约一个
    身位宽的高能量变化区域。背景光效、波纹、单帧小动画通常小于阈值或过窄。
    任何多块/过宽变化（例如商店刷新、界面位移、动画未稳）一律判 ambiguous。
    """
    if (not isinstance(before, np.ndarray) or not isinstance(after, np.ndarray)
            or before.ndim != 3 or after.ndim != 3 or before.shape != after.shape):
        return BenchChangeResult(kind="ambiguous", reason="领奖前后备战区截图缺失或尺寸不一致")
    h, w = before.shape[:2]
    if h < 8 or w < 16:
        return BenchChangeResult(kind="ambiguous", reason="备战区截图太小")
    # 最大通道差对“同一个人升级后亮度/描边/配色改变”较敏感，比灰度差更稳。
    raw = cv2.absdiff(before.astype(np.uint8), after.astype(np.uint8)).max(axis=2)
    smooth = cv2.GaussianBlur(raw, (5, 5), 0)
    mask = (smooth >= 36).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    if not np.any(mask):
        return BenchChangeResult(kind="none", reason="没有显著变化")
    col_counts = np.count_nonzero(mask, axis=0)
    active = col_counts >= max(3, int(h * 0.018))
    # 同一身位里的边/手臂之间可能有几列不变；允许小空隙，但两处真正不同格位不合并。
    gap_tol = max(10, int(w * 0.025))
    runs: list[list[int]] = []
    start: Optional[int] = None
    last: Optional[int] = None
    for x in range(w):
        if not active[x]:
            continue
        if start is None:
            start = last = x
        elif x - int(last) <= gap_tol:
            last = x
        else:
            runs.append([int(start), int(last) + 1])
            start = last = x
    if start is not None and last is not None:
        runs.append([int(start), int(last) + 1])
    min_area = max(350, int(h * w * 0.001))
    max_width = max(160, int(w * 0.17))
    regions: list[tuple[int, int, int, int]] = []
    for x0, x1 in runs:
        sub = mask[:, x0:x1]
        if int(np.count_nonzero(sub)) < min_area:
            continue
        ys, xs = np.nonzero(sub)
        if len(xs) == 0:
            continue
        regions.append((x0 + int(xs.min()), int(ys.min()),
                        x0 + int(xs.max()) + 1, int(ys.max()) + 1))
    if not regions:
        return BenchChangeResult(kind="none", reason="只有零散噪声或过小的变化")
    if len(regions) > 1:
        return BenchChangeResult(
            kind="ambiguous", changed_pixels=int(np.count_nonzero(mask)),
            regions=regions,
            reason=f"发现{len(regions)}处相互分离的变化，不是唯一格位",
        )
    x0, y0, x1, y1 = regions[0]
    if x1 - x0 < max(18, int(w * 0.015)):
        return BenchChangeResult(
            kind="ambiguous", changed_pixels=int(np.count_nonzero(mask)),
            regions=regions, reason=f"变化区域仅{x1 - x0}px宽，太像动画噪声",
        )
    if x1 - x0 > max_width:
        return BenchChangeResult(
            kind="ambiguous", changed_pixels=int(np.count_nonzero(mask)),
            regions=regions, reason=f"变化区域宽{x1 - x0}px超过单格上限{max_width}px",
        )
    changed = int(np.count_nonzero(mask[:, x0:x1]))
    if changed < min_area:
        return BenchChangeResult(
            kind="none", changed_pixels=changed, regions=regions,
            reason=f"变化像素{changed}不足门槛{min_area}",
        )
    # 中心取平滑后差异能量加权位置，而不是外接框几何中心：描边/光效变化时
    # 加权中心仍更可能落在角色本体上，避免点空心框边缘。
    weights = smooth[:, x0:x1].astype(np.float64)
    yy, xx = np.indices(weights.shape)
    total = float(weights.sum())
    if total <= 0:
        return BenchChangeResult(kind="ambiguous", regions=regions, reason="变化区域权重为0")
    cx = int(round(float((weights * xx).sum()) / total)) + x0
    cy = int(round(float((weights * yy).sum()) / total))
    return BenchChangeResult(kind="changed", x=cx, y=cy, bbox=(x0, y0, x1, y1),
                             changed_pixels=changed, regions=regions,
                             reason=f"唯一变化格位，约{x1-x0}×{y1-y0}px/{changed}像素")


def find_reward_operator_candidate(before: np.ndarray, after: np.ndarray) -> BenchChangeResult:
    """从领奖前后备战区中找“新出现的奖励干员”候选格位。

    实战2026-12-30 13:46：买第三张诗怀雅触发精锐奖励时会有两处同时变化——
    旧诗怀雅合成精锐，以及领奖选到的克莱门莎占据新格位。旧“必须唯一变化”永远
    会拒绝。这里改为计算上半身带的差分成片能量，选最主导的强颜色变化作为奖励
    干员候选；精锐的金色发光/待机动画通常明显弱于换成另一名干员的变化。
    只给候选，不直接出售：Engine还必须OCR确认点击后详情名等于领奖时读到的名字。
    """
    if (not isinstance(before, np.ndarray) or not isinstance(after, np.ndarray)
            or before.ndim != 3 or after.ndim != 3 or before.shape != after.shape):
        return BenchChangeResult(kind="ambiguous", reason="领奖前后备战区截图缺失或尺寸不一致")
    h, w = before.shape[:2]
    if h < 20 or w < 80:
        return BenchChangeResult(kind="ambiguous", reason="备战区截图太小")
    # 领奖后可能出现横跨下部的半透明红色警告条；只看上部约六成，避开它。
    # 头部/上身仍是发现“换了个人”的最强区域。
    band_h = max(24, int(round(h * 0.62)))
    raw = cv2.absdiff(before[:band_h].astype(np.uint8), after[:band_h].astype(np.uint8)).max(axis=2)
    raw_f = raw.astype(np.float32)
    col_energy = raw_f.mean(axis=0)
    win_w = max(45, int(w * 0.035))
    if win_w >= w:
        return BenchChangeResult(kind="ambiguous", reason="备战区截图太窄")
    kernel = np.ones(win_w, dtype=np.float32) / float(win_w)
    window_energy = np.convolve(col_energy, kernel, mode="valid")
    peak_i = int(np.argmax(window_energy))
    peak = float(window_energy[peak_i])
    median = float(np.median(window_energy))
    if peak < max(12.0, median * 4.0):
        return BenchChangeResult(
            kind="none", reason=f"没有明显主导变化（峰值{peak:.1f}，背景中位{median:.1f}）")
    threshold = max(peak * 0.35, median * 3.0)
    seed_x = peak_i + win_w // 2
    xl = xr = seed_x
    while xl > 0 and col_energy[xl - 1] >= threshold:
        xl -= 1
    while xr + 1 < w and col_energy[xr + 1] >= threshold:
        xr += 1
    width = xr - xl + 1
    min_width = max(18, int(w * 0.015))
    max_width = max(120, int(w * 0.17))
    if width < min_width:
        return BenchChangeResult(
            kind="ambiguous", reason=f"主导变化仅{width}px宽，太窄不能确认是干员")
    if width > max_width:
        return BenchChangeResult(
            kind="ambiguous", reason=f"主导变化宽{width}px，超过单格上限{max_width}px")
    excess_x = np.maximum(col_energy[xl:xr + 1] - median * 1.5, 0.0)
    total_x = float(excess_x.sum())
    if total_x <= 0:
        return BenchChangeResult(kind="ambiguous", reason="变化区域加权为0")
    cx = int(round(float((excess_x * np.arange(xl, xr + 1)).sum()) / total_x))
    row_energy = raw_f[:, xl:xr + 1].mean(axis=1)
    total_y = float(row_energy.sum())
    cy = int(round(float((row_energy * np.arange(band_h)).sum()) / total_y)) if total_y > 0 else band_h // 2
    cy = max(0, min(band_h - 1, cy))
    strong = int(np.count_nonzero(raw_f >= 36.0))
    return BenchChangeResult(
        kind="candidate", x=cx, y=cy, bbox=(xl, 0, xr + 1, band_h),
        changed_pixels=strong, regions=[(xl, 0, xr + 1, band_h)],
        reason=f"最主导格位变化 峰值{peak:.1f}/背景{median:.1f}，宽{width}px，中心({cx},{cy})",
    )


def map_reward_ocr_visible_names(
    centers: Sequence[tuple[int, int]],
    ocr_hits: Sequence[tuple[str, float, Sequence[int]]],
    min_confidence: float = 0.85,
) -> list[Optional[tuple[str, float]]]:
    """读三张奖励选项各自的大字名字（不依赖它是否在购买模板里）。

    名字行比上方特性词更靠下，因此以“离名字基准行最近”为主、分数只为辅。
    实战出现过特性词「派坚守」0.954 略高分于真名「机械师」0.945，单看最高分
    会误把特性词当奖励名；垂直位置差分别是-42px与+3px，能明确区分。
    """
    result: list[Optional[tuple[str, float]]] = [None for _ in centers]
    if len(centers) != 3:
        return result
    expected_x = [x - 62 for x, _y in centers]
    expected_y = [y + 264 for _x, y in centers]
    pitch = max(1.0, (expected_x[-1] - expected_x[0]) / 2.0)
    best_dist: dict[int, float] = {}
    for hit in ocr_hits:
        try:
            raw_text, raw_score, raw_box = hit
            score = float(raw_score)
            x, y, w, h = (int(v) for v in raw_box[:4])
        except (TypeError, ValueError):
            continue
        if score < float(min_confidence) or w <= 0 or h <= 0:
            continue
        text = str(raw_text).strip()
        norm = normalize_reward_ocr_name(text)
        if not norm or len(norm) > 12:
            continue
        cx, cy = x + w / 2.0, y + h / 2.0
        k = min(range(len(centers)), key=lambda i: abs(cx - expected_x[i]))
        if abs(cx - expected_x[k]) > pitch * 0.42:
            continue
        if abs(cy - expected_y[k]) > 72:
            continue
        old = result[k]
        dist = abs(cy - expected_y[k])
        prev = best_dist.get(k)
        # 以到真实名字基准行的垂直距离为主；距离接近时再用OCR分数决胜。
        if old is None or dist < prev - 1.5 or (abs(dist - prev) <= 1.5 and score > old[1]):
            result[k] = (text, score)
            best_dist[k] = dist
    return result


def map_reward_ocr_keyword_names(
    centers: Sequence[tuple[int, int]],
    ocr_hits: Sequence[tuple[str, float, Sequence[int]]],
    keyword_rules: Sequence[tuple[str, str]],
    min_confidence: float = REWARD_OCR_NAME_MIN_CONFIDENCE,
) -> list[Optional[tuple[str, float, str]]]:
    """奖励三选一：名字被读错时，用已配置的盟约/辅助关键词确认是哪张选项。

    实拍锏在商店名被OCR读成「铜」，但卡面同列的卡西米尔/谢拉格/莱塔尼亚
    仍清晰。这里复用同一套“全部关键词在同一列”的安全匹配，再把命中的
    选项名还原为配置里的正式显示名。返回(正式名, 词置信度, 词串)。
    """
    result: list[Optional[tuple[str, float, str]]] = [None for _ in centers]
    if len(centers) != 3:
        return result
    labels: list[str] = []
    keywords: list[str] = []
    for raw_label, raw_keywords in keyword_rules:
        label = str(raw_label).strip()
        kw = str(raw_keywords or "").strip()
        if not normalize_reward_ocr_name(label) or not parse_ocr_keywords(kw):
            continue
        labels.append(label)
        keywords.append(kw)
    if not labels:
        return result
    matches = match_shop_ocr_cards(
        ocr_hits, labels, min_confidence=float(min_confidence),
        template_keywords=keywords,
    )
    expected_x = [x - 62 for x, _y in centers]
    pitch = max(1.0, (expected_x[-1] - expected_x[0]) / 2.0)
    for idx, match in enumerate(matches):
        if match.template_index < 0 or not match.ocr_context:
            continue
        cx = int(round(match.center[0]))
        k = min(range(len(centers)), key=lambda i: abs(cx - expected_x[i]))
        # 盟约词把卡片归到最近的三选一格；离得太远说明不是奖励选项卡。
        if abs(cx - expected_x[k]) > pitch * 0.50:
            continue
        old = result[k]
        if old is None or match.score > old[1]:
            result[k] = (labels[idx], float(match.score), str(match.ocr_context))
    return result


def verify_same_match(first: MatchResult, check: MatchResult, threshold: float) -> bool:
    """命中前复核：复核图里是否还是第一次看到的那张牌。

    不只是看模板下标：刷新后卡牌有高亮/渐暗的落位光效，匹配分数会短暂从
    0.93 左右掉到 0.84 左右再消失。只要仍是同一个模板，允许比识别阈值低
    0.10 分以内的下降；换成别的模板，或分数再低就不是同一张了。
    """
    if first.template_index < 0 or check.template_index != first.template_index:
        return False
    return check.score >= max(0.0, float(threshold) - 0.10)


MONEY_DIGIT_SIZE = (24, 34)       # (宽, 高) —— 与内置 money_digits 模板一致
MONEY_DIGIT_MIN_MARGIN = 0.05     # 第一候选要比第二候选高出的最小分差


def _normalized_money_glyph(mask: np.ndarray) -> np.ndarray:
    """把二值数字字形缩到固定大小并做 z-score，返回一维 float32。"""
    z = cv2.resize(mask.astype(np.float32), MONEY_DIGIT_SIZE,
                   interpolation=cv2.INTER_AREA)
    z = (z - float(z.mean())) / (float(z.std()) + 1e-6)
    return z.reshape(-1).astype(np.float32)


def load_money_digit_templates(paths: Sequence[str | Path]) -> np.ndarray:
    """读取 0~9 十张内置资金数字模板，返回归一化的 (10, 24*34) 数组。"""
    paths = list(paths)
    if len(paths) < 10:
        raise ValueError("资金数字模板需要 0~9 共10张。")
    templates: list[np.ndarray] = []
    from PIL import Image
    for digit in range(10):
        p = Path(paths[digit])
        if not p.is_file():
            raise FileNotFoundError(f"找不到资金数字模板：{p}")
        with Image.open(p) as im:
            gray = np.asarray(im.convert("L"), dtype=np.float32).copy()
        h, w = gray.shape[:2]
        if (w, h) != MONEY_DIGIT_SIZE:
            raise ValueError(
                f"资金数字模板「{p.name}」大小应为 {MONEY_DIGIT_SIZE[0]}x"
                f"{MONEY_DIGIT_SIZE[1]}，实际 {w}x{h}。"
            )
        templates.append(_normalized_money_glyph(gray))
    return np.stack(templates)


def read_money_amount(shot: np.ndarray, digit_templates: np.ndarray,
                      digit_threshold: float = 0.80) -> Optional[tuple[int, float]]:
    """从「资金数字区域」的小截图里读金色资金数字。

    识别方法：HSV 取明亮金色像素 → 连通域分离单个数位 → 统一缩到 24x34、
    z-score 后与内置 0~9 平均字形做相关系数比较。只接受 1~4 位、每一位
    的最高分都 ≥ digit_threshold 且明显高于第二名的读数；否则返回 None（不猜）。
    """
    if shot is None or getattr(shot, "ndim", 0) != 3 or shot.shape[0] < 10:
        return None
    try:
        hsv = cv2.cvtColor(shot, cv2.COLOR_RGB2HSV)
        h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        mask = ((v >= 140) & (s >= 60)).astype(np.uint8)
        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
    except cv2.error:
        return None
    templates = np.asarray(digit_templates, dtype=np.float32)
    if templates.ndim != 2 or templates.shape[0] != 10:
        return None
    glyphs: list[tuple[int, int, int, int]] = []
    for i in range(1, count):
        x, y, w, h = (int(stats[i, 0]), int(stats[i, 1]),
                      int(stats[i, 2]), int(stats[i, 3]))
        area = int(stats[i, 4])
        if 18 <= h <= 34 and 8 <= w <= 30 and 80 <= area <= 500:
            glyphs.append((x, y, w, h))
    if not glyphs:
        return None
    # 同一位数的字顶级基本对齐；把 y 相近的框归成一行，按从上到下试。
    rows: list[list[tuple[int, int, int, int]]] = []
    for g in sorted(glyphs, key=lambda q: q[1]):
        for row in rows:
            if abs(row[0][1] - g[1]) <= 8:
                row.append(g)
                break
        else:
            rows.append([g])
    rows.sort(key=lambda row: min(q[1] for q in row))
    for row in rows:
        row = sorted(row, key=lambda q: q[0])
        if not (1 <= len(row) <= 4):
            continue
        digits: list[int] = []
        confidences: list[float] = []
        ok = True
        for x, y, w, h in row:
            z = _normalized_money_glyph(mask[y:y + h, x:x + w])
            sims = templates @ z / float(z.size)
            best = int(np.argmax(sims))
            best_score = float(sims[best])
            second_score = float(np.partition(sims, -2)[-2])
            if best_score < digit_threshold or best_score - second_score < MONEY_DIGIT_MIN_MARGIN:
                ok = False
                break
            digits.append(best)
            confidences.append(best_score)
        if ok:
            return int("".join(str(d) for d in digits)), min(confidences)
    return None


def find_sell_button_center(screen_rgb: np.ndarray, target_x: int, target_y: int
                             ) -> Optional[tuple[int, int]]:
    """在已选中干员的画面里找黄色“出售”按钮的中心（与截图同一坐标）。

    键盘 X 在部分输入法/焦点状态下不好使，点屏幕上的黄色出售按钮更可靠。
    只在所选干员周围找，取最大的黄色色块，避免把场上其它黄色元素当按钮。
    """
    if screen_rgb is None or screen_rgb.ndim != 3:
        return None
    height, width = screen_rgb.shape[:2]
    x1, x2 = max(0, target_x - 220), min(width, target_x + 220)
    y1, y2 = max(0, target_y - 320), min(height, target_y - 60)
    if x2 <= x1 or y2 <= y1:
        return None
    try:
        roi = screen_rgb[y1:y2, x1:x2]
        hsv = cv2.cvtColor(roi, cv2.COLOR_RGB2HSV)
        mask = cv2.inRange(
            hsv, np.array([15, 120, 110], dtype=np.uint8),
            np.array([36, 255, 255], dtype=np.uint8),
        )
        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
    except cv2.error:
        return None
    if count <= 1:
        return None
    idx = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    if int(stats[idx, cv2.CC_STAT_AREA]) < 1500:
        return None
    bx, by = int(stats[idx, cv2.CC_STAT_LEFT]), int(stats[idx, cv2.CC_STAT_TOP])
    bw, bh = int(stats[idx, cv2.CC_STAT_WIDTH]), int(stats[idx, cv2.CC_STAT_HEIGHT])
    if bw < 80 or bh < 60:
        return None
    return x1 + bx + bw // 2, y1 + by + bh // 2


# ---------------------------------------------------------------------------
# 干员本体（备战区）特征匹配
# ---------------------------------------------------------------------------


@dataclass
class BodyTemplate:
    """备战区里的干员本体会做待机动画，普通模板匹配同一张图在相邻帧会掉到 ~0.5。

    因此本体模板改用 SIFT 特征点 + RANSAC 单应性：同一张本体模板在不同动画帧
    仍能有十个左右的内点，而不是只在截取时的那一帧匹配。
    """

    path: str
    points: np.ndarray
    descriptors: np.ndarray
    width: int
    height: int


@dataclass
class BodyMatch:
    inliers: int = 0
    matches: int = 0
    x: int = 0
    y: int = 0


def load_body_template(path: str | Path) -> BodyTemplate:
    """读取一张干员本体图片并预先计算 SIFT 特征。"""
    img = load_template(path)
    gray = cv2.cvtColor(img.rgb, cv2.COLOR_RGB2GRAY)
    try:
        sift = cv2.SIFT_create()
        keypoints, descriptors = sift.detectAndCompute(gray, None)
    except Exception as exc:  # SIFT 不可用时给出明确提示，而不是在匹配时神秘报错
        raise ValueError(f"当前 OpenCV 无法使用 SIFT：{exc}") from exc
    if descriptors is None or len(keypoints) < 4:
        raise ValueError(
            f"干员本体模板「{Path(path).name}」特征点太少，无法用于识别。"
            "请在备战区截取干员本体（头像/上半身），不要只框空白或纯色区域。"
        )
    points = np.float32([kp.pt for kp in keypoints])
    return BodyTemplate(
        path=str(path), points=points, descriptors=descriptors,
        width=img.width, height=img.height,
    )


def find_body_match(screen_rgb: np.ndarray, body: BodyTemplate,
                    min_inliers: int = 8) -> BodyMatch:
    """在备战区截图里找本体模板，返回 RANSAC 内点最多的位置（中心像素坐标）。"""
    if screen_rgb is None or body.descriptors is None or len(body.descriptors) == 0:
        return BodyMatch()
    h, w = screen_rgb.shape[:2]
    if h < 2 or w < 2:
        return BodyMatch()
    try:
        gray = cv2.cvtColor(screen_rgb, cv2.COLOR_RGB2GRAY)
        sift = cv2.SIFT_create()
        keypoints, descriptors = sift.detectAndCompute(gray, None)
        if descriptors is None or len(keypoints) < 4:
            return BodyMatch()
        pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(body.descriptors, descriptors, k=2)
    except cv2.error:
        return BodyMatch()

    good = []
    for pair in pairs:
        if len(pair) < 2:
            continue
        m, n = pair
        if m.distance < 0.75 * n.distance:
            good.append(m)
    if len(good) < max(4, int(min_inliers)):
        return BodyMatch(matches=len(good))

    src = body.points[[m.queryIdx for m in good]].reshape(-1, 1, 2)
    dst = np.float32([keypoints[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    try:
        homography, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    except cv2.error:
        return BodyMatch(matches=len(good))
    if homography is None or mask is None:
        return BodyMatch(matches=len(good))
    inlier_mask = mask.ravel().astype(bool)
    inliers = int(inlier_mask.sum())
    if inliers < max(4, int(min_inliers)):
        return BodyMatch(inliers=inliers, matches=len(good))

    pts = dst.reshape(-1, 2)[inlier_mask]
    cx, cy = np.median(pts, axis=0)
    xi, yi = int(round(float(cx))), int(round(float(cy)))
    if not (0 <= xi < w and 0 <= yi < h):
        return BodyMatch(inliers=inliers, matches=len(good))
    return BodyMatch(inliers=inliers, matches=len(good), x=xi, y=yi)


# ---------------------------------------------------------------------------
# 后端接口（Windows 实现见 winapi.py）
# ---------------------------------------------------------------------------


class Backend(Protocol):
    def grab(self, bbox: tuple[int, int, int, int]) -> np.ndarray:
        ...

    def click(self, x: int, y: int) -> None:
        ...

    def drag(self, x1: int, y1: int, x2: int, y2: int, **options) -> None:
        ...

    def key_tap(self, vk: int) -> None:
        ...

    def cursor_pos(self) -> tuple[int, int]:
        ...

    def client_origin(self, title_substring: str) -> Optional[tuple[int, int]]:
        ...

    def client_size(self, title_substring: str) -> Optional[tuple[int, int]]:
        ...

    def is_foreground(self, title_substring: str) -> bool:
        ...


# ---------------------------------------------------------------------------
# 调度引擎
# ---------------------------------------------------------------------------


class Engine(threading.Thread):
    """后台工作线程：连续点击基准点 + 定时识别 + 命中时点击匹配中心。

    事件回调（log_callback）都在工作线程里调用，GUI 应该把它们放进线程安全
    的队列，再在主线程里更新界面。
    """

    def __init__(self, config: ClickerConfig, backend: Backend, *,
                 log_callback: Optional[Callable[[str], None]] = None,
                 finished_callback: Optional[Callable[[], None]] = None,
                 money_ocr_reader: Optional[Callable[[np.ndarray], Optional[tuple[int, float]]]] = None,
                 reward_ocr_reader: Optional[Callable[[np.ndarray], Sequence[tuple[str, float, Sequence[int]]]]] = None,
                 shop_ocr_reader: Optional[Callable[[np.ndarray], Sequence[tuple[str, float, Sequence[int]]]]] = None,
                 name: str = "auto-clicker-engine"):
        super().__init__(name=name, daemon=True)
        self.config = config.clone()
        self.backend = backend
        self.state = EngineState()
        self._log_callback = log_callback
        self._finished_callback = finished_callback
        self._money_ocr_reader = money_ocr_reader
        self._money_ocr_error_logged = False
        self._reward_ocr_reader = reward_ocr_reader
        self._shop_ocr_reader = shop_ocr_reader
        self._stop_event = threading.Event()
        self._requested_reason = ""
        self._state_lock = threading.Lock()
        # 实验：自动卖出奖励干员。只保存最近一次“非奖励界面”的备战区截图。
        self._reward_bench_baseline: Optional[tuple[tuple[int, int, int, int], np.ndarray]] = None
        # 最近一次奖励后自动卖出实际售出的奖励干员名；用于避免与旧「精锐后再卖」重复。
        self._last_reward_auto_sold_name = ""

    # ---- 线程安全的控制 / 快照 ----
    def request_stop(self, reason: str = "用户停止") -> None:
        self._requested_reason = reason
        self._stop_event.set()

    def snapshot(self) -> EngineState:
        with self._state_lock:
            return EngineState(**self.state.__dict__)

    def _log(self, message: str) -> None:
        if self._log_callback:
            try:
                self._log_callback(message)
            except Exception:
                pass

    def _set(self, **kwargs) -> None:
        with self._state_lock:
            for k, v in kwargs.items():
                setattr(self.state, k, v)

    # ---- 几何计算 ----
    def screen_geometry(self) -> tuple[tuple[int, int, int, int], tuple[int, int], tuple[int, int]]:
        """返回 (屏幕上的检测区域, 屏幕上的连点位置, 当前窗口原点)。"""
        cfg = self.config
        if cfg.relative_to_window:
            origin = self.backend.client_origin(cfg.target_window)
            if origin is None:
                raise RuntimeError(
                    f"找不到标题包含「{cfg.target_window}」的窗口，"
                    "请确认游戏已打开并且没有最小化。"
                )
        else:
            origin = (0, 0)
        r = cfg.region_tuple()
        if r is None or cfg.click_x is None or cfg.click_y is None:
            raise ValueError("配置不完整。")
        region = (origin[0] + r[0], origin[1] + r[1], r[2], r[3])
        base = (origin[0] + int(cfg.click_x), origin[1] + int(cfg.click_y))
        return region, base, origin

    def _assert_pointer_inside_game(self, x: float, y: float, what: str) -> None:
        """最后一道硬保护：物理鼠标动作的落点必须在当前游戏客户区内。"""
        cfg = self.config
        if not cfg.relative_to_window or not cfg.target_window.strip():
            return
        px, py = int(round(x)), int(round(y))
        client_origin = getattr(self.backend, "client_origin", None)
        client_size = getattr(self.backend, "client_size", None)
        if not callable(client_origin) or not callable(client_size):
            return  # 旧测试用的最小假后端没有窗口查询；真实 WindowsBackend 一定有
        origin = client_origin(cfg.target_window)
        size = client_size(cfg.target_window)
        if origin is None or size is None or size[0] <= 0 or size[1] <= 0:
            raise RuntimeError(
                f"安全拦截：{what}前无法确认游戏窗口位置/大小，未发送鼠标输入。"
            )
        left, top = int(origin[0]), int(origin[1])
        right, bottom = left + int(size[0]), top + int(size[1])
        if not (left <= px < right and top <= py < bottom):
            raise RuntimeError(
                f"安全拦截：{what} ({px},{py}) 超出当前游戏客户区 "
                f"[{left},{top} ~ {right},{bottom}]；未发送鼠标输入。"
                "游戏窗口可能被移动/缩放或分辨率改变了，请恢复标定尺寸或重新标定。"
            )

    def _click_screen(self, x: float, y: float) -> None:
        self._assert_pointer_inside_game(x, y, "点击")
        self.backend.click(int(round(x)), int(round(y)))

    def _drag_screen(self, x1: float, y1: float, x2: float, y2: float, **options) -> None:
        self._assert_pointer_inside_game(x1, y1, "拖拽起点")
        self._assert_pointer_inside_game(x2, y2, "拖拽终点")
        adjust = options.get("adjust_target")
        if adjust is not None:
            def checked_adjust():
                nx, ny = adjust()
                self._assert_pointer_inside_game(nx, ny, "拖拽动态调整终点")
                return nx, ny
            options["adjust_target"] = checked_adjust
        self.backend.drag(int(round(x1)), int(round(y1)),
                          int(round(x2)), int(round(y2)), **options)

    def _read_money(self, cfg: ClickerConfig,
                    digit_templates: np.ndarray) -> Optional[tuple[int, float]]:
        """截取「资金数字区域」并读数；只会在有高匹配候选时按需调用。

        实验版：传入了 MaaOCR reader 时，资金数字**直接用 MaaOCR 读取**，
        不再先跑金色数字模板；reader 缺失（旧单元测试/旧调用）时才走原模板。
        返回 (整数, 置信度)，读不到/出错时返回 None，绝不凭猜点击买牌。
        """
        mr = cfg.money_region_tuple()
        if mr is None:
            return None
        _region, _base, origin = self.screen_geometry()
        bbox = (origin[0] + mr[0], origin[1] + mr[1], mr[2], mr[3])
        if self._money_ocr_reader is not None:
            if self._money_ocr_error_logged:
                return None  # 本次运行 OCR 已失败并提示过：不再回退/重复刷日志
            try:
                shot = self.backend.grab(bbox)
                got_ocr = self._money_ocr_reader(shot)
            except Exception as exc:  # MaaFW 运行库缺失/模型错误不应弄崩主线程
                self._log(f"MaaOCR 读资金失败，继续运行但资金视为未知：{exc}")
                self._money_ocr_error_logged = True
                return None
            if got_ocr is not None:
                value, score = got_ocr
                self._log(f"MaaOCR：读到资金 {value}（置信度 {score:.3f}）")
                return int(value), float(score)
            return None
        # 实验版主程序始终传入 reader；以下仅保留给未注入 reader 的旧测试/调用。
        last_shot: Optional[np.ndarray] = None
        for attempt in range(2):
            last_shot = self.backend.grab(bbox)
            got = read_money_amount(last_shot, digit_templates,
                                    cfg.money_digit_threshold)
            if got is not None:
                return got
            if attempt == 0 and self._stop_event.wait(0.06):
                break
        return None

    def _adjust_coin_target_after_zoom(self, cfg: ClickerConfig, body: BodyTemplate,
                                       target_x: int, target_y: int) -> tuple[int, int]:
        """鼠标按住金币后，游戏会放大/平移现场。

        先用实测的缩放系数预测干员的新位置，再在预测点周围用本体 SIFT 定位。
        这样不会因为画面移动，把金币松在原来位置（落空）。如果定位不到就抛错，
        send_left_drag 的 finally 会在还没有移动鼠标的情况下松开左键（取消拿起）。
        """
        _region, _base, origin = self.screen_geometry()
        size = self.backend.client_size(cfg.target_window) if cfg.target_window.strip() else None
        if size is None:
            raise RuntimeError(
                "买后自动用金币：取景后无法取得目标窗口大小，已取消这次拖拽。"
                "请确认目标窗口标题正确。"
            )
        win_w, win_h = size
        rel_x, rel_y = target_x - origin[0], target_y - origin[1]
        scale = float(cfg.coin_zoom_scale)
        # 录屏实测：拿起装备后现场约放大 1.195 倍，横向绕窗口中心缩放。
        pred_rel_x = win_w / 2.0 + (rel_x - win_w / 2.0) * scale
        pred_rel_y = rel_y * scale + (scale - 1.0) * 25.0
        half_w, half_h = 145, 185
        left = max(0, int(round(pred_rel_x)) - half_w)
        right = min(win_w, int(round(pred_rel_x)) + half_w)
        top = max(0, int(round(pred_rel_y)) - half_h)
        bottom = min(win_h, int(round(pred_rel_y)) + half_h)
        box = (origin[0] + left, origin[1] + top, right - left, bottom - top)
        # 留一点时间让“拿起装备”的放大/平移动画稳定，再识别并移动鼠标。
        if self._stop_event.wait(0.08):
            raise RuntimeError("买后自动用金币：已收到停止请求，松开鼠标并停止。")
        for attempt in range(6):
            shot = self.backend.grab(box)
            refined = find_body_match(shot, body, 4)
            if refined.inliers >= 4:
                nx, ny = box[0] + refined.x, box[1] + refined.y
                if (cfg.coin_zoom_scale > 1.02
                        and abs(nx - target_x) < 20 and abs(ny - target_y) < 20):
                    # 这通常说明鼠标刚按下、还没真正开始拖，画面尚未放大；
                    # 此时找到的是旧位置，不能就此松手，等下一次取景再判断。
                    if self._stop_event.wait(0.06):
                        break
                    continue
                if abs(nx - target_x) > 8 or abs(ny - target_y) > 8:
                    self._log(
                        "买后自动用金币：拖拽取景后画面放大/平移，已按本体重新定位干员"
                        f"（{target_x}, {target_y}）→（{nx}, {ny}），内点 {refined.inliers}"
                    )
                return nx, ny
            if self._stop_event.wait(0.06):
                break
        # 个别待机动画帧的内点可能突然变少。不要因此把金币原路拖回停止；
        # 用实测缩放系数算出的预测点离真实位置通常只差十几像素，仍落在干员身上。
        # 先按预测点松开，后面的“金币数量有没有减少”会验证是否真的用掉。
        fallback_x = origin[0] + int(round(pred_rel_x))
        fallback_y = origin[1] + int(round(pred_rel_y))
        self._log(
            "买后自动用金币：取景后这一拍本体特征不够，改用缩放后的预测位置"
            f" ({fallback_x}, {fallback_y}) 作为落点；接下来按金币数量验证。"
        )
        return fallback_x, fallback_y

    def _use_equipment_coins(self, cfg: ClickerConfig, coin_templates: Sequence[TemplateImage],
                             target_x: int, target_y: int, body: BodyTemplate) -> bool:
        """从装备槽区域找到盟约之币，逐个拖到刚买的干员身上。

        返回 True 表示处理完（至少用了一枚，且当前看不到金币了）；
        False 表示用户请求停止。找不到任何金币或拖完仍看到金币时抛出
        CoinUseIncomplete：只代表本次资源没用完，调用者应记录后继续卖干员，
        不能用角色/特效遮挡或落点失败来卡住已买下的牌。
        """
        def locate():
            cr = cfg.coin_region_tuple()
            if cr is None:
                raise RuntimeError("买后自动用金币缺少装备槽区域。")
            _region, _base, origin = self.screen_geometry()
            bbox = (origin[0] + cr[0], origin[1] + cr[1], cr[2], cr[3])
            results = find_template_matches(
                self.backend.grab(bbox), coin_templates,
                threshold=cfg.coin_match_threshold, max_results=8, nms_radius=24,
            )
            return [
                (bbox[0] + r.center[0], bbox[1] + r.center[1], r.score)
                for r in results
            ]

        # 录屏里玩家实际把金币放到干员脚边/下半身，放到上半身 SIFT 中心点
        # 游戏不认。所以先按向下偏移的落点试，失败再换几个稍高/稍低的位置。
        offsets: list[int] = []
        for value in (cfg.coin_drop_offset_y, cfg.coin_drop_offset_y - 40,
                      cfg.coin_drop_offset_y + 35, 0, 45, 70, 120):
            if value not in offsets:
                offsets.append(value)
        offset_index = 0
        used = 0
        for _attempt in range(8):
            if self._stop_event.is_set():
                return False
            if (cfg.foreground_only and cfg.target_window.strip()
                    and not self.backend.is_foreground(cfg.target_window)):
                raise RuntimeError("目标窗口已不在前台，买后自动用金币已停止。")
            found = locate()
            if not found:
                # 实战中金币会被角色/技能特效挡住，过一小会儿可能重新露出。
                # 短轮询约0.7秒；仍看不到就交回调用者放弃用币、继续卖牌。
                for _ in range(6):
                    if self._stop_event.wait(0.12):
                        return False
                    found = locate()
                    if found:
                        break
            if not found:
                break
            before_count = len(found)
            cx, cy, score = found[0]
            offset = offsets[offset_index % len(offsets)]
            drop_y = target_y + offset
            self._log(
                f"买后自动用金币：在装备槽找到盟约之币（匹配 {score:.2f}，当前 {before_count} 枚可见）"
                f" → 拖到新干员 ({target_x}, {drop_y})"
                + (f"（落点向下偏移 {offset}px）" if offset else "")
            )

            def adjusted(off=offset):
                nx, ny = self._adjust_coin_target_after_zoom(cfg, body, target_x, target_y)
                return nx, ny + off

            self._drag_screen(
                cx, cy, target_x, drop_y,
                hold_ms=cfg.coin_drag_hold_ms, steps=cfg.coin_drag_steps,
                step_ms=cfg.coin_drag_step_ms,
                adjust_target=adjusted,
            )
            if self._stop_event.wait(cfg.coin_after_drag_ms / 1000.0):
                return False

            # 画面切回正常比例需要一点时间。若一时看不到金币，先短时间轮询；
            # 如果金币真的已经用完，这里就会一直是 0。
            after = locate()
            if not after:
                for _ in range(6):
                    if self._stop_event.wait(0.12):
                        return False
                    after = locate()
                    if after:
                        break
            if len(after) < before_count:
                used += 1
                offset_index = 0
                self._log(
                    f"买后自动用金币：松开后金币 {before_count} → {len(after)} 枚，"
                    f"确认已使用第 {used} 枚。"
                )
                continue
            offset_index += 1
            self._log(
                f"买后自动用金币：松开后仍是 {len(after)} 枚金币（没有减少），"
                "这次没有用掉；换一个更靠近脚下的落点重试。"
            )

        if used == 0:
            raise CoinUseIncomplete(
                "在装备槽区域没找到可用盟约之币（可能被角色/特效遮挡），"
                "或尝试拖动后没能消耗金币"
            )
        if locate():
            raise CoinUseIncomplete(
                f"已使用 {used} 枚金币，但多次拖动后装备槽里仍能看到剩余金币（最多尝试 8 次）"
            )
        self._log(f"买后自动用金币：已使用 {used} 枚金币，接着卖刚买的干员。")
        return True

    def _find_sell_button_on_screen(self, cfg: ClickerConfig, sx: int, sy: int
                                    ) -> Optional[tuple[int, int]]:
        """在游戏窗口截图里找已选中干员上方的黄色“出售”按钮（屏幕坐标）。"""
        try:
            _region, _base, origin = self.screen_geometry()
            size = self.backend.client_size(cfg.target_window) if cfg.target_window.strip() else None
            if size is None:
                return None
            shot = self.backend.grab((origin[0], origin[1], size[0], size[1]))
            center = find_sell_button_center(shot, sx - origin[0], sy - origin[1])
        except Exception:
            return None
        if center is None:
            return None
        return origin[0] + center[0], origin[1] + center[1]

    def _sell_drag_target(self, cfg: ClickerConfig) -> tuple[int, int]:
        """拖拽出售区域的中心（屏幕坐标）。

        演示视频里拖起干员后，右下角黄色“拖拽至此出售”框的中心约在窗口的
        (92.6%, 85.4%) 位置（该黄色框的大小/位置不随干员位置变化）。
        """
        _region, _base, origin = self.screen_geometry()
        size = self.backend.client_size(cfg.target_window) if cfg.target_window.strip() else None
        if size is None:
            raise RuntimeError("买后立即卖：拖拽出售找不到目标窗口大小，已停止。")
        width, height = size
        return (origin[0] + int(round(width * 0.926)),
                origin[1] + int(round(height * 0.854)))

    def _handle_reward_screen(self, cfg: ClickerConfig, shot: np.ndarray,
                              region: tuple[int, int, int, int],
                              templates: Sequence[TemplateImage],
                              labels: Sequence[str] = (),
                              excluded_templates: Sequence[TemplateImage] = (),
                              excluded_labels: Sequence[str] = (),
                              reward_ocr_reader: Optional[Callable[[np.ndarray], Sequence[tuple]]] = None) -> bool:
        """如果当前是「精锐晋升奖励」选择界面，就选一个并点两下确认。

        返回 False 表示当前画面不是奖励界面（调用方继续正常流程）。
        先在三个选项里按 excluded_templates 排除不想领的干员；剩余选项中有启用的
        目标干员就优先选分数最高者，否则选剩余最左。实验版若提供 reward_ocr_reader，
        会优先用MaaOCR读到的干员名做目标/排除判断（高置信度且与配置名匹配才采用），
        名字无法判断时仍用原模板分数。三个都被排除时不点击并抛 RewardOptionsExcluded。
        """
        centers = find_reward_option_centers(shot)
        if not centers:
            return False
        self._last_reward_auto_sold_name = ""
        delay_ms = max(0, int(cfg.reward_confirm_delay_ms))
        if delay_ms > 0:
            # 奖励界面刚出现时还在播放落位动画，第一帧看见的 0 费徽章可能一闪而过。
            # 先停下来，等画面稳定后用新截图重新确认并匹配，避免“秒选”/看错。
            self._log(
                f"晋升奖励：看到 {len(centers)} 个0费选项；"
                f"先等 {delay_ms}ms 让画面停稳，再复核并按启用的模板选牌…"
            )
            if self._stop_event.wait(delay_ms / 1000.0):
                return True
            shot = self.backend.grab(region)
            centers = find_reward_option_centers(shot)
            if not centers:
                self._log("晋升奖励：复核时选项界面已经消失，不点击。")
                return True
            self._log(f"晋升奖励：复核仍有 {len(centers)} 个0费选项，开始看牌。")
        threshold = float(cfg.reward_match_threshold)
        match = MatchResult()
        banned: dict[int, str] = {}
        target_labels_full = [
            labels[i] if i < len(labels) else Path(t.path).name
            for i, t in enumerate(templates)
        ]
        excluded_labels_full = [
            excluded_labels[i] if i < len(excluded_labels) else Path(t.path).name
            for i, t in enumerate(excluded_templates)
        ]

        # OCR辅助词/盟约词属于已配置的干员身份，不要求该模板当前启用：
        # 可能只启用诗怀雅，但奖励里照样会出现被读成“铜”的锏，仍须认回正式名。
        keyword_rules: list[tuple[str, str]] = []
        for i in range(min(len(cfg.templates), len(cfg.template_ocr_keywords))):
            if cfg.template_kind_at(i) != "operator":
                continue
            kw = str(cfg.template_ocr_keywords[i] or "").strip()
            if not parse_ocr_keywords(kw):
                continue
            label = (str(cfg.template_names[i]).strip()
                     if i < len(cfg.template_names) and str(cfg.template_names[i]).strip()
                     else Path(cfg.templates[i]).stem)
            keyword_rules.append((label, kw))

        def chosen_keywords_for(name: str) -> str:
            key = normalize_reward_ocr_name(name)
            for rule_label, rule_keywords in keyword_rules:
                if normalize_reward_ocr_name(rule_label) == key:
                    return rule_keywords
            return ""

        # ---- MaaFW实验版：优先读奖励三张卡的干员名（只认已配置目标/排除名）----
        ocr_names: list[Optional[tuple[str, float]]] = [None for _ in centers]
        visible_reward_names: list[Optional[tuple[str, float]]] = [None for _ in centers]
        context_reward_names: list[Optional[tuple[str, float, str]]] = [None for _ in centers]
        context_notes: list[str] = []
        ocr_read_ok = False
        if reward_ocr_reader is not None:
            try:
                raw_hits = reward_ocr_reader(shot)
                ocr_names = map_reward_ocr_names(
                    centers, raw_hits,
                    list(target_labels_full) + list(excluded_labels_full),
                )
                visible_reward_names = map_reward_ocr_visible_names(centers, raw_hits)
                if keyword_rules:
                    context_reward_names = map_reward_ocr_keyword_names(
                        centers, raw_hits, keyword_rules)
                    for k, ctx_hit in enumerate(context_reward_names):
                        if ctx_hit is None:
                            continue
                        ctx_label, ctx_score, ctx_words = ctx_hit
                        existing = ocr_names[k]
                        if (existing is not None
                                and normalize_reward_ocr_name(existing[0])
                                != normalize_reward_ocr_name(ctx_label)):
                            self._log(
                                f"晋升奖励：选项{k + 1}名字OCR为「{existing[0]}」，"
                                f"但盟约词指向「{ctx_label}」，两路冲突，本次不采用盟约词。"
                            )
                            context_reward_names[k] = None
                            continue
                        if existing is None or ctx_score > existing[1]:
                            ocr_names[k] = (ctx_label, ctx_score)
                        context_notes.append(
                            f"第{k + 1}个={ctx_label}（盟约词：{ctx_words}，"
                            f"最低置信度 {ctx_score:.3f}）"
                        )
                ocr_read_ok = True
            except Exception as exc:  # noqa: BLE001 - OCR失败仍可用旧模板
                self._log(f"晋升奖励：MaaOCR 认名字失败，继续用模板分数：{exc}")
            if context_notes:
                self._log("晋升奖励：OCR盟约词确认选项 → " + "，".join(context_notes))
            recognized = [
                f"第{k + 1}个={hit[0]}(置信度{hit[1]:.2f})"
                for k, hit in enumerate(ocr_names) if hit is not None
            ]
            if recognized:
                self._log("晋升奖励：MaaOCR 认到干员名 → " + "，".join(recognized))
            elif ocr_read_ok:
                self._log("晋升奖励：MaaOCR 没有读到已配置的干员名，继续用模板分数。")
            visible_text = [
                f"第{k + 1}个={hit[0]}({hit[1]:.3f})"
                for k, hit in enumerate(visible_reward_names) if hit is not None
            ]
            if visible_text:
                self._log("晋升奖励：选项可见名字OCR → " + "，".join(visible_text))

        if excluded_templates:
            excluded_hits = match_reward_options(shot, excluded_templates, centers)
            for k, hit in enumerate(excluded_hits):
                if hit.template_index < 0 or hit.score < threshold:
                    continue
                label = (excluded_labels[hit.template_index]
                         if hit.template_index < len(excluded_labels)
                         else Path(excluded_templates[hit.template_index].path).name)
                banned[k] = label
                self._log(
                    f"晋升奖励：左边数第{k + 1}个选项命中排除干员「{label}」"
                    f"（匹配 {hit.score:.3f}）→ 跳过。"
                )
        excluded_name_norms = {
            normalize_reward_ocr_name(label) for label in excluded_labels_full
            if normalize_reward_ocr_name(label)
        }
        excluded_by_ocr = False
        for k, hit in enumerate(ocr_names):
            if hit is None or normalize_reward_ocr_name(hit[0]) not in excluded_name_norms:
                continue
            excluded_by_ocr = True
            if k not in banned:
                banned[k] = hit[0]
                self._log(
                    f"晋升奖励：左边数第{k + 1}个选项 OCR 名字「{hit[0]}」命中排除干员"
                    f"（置信度 {hit[1]:.3f}）→ 跳过。"
                )
        allowed = [k for k in range(len(centers)) if k not in banned]
        if not allowed:
            raise RewardOptionsExcluded(
                "晋升奖励：三个选项都在排除名单里，没有可领取的选项；"
                "程序没有点击，已停止。请减少排除模板或手动处理这次奖励。"
            )

        option_matches = (match_reward_options(shot, templates, centers)
                          if templates else [MatchResult() for _ in centers])
        for k in allowed:
            r = option_matches[k]
            if (r.template_index >= 0 and r.score >= threshold
                    and (match.template_index < 0 or r.score > match.score)):
                match = r
        has_target = match.template_index >= 0
        target_name_norms = {
            normalize_reward_ocr_name(label) for label in target_labels_full
            if normalize_reward_ocr_name(label)
        }
        ocr_target_k: Optional[int] = None
        for k in allowed:
            hit = ocr_names[k]
            if (hit is not None and normalize_reward_ocr_name(hit[0]) in target_name_norms
                    and (ocr_target_k is None or hit[1] > ocr_names[ocr_target_k][1])):
                ocr_target_k = k
        chosen_reward_name = ""
        chosen_keywords = ""
        if ocr_target_k is not None:
            chosen_k = ocr_target_k
            hit = ocr_names[chosen_k]
            assert hit is not None
            chosen_reward_name = str(hit[0])
            chosen_keywords = chosen_keywords_for(chosen_reward_name)
            zero_x, zero_y = centers[chosen_k]
            click_x = region[0] + zero_x - 62 + cfg.offset_x
            click_y = region[1] + zero_y + 264 + cfg.offset_y
            self._log(
                f"晋升奖励：检测到 {len(centers)} 个0费选项，"
                f"优先选启用目标「{hit[0]}」（MaaOCR 名字，置信度 {hit[1]:.3f}）"
                f" → 点击 ({click_x}, {click_y}) ×2"
            )
        elif has_target:
            click_x = region[0] + match.center[0] + cfg.offset_x
            click_y = region[1] + match.center[1] + cfg.offset_y
            label = (labels[match.template_index] if match.template_index < len(labels)
                     else Path(templates[match.template_index].path).name)
            chosen_reward_name = str(label)
            chosen_keywords = chosen_keywords_for(chosen_reward_name)
            self._log(
                f"晋升奖励：检测到 {len(centers)} 个0费选项，"
                f"优先选启用目标「{label}」（匹配 {match.score:.3f}）"
                f" → 点击 ({click_x}, {click_y}) ×2"
            )
        else:
            chosen_k = allowed[0]
            visible_hit = visible_reward_names[chosen_k]
            context_hit = context_reward_names[chosen_k]
            if context_hit is not None:
                chosen_reward_name = str(context_hit[0])
                chosen_keywords = str(context_hit[2])
            elif visible_hit is not None:
                chosen_reward_name = str(visible_hit[0])
                chosen_keywords = chosen_keywords_for(chosen_reward_name)
            zero_x, zero_y = centers[chosen_k]
            # 0 费徽章在卡片右上角；三张卡等距并排，往左62、往下264就是对应卡面中部。
            click_x = region[0] + zero_x - 62 + cfg.offset_x
            click_y = region[1] + zero_y + 264 + cfg.offset_y
            if excluded_templates or excluded_by_ocr:
                extra = (f"（未被排除的启用目标均未达 {threshold:.2f}）"
                         if templates else "（已跳过被排除的干员）")
            else:
                highest = max((r.score for r in option_matches), default=0.0)
                extra = (f"（最高候选 {highest:.3f} 未达 "
                         f"{threshold:.2f}）" if templates else "")
            if chosen_k == 0:
                choice = "默认选最左边第1个"
            else:
                choice = f"最左边第1个已排除，默认选左边数第{chosen_k + 1}个"
            self._log(
                f"晋升奖励：检测到 {len(centers)} 个0费选项，没有当前启用的目标{extra}"
                f" → {choice}，点击 ({click_x}, {click_y}) ×2"
            )

        if (cfg.foreground_only and cfg.target_window.strip()
                and not self.backend.is_foreground(cfg.target_window)):
            raise RuntimeError("晋升奖励：目标窗口已不在前台，没有发送点击。")

        # 和普通商店选干员一样：第一次点击选中，第二次点击“确认购买”。奖励选项
        # 也是免费的，但仍要点两次。如果画面一直不消失，再重试一次；最后才报错。
        for attempt in range(2):
            for click_i in range(2):
                if self._stop_event.is_set():
                    return True
                self._click_screen(click_x, click_y)
                if click_i == 0 and self._stop_event.wait(
                        max(0.01, cfg.click_interval_ms / 1000.0)):
                    return True
            deadline = time.perf_counter() + 1.8
            while time.perf_counter() < deadline:
                if self._stop_event.wait(0.10):
                    return True
                after = self.backend.grab(region)
                if not find_reward_option_centers(after):
                    self._log("晋升奖励：已选好，奖励界面消失，继续。")
                    if cfg.reward_auto_sell and not self._stop_event.is_set():
                        try:
                            self._auto_sell_reward_operator(cfg, chosen_reward_name, chosen_keywords)
                        except RewardAutoSellError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            raise RewardAutoSellError(
                                f"奖励后自动卖出校验异常：{exc}；已停止，不会按ESC重试。"
                            ) from exc
                    return True
            self._log(f"晋升奖励：点了两次后界面仍在，再试一次（第 {attempt + 1}/2 次）…")
        raise RuntimeError(
            "晋升奖励：两次点选后奖励界面仍未消失，无法确认已选择；已跳过本次。"
        )

    # ---- 实验：奖励干员自动卖出 -------------------------------------------
    def _grab_shop_with_reward_baseline(
        self, cfg: ClickerConfig,
        region: tuple[int, int, int, int],
        origin: tuple[int, int],
    ) -> tuple[np.ndarray, Optional[tuple[tuple[int, int, int, int], np.ndarray]]]:
        """用一张合并截图同时供商店OCR与奖励前备战区基线使用，避免每轮多抓一次屏。

        v12最初在普通循环里额外抓一整张备战区（实测多约60~100ms/轮），会把商店中
        只停留0.2秒左右的目标看漏。这里改为扩一次grab的取景范围，再从同一张图
        裁出原来的商店图与备战区基线，只当 reward_auto_sell 开启时走该路径。
        """
        br = cfg.bench_region_tuple()
        if br is None:
            return self.backend.grab(region), None
        bench = (origin[0] + br[0], origin[1] + br[1], br[2], br[3])
        rx, ry, rw, rh = region
        bx, by, bw, bh = bench
        ux0, uy0 = min(rx, bx), min(ry, by)
        ux1, uy1 = max(rx + rw, bx + bw), max(ry + rh, by + bh)
        wide = self.backend.grab((ux0, uy0, ux1 - ux0, uy1 - uy0))
        shot = wide[ry - uy0:ry - uy0 + rh, rx - ux0:rx - ux0 + rw].copy()
        base = wide[by - uy0:by - uy0 + bh, bx - ux0:bx - ux0 + bw].copy()
        return shot, (bench, base)

    def _remember_reward_bench_baseline(self, cfg: ClickerConfig) -> None:
        br = cfg.bench_region_tuple()
        if br is None:
            self._reward_bench_baseline = None
            return
        _region, _base, origin = self.screen_geometry()
        bbox = (origin[0] + br[0], origin[1] + br[1], br[2], br[3])
        shot = np.asarray(self.backend.grab(bbox))
        if shot.ndim != 3 or shot.shape[2] != 3 or shot.size == 0:
            self._reward_bench_baseline = None
            return
        self._reward_bench_baseline = (bbox, shot.copy())

    def _auto_sell_reward_operator(self, cfg: ClickerConfig, chosen_reward_name: str = "",
                                   chosen_keywords: str = "") -> None:
        """领奖后定位变化最强的奖励干员候选，OCR核对领奖时选到的名字后才出售。"""
        baseline = self._reward_bench_baseline
        self._reward_bench_baseline = None
        if baseline is None:
            self._log("奖励后自动卖出：没有奖励出现前的备战区基线，无法确认格位，本次不出售。")
            return
        if self._reward_ocr_reader is None:
            self._log("奖励后自动卖出：没有可用的MaaOCR校验详情，无法安全识别选中状态，本次不出售。")
            return
        if not str(chosen_reward_name).strip():
            self._log("奖励后自动卖出：领奖时没有可靠读出所选奖励名字，无法核对身份，本次不出售。")
            return
        if self._stop_event.wait(0.65):  # 等奖励选择后的结算/入队动画稳定
            return
        br = cfg.bench_region_tuple()
        if br is None:
            self._log("奖励后自动卖出：没有备战区区域，不执行。")
            return
        _region, _base, origin_now = self.screen_geometry()
        bbox_now = (origin_now[0] + br[0], origin_now[1] + br[1], br[2], br[3])
        bbox, before = baseline
        if bbox_now != bbox or tuple(before.shape[:2]) != (br[3], br[2]):
            self._log("奖励后自动卖出：领奖前后窗口位置/大小或截图形状改变，不能可靠对比，本次不出售。")
            return
        # 实拍精锐奖励会有两处变化：旧干员合成精锐，同时领到的奖励干员占位。
        # 新奖励通常是颜色/造型完全不同的最强局部变化；精锐发光的变化较弱。
        # 不只比较两帧：入队金光会让某一帧的最强峰短暂跳到别处或缩窄。
        # 连续轮询最多约3秒，只有同一候选至少3次一致（中心/宽度容差内）才点击。
        center_tol = max(24, int(br[2] * 0.02))
        width_tol = max(30, int(br[2] * 0.025))
        required_agree = 3
        deadline = time.perf_counter() + 3.0
        clusters: list[list[BenchChangeResult]] = []
        accepted: list[BenchChangeResult] = []
        attempts = 0
        last_bad = ""
        while time.perf_counter() < deadline:
            if self._stop_event.is_set():
                return
            attempts += 1
            after = np.asarray(self.backend.grab(bbox_now))
            result = find_reward_operator_candidate(before, after)
            if result.kind != "candidate":
                last_bad = f"{result.kind}：{result.reason}"
            else:
                rw = result.bbox[2] - result.bbox[0]
                matched: Optional[list[BenchChangeResult]] = None
                for cluster in clusters:
                    ref = cluster[0]
                    ref_w = ref.bbox[2] - ref.bbox[0]
                    if (abs(result.x - ref.x) <= center_tol
                            and abs(result.y - ref.y) <= center_tol
                            and abs(rw - ref_w) <= width_tol):
                        matched = cluster
                        break
                if matched is None:
                    clusters.append([result])
                else:
                    matched.append(result)
                    if len(matched) >= required_agree:
                        accepted = matched
                        break
            if self._stop_event.wait(0.12):
                return
        if not accepted:
            self._log(
                "奖励后自动卖出：领奖前后画面没有可靠的奖励干员候选"
                f"（轮询{attempts}次，未取得{required_agree}次一致；最后：{last_bad or '候选仍在跳变'}）"
                " → 不点击、不出售。"
            )
            return
        # 用一致簇的中位数定位，进一步消除单帧轻微抖动。
        settled = accepted[-1]
        settled_x = int(round(float(np.median([x.x for x in accepted]))))
        settled_y = int(round(float(np.median([x.y for x in accepted]))))
        widths = [x.bbox[2] - x.bbox[0] for x in accepted]
        self._log(
            f"奖励后自动卖出：连续{len(accepted)}次候选一致（轮询{attempts}次，"
            f"中心中位({settled_x},{settled_y})，宽中位{int(round(float(np.median(widths))))}px）"
            f" → 最主导奖励干员候选；期望名字「{chosen_reward_name}」"
        )
        settled = BenchChangeResult(kind="candidate", x=settled_x, y=settled_y,
                                    bbox=settled.bbox, changed_pixels=settled.changed_pixels,
                                    regions=settled.regions, reason=settled.reason)
        px = bbox_now[0] + settled.x
        py = bbox_now[1] + settled.y
        self._log(
            f"奖励后自动卖出：最主导变化格位是奖励干员候选（{settled.reason}；"
            f"期望名字「{chosen_reward_name}」）→ 点击 ({px}, {py}) 后用OCR核对详情，不按ESC。"
        )
        if (cfg.foreground_only and cfg.target_window.strip()
                and not self.backend.is_foreground(cfg.target_window)):
            raise RewardAutoSellError("奖励后自动卖出：目标窗口已不在前台，未发送点击或出售键。")
        self._click_screen(px, py)
        if self._stop_event.wait(max(cfg.sell_after_select_ms, 1000) / 1000.0):
            return

        def full_ocr():
            origin_full = self.screen_geometry()[2]
            size_now = self.backend.client_size(cfg.target_window)
            if size_now is None:
                raise RuntimeError("找不到窗口大小")
            full_shot = self.backend.grab((origin_full[0], origin_full[1],
                                           int(size_now[0]), int(size_now[1])))
            return self._reward_ocr_reader(full_shot), int(size_now[0]), int(size_now[1])

        # 必须OCR读到领奖时选择的名字；最主导变化只负责给候选，不能绕过身份校验。
        hits, sw, sh = full_ocr()
        detail_status, observed = classify_selected_operator_ocr(
            hits, chosen_reward_name, sw, sh, target_keywords=chosen_keywords)
        if detail_status == "shop_card":
            raise RewardAutoSellError(
                "奖励后自动卖出：点击变化格位后看到了「确认购买」（商店牌），未按出售键，已停止。"
            )
        if detail_status not in ("expected", "keyword_only"):
            raise RewardAutoSellError(
                "奖励后自动卖出：点击候选格位后没有确认是刚领到的奖励干员"
                f"（期望「{chosen_reward_name}」，实际OCR读到「{observed or '无'}」，状态{detail_status}）；"
                "未按出售键、未按ESC，已停止。"
            )
        if detail_status == "keyword_only":
            self._log(
                f"奖励后自动卖出：详情名字OCR未读准，但盟约词「{observed}」确认是所选奖励"
                f"「{chosen_reward_name}」，且有「出售」按钮 → 按出售键。"
            )
        else:
            self._log(
                f"奖励后自动卖出：点击后详情OCR确认「{observed}」就是所选奖励「{chosen_reward_name}」，"
                "且有「出售」按钮 → 按出售键。"
            )
        if (cfg.foreground_only and cfg.target_window.strip()
                and not self.backend.is_foreground(cfg.target_window)):
            raise RewardAutoSellError("奖励后自动卖出：目标窗口已不在前台，未按出售键。")
        key = str(cfg.sell_key or "").strip().upper() or "X"
        self.backend.key_tap(ord(key))
        if self._stop_event.wait(max(cfg.sell_after_key_ms, 300) / 1000.0):
            return
        hits_after, sw, sh = full_ocr()
        after_status, after_observed = classify_selected_operator_ocr(
            hits_after, chosen_reward_name, sw, sh, target_keywords=chosen_keywords)
        if after_status != "none":
            raise RewardAutoSellError(
                "奖励后自动卖出：已发送出售键，但画面仍显示详情/其他界面"
                f"（状态{after_status}，OCR读到「{after_observed or '无'}」），无法确认已售出；"
                "不再重试，也不按ESC。"
            )
        self._log(
            f"奖励后自动卖出：已发送出售键，详情面板已关闭；奖励干员「{chosen_reward_name}」"
            "售出确认，恢复刷新。"
        )
        self._last_reward_auto_sold_name = str(chosen_reward_name)

    def _sell_new_operator(self, cfg: ClickerConfig, body: BodyTemplate,
                           use_coins: bool = False,
                           coin_templates: Sequence[TemplateImage] = (),
                           all_templates: Sequence[TemplateImage] = (),
                           template_labels: Sequence[str] = (),
                           reward_exclude_templates: Sequence[TemplateImage] = (),
                           reward_exclude_labels: Sequence[str] = (),
                           operator_name: str = "",
                           operator_keywords: Sequence[str] = ()) -> bool:
        """买完后：在备战区找本体 → 点击选中 → 按出售键 → 确认本体消失。

        返回 True 表示完成；False 表示收到了停止请求。找不到本体 /
        按了出售键后本体仍在时抛出 RuntimeError，让主循环安全停止。
        """
        def find():
            br = cfg.bench_region_tuple()
            if br is None:
                raise RuntimeError("买后立即卖缺少备战区区域。")
            _region, _base, origin = self.screen_geometry()
            # 标定时通常只框了干员下半身/脚下。SIFT 需要整个干员才有足够特征。
            # 在框上方多找 180px（不会超出客户区；不会把场上单位算进来）。
            top_rel = max(0, br[1] - 180)
            bbox = (origin[0] + br[0], origin[1] + top_rel,
                    br[2], br[1] + br[3] - top_rel)
            shot = self.backend.grab(bbox)
            return find_body_match(shot, body, cfg.sell_min_inliers), bbox

        def require_foreground():
            if (cfg.foreground_only and cfg.target_window.strip()
                    and not self.backend.is_foreground(cfg.target_window)):
                raise RuntimeError("目标窗口已不在前台，买后立即卖已停止（没有发送点击或出售键）。")

        def find_best(window_s: float) -> tuple[BodyMatch, tuple[int, int, int, int], bool]:
            """在时间窗内挑SIFT内点最多的候选，而不是第一个达到最低门槛的弱候选。

            实拍2026-12-30 12:14：刚买下的锏还在出场动画时，错误位置先有10个内点的
            假匹配；真正的新干员随后升到20~50+内点。旧代码急着用第一个10分候选，
            会点偏到商店牌上。等一个短窗取最高分即可稳定选中真正的本体。
            """
            deadline = time.perf_counter() + max(0.0, float(window_s))
            high_confidence = max(20, int(cfg.sell_min_inliers) * 2 + 4)
            best = BodyMatch()
            best_bbox = (0, 0, 0, 0)
            while True:
                current, current_bbox = find()
                if current.inliers > best.inliers:
                    best, best_bbox = current, current_bbox
                if best.inliers >= high_confidence or time.perf_counter() >= deadline:
                    return best, best_bbox, False
                if self._stop_event.wait(0.08):
                    return best, best_bbox, True

        if self._stop_event.wait(cfg.sell_after_buy_ms / 1000.0):
            return False
        require_foreground()

        # 买了同名卡让干员升到“精锐”时，游戏会先弹 3 选 1 的晋升奖励界面。
        # 它挡在商店前面；先把它选掉，再继续原本的买后卖流程。
        if cfg.reward_enabled:
            reward_region, _b, _o = self.screen_geometry()
            reward_shot = self.backend.grab(reward_region)
            if self._handle_reward_screen(cfg, reward_shot, reward_region,
                                         all_templates, template_labels,
                                         reward_exclude_templates, reward_exclude_labels,
                                         self._reward_ocr_reader):
                if self._stop_event.is_set():
                    return False

        # 购买动画有时候比预计晚一点：找不到时在短时间窗口内再试几次，
        # 仍找不到就停止，绝不胡乱点别的位置。
        match, bbox, stopped = find_best(0.90)
        if stopped:
            return False
        if match.inliers < cfg.sell_min_inliers:
            raise RuntimeError(
                "买后立即卖：在备战区没找到这张干员的本体"
                f"（内点 {match.inliers}/{match.matches}，需要 ≥{cfg.sell_min_inliers}）。"
                "请检查「备战区区域」和本体模板；已停止，没有继续刷新。"
            )

        # 用币策略必须在“点击选中”之前执行：金币没在装备槽里时不能先碰干员。
        # 用完币后干员会被详情面板顶到别的位置，重新定位后再进入下面的选中流程。
        sx = bbox[0] + match.x
        sy = bbox[1] + match.y
        if use_coins:
            try:
                if not self._use_equipment_coins(cfg, coin_templates, sx, sy, body):
                    return False
            except CoinUseIncomplete as exc:
                # 遮挡/落点失败只意味着本次金币没用成，不是停止卖牌的理由。
                # 干员已买进备战区，若不继续出售会占格甚至合成/卡住经营。
                self._log(
                    f"买后自动用金币：{exc} → 放弃本次用金币，"
                    "继续卖刚买的干员（不再让找不到金币阻止出售）。"
                )
            match, bbox, stopped = find_best(1.10)
            if stopped:
                return False
            if match.inliers < cfg.sell_min_inliers:
                raise RuntimeError(
                    "买后自动用金币：用完金币后在备战区找不到刚买的干员（已重试约1秒），已停止。"
                )

        bench = cfg.bench_region_tuple()
        if bench is None:
            raise RuntimeError("买后立即卖缺少备战区区域。")
        _region, _base, origin = self.screen_geometry()
        bench_bottom = origin[1] + bench[1] + bench[3]
        requested_offset = int(cfg.sell_select_offset_y)
        # 只有拿到OCR reader且知道目标显示名时才做选中后的身份校验。
        check_selection_ocr = bool(self._reward_ocr_reader is not None
                                   and str(operator_name).strip()
                                   and cfg.target_window.strip())
        for selection_try in range(3):
            sx = bbox[0] + match.x
            sy = bbox[1] + match.y
            select_x = sx
            select_y = sy + requested_offset
            applied_offset = requested_offset
            if select_y > bench_bottom - 8:
                # 实测2026-12-29 22:52：SIFT中心正确落在新买的逻各斯身上，但再向下
                # +80px越过备战区底边，点到了下方商店的华法琳卡面，随后按X当然卖不出，
                # 画面看起来就是“买完又点了一下商店牌但没买”。贴近底边时自动退回中心。
                select_y = min(sy, bench_bottom - 8)
                applied_offset = select_y - sy
                self._log(
                    f"买后立即卖：按配置向下偏 {requested_offset}px 会到 "
                    f"({select_x}, {sy + requested_offset})，越过备战区底边 {bench_bottom}，"
                    f"可能点到商店牌 → 自动改为 ({select_x}, {select_y})"
                    f"（实际偏移 {applied_offset}px）"
                )
            self._log(
                f"买后立即卖：备战区找到本体（内点 {match.inliers}，候选 {match.matches}）"
                f" → 点击选中 ({select_x}, {select_y})"
                f"（向下偏 {applied_offset}px，避开装备槽）"
            )
            require_foreground()
            self._click_screen(select_x, select_y)

            # 点击选中后先等界面稳定。以前只等 300ms，面板动画还没好就按 X/拖拽会无效。
            if self._stop_event.wait(max(cfg.sell_after_select_ms, 1000) / 1000.0):
                return False

            if not check_selection_ocr:
                break  # 旧测试/无OCR运行保持原逻辑
            # 实验版防护：买完若误点到商店牌，画面会显示“确认购买”和别的干员详情；
            # 此时绝不能再按出售键（会卖错已有的干员或完全无效）。
            ocr_error = ""
            try:
                origin_now = self.screen_geometry()[2]
                size_now = self.backend.client_size(cfg.target_window)
                if size_now is None:
                    raise RuntimeError("找不到窗口大小")
                full_shot = self.backend.grab((origin_now[0], origin_now[1],
                                               int(size_now[0]), int(size_now[1])))
                full_hits = self._reward_ocr_reader(full_shot)
                status, observed = classify_selected_operator_ocr(
                    full_hits, operator_name, int(size_now[0]), int(size_now[1]),
                    target_keywords=operator_keywords)
            except Exception as exc:  # noqa: BLE001
                status, observed, ocr_error = "ocr_error", "", str(exc)
            if status == "expected":
                self._log(
                    f"买后立即卖：已选中目标「{operator_name}」（OCR校验通过）"
                )
                break
            if status == "keyword_only":
                strong_inliers = max(16, int(cfg.sell_min_inliers) * 2)
                if match.inliers >= strong_inliers:
                    self._log(
                        f"买后立即卖：详情大字名字OCR没读准，但读到目标「{operator_name}」"
                        f"自己的盟约辅助词「{observed}」；同时SIFT强匹配"
                        f"（内点 {match.inliers}/{match.matches} ≥ {strong_inliers}）"
                        " → 确认选中的仍是目标，继续出售流程（不按ESC）。"
                    )
                    break
                self._log(
                    f"买后立即卖：详情读到盟约辅助词「{observed}」，但SIFT内点"
                    f" {match.inliers}/{match.matches} 低于确认值 {strong_inliers}；"
                    "身份不够确定，没有按ESC、没有按出售键，本轮停止。"
                )
                raise RuntimeError(
                    f"买后立即卖：仅凭盟约词「{observed}」不足以确认选中「{operator_name}」"
                    f"（SIFT内点{match.inliers}）；未按ESC、未按出售键。"
                )
            if status == "ocr_error":
                # OCR本身失败时无法判断画面上有没有详情/确认购买。此时既不能按X
                # （可能卖错），也不能按ESC（可能打开退出模拟确认）；只报错退出本轮。
                self._log(
                    f"买后立即卖：点击选中后OCR身份校验异常（{ocr_error}）→ "
                    "不确定是否选中，未按ESC也未按出售键，本次不出售。"
                )
                raise RuntimeError(
                    f"买后立即卖：OCR身份校验异常，未确认是否选中「{operator_name}」；"
                    "未按ESC、未按出售键，避免误操作。"
                )
            if status == "shop_card":
                what = f"点到商店牌，详情是「{observed or '?'}」并有「确认购买」按钮"
            elif status == "wrong_operator":
                what = (f"详情读到「{observed}」，不是目标「{operator_name}」"
                        if observed else f"详情已打开但OCR没读出目标「{operator_name}」")
            elif status == "none":
                what = "没有出现干员详情/出售按钮，这次点击没有选中任何干员"
            else:
                what = "OCR返回了无法确认的状态"
            if ocr_error:
                what += f"；OCR校验异常：{ocr_error}"
            if status in ("shop_card", "wrong_operator"):
                # 2026-12-30 12:47教训：即使明确看到详情/出售按钮，ESC仍可能
                # 退出模拟。实验版从此绝不自动发送ESC：发现可能选错就立即停手，
                # 不按X、不重试点击，把取消留给用户手动处理。
                self._log(
                    f"买后立即卖：点击后身份校验未通过（{what}）→ 不按ESC、"
                    "不按出售键，立即停止本轮，请手动取消当前选中。"
                )
                raise RuntimeError(
                    f"买后立即卖：没有确认选中的是「{operator_name}」（{what}）；"
                    "未按ESC、未按出售键，已停止。请手动取消当前选中后重试。"
                )
            # 走到这里只能是none/未知：没有选中界面。绝不按ESC，只等待后
            # 重新SIFT定位并再点一次；点空本身不会改变游戏状态。
            self._log(
                f"买后立即卖：点击后没点中任何干员（{what}）→ 不按ESC，"
                "重新定位后再试。"
            )
            if self._stop_event.wait(0.20):
                return False
            if selection_try < 2:
                match, bbox, stopped = find_best(0.90)
                if stopped:
                    return False
                if match.inliers < cfg.sell_min_inliers:
                    raise RuntimeError(
                        f"买后立即卖：第{selection_try + 1}次点击没有选中「{operator_name}」，"
                        "重新在备战区也找不到足够强的本体匹配，未按出售键。"
                    )
                self._log(
                    f"买后立即卖：已重新定位目标「{operator_name}」"
                    f"（内点 {match.inliers}，候选 {match.matches}），再试一次选中…"
                )
                continue
            raise RuntimeError(
                f"买后立即卖：连续{selection_try + 1}次点击都没有出现选中详情，"
                f"未选中「{operator_name}」；没有按ESC或出售键，避免误操作。"
            )

        # 用完金币的干员：点击选中后它会被详情面板顶到另一个位置（录屏实测 x 约 1612→1166）。
        # 必须在选中后的新画面里再找一次本体，然后从新位置拖到右下角出售。
        # 这个拖拽方式是可选的（coin_sell_use_drag），默认走下面的按 X。
        if use_coins and cfg.coin_sell_use_drag:
            after = BodyMatch()
            for drag_try in range(2):
                moved = BodyMatch()
                moved_bbox = (0, 0, 0, 0)
                for _ in range(7):
                    moved, moved_bbox = find()
                    if moved.inliers >= cfg.sell_min_inliers:
                        break
                    if self._stop_event.wait(0.08):
                        return False
                if moved.inliers < cfg.sell_min_inliers:
                    raise RuntimeError(
                        "买后立即卖：点击选中后重新定位不到刚选中的干员（已重试 7 次）。"
                    )
                drag_x = moved_bbox[0] + moved.x
                # 金币已经用完，不会再有装备槽遮挡；直接按住重新找到的本体中心。
                drag_y = moved_bbox[1] + moved.y
                target_x, target_y = self._sell_drag_target(cfg)
                if drag_try == 0:
                    self._log(
                        f"买后立即卖：选中后干员移位，重新定位到 ({drag_x}, {drag_y})"
                        f"（内点 {moved.inliers}）→ 拖到右下角出售区 ({target_x}, {target_y})…"
                    )
                else:
                    self._log(
                        f"买后立即卖：重新定位到 ({drag_x}, {drag_y})"
                        f"（内点 {moved.inliers}）→ 再拖到右下角出售区 ({target_x}, {target_y})…"
                    )
                self._drag_screen(
                    drag_x, drag_y, target_x, target_y,
                    hold_ms=cfg.coin_drag_hold_ms, steps=cfg.coin_drag_steps,
                    step_ms=cfg.coin_drag_step_ms,
                )
                if self._stop_event.wait(
                        max(cfg.sell_after_key_ms, cfg.coin_after_drag_ms, 350) / 1000.0):
                    return False
                after, _ = find()
                if after.inliers < cfg.sell_min_inliers:
                    # 松手后画面放大可能还没切回来；先多等几拍，别把“缩放中找不到”误判成已售出。
                    for _ in range(6):
                        if self._stop_event.wait(0.12):
                            return False
                        after, _ = find()
                        if after.inliers >= cfg.sell_min_inliers:
                            break
                if after.inliers < cfg.sell_min_inliers:
                    self._log("买后立即卖：干员已拖到右下角出售，确认售出，恢复刷新。")
                    return True
                if drag_try == 0:
                    self._log(
                        f"买后立即卖：拖到右下角后仍看到本体（内点 {after.inliers}），"
                        "重新定位后再拖一次…"
                    )
                    if self._stop_event.wait(0.15):
                        return False
            raise RuntimeError(
                f"买后立即卖：两次把干员拖到右下角后仍看到本体（内点 {after.inliers}）。"
            )

        # 不用金币的干员（默认）；以及用完金币后选择“按 X”的模板。
        # 点击后至少等 1000ms 再按 X，直接按 X，不再拖右下角。
        key = str(cfg.sell_key or "").strip().upper()
        sold = False
        after = BodyMatch()
        for key_try in range(2):
            require_foreground()
            self.backend.key_tap(ord(key))
            if key_try == 0:
                self._log(f"买后立即卖：已按 {key}，检查是否售出…")
            else:
                self._log(f"买后立即卖：还没卖出去，再按一次 {key} 检查…")
            if self._stop_event.wait(cfg.sell_after_key_ms / 1000.0):
                return False
            after, _ = find()
            if after.inliers < cfg.sell_min_inliers:
                sold = True
                break
            if self._stop_event.wait(0.2):
                return False
        if not sold:
            raise RuntimeError(
                f"买后立即卖：点击选中并按 {key} 后仍看到这张干员"
                f"（内点 {after.inliers}），可能没卖成功，或备战区还有一张同名干员。"
            )
        self._log("买后立即卖：已确认售出，恢复刷新。")
        return True

    def _recognize_shop_ocr(self, shot: np.ndarray,
                            template_labels: Sequence[str],
                            template_keywords: Optional[Sequence[str]] = None) -> list[MatchResult]:
        """MaaFW实验版：只按OCR名称返回每张启用模板的最佳命中（不再匹配截图）。"""
        if self._shop_ocr_reader is None:
            raise RuntimeError("没有注入商店 OCR reader")
        return match_shop_ocr_cards(self._shop_ocr_reader(shot), template_labels,
                                    template_keywords=template_keywords)

    # ---- 主循环 ----
    def run(self) -> None:  # noqa: C901 - 调度循环故意写在一个地方，便于核对时序
        cfg = self.config
        clock = time.perf_counter
        started = clock()
        self._set(running=True, started_at=started, elapsed=0.0,
                  hits=0, score=0.0, funds=None, stop_reason="", last_error="")
        try:
            cfg.validate()
            if cfg.relative_to_window and cfg.target_window.strip():
                _client_size = getattr(self.backend, "client_size", None)
                _winsize = (_client_size(cfg.target_window)
                            if callable(_client_size) else None)
                _layout_problems = (cfg.geometry_problems(*_winsize)
                                    if _winsize is not None else [])
                if _layout_problems:
                    raise RuntimeError(
                        "窗口尺寸与标定不一致，已拒绝启动，没有发送任何鼠标/键盘输入：\n"
                        + "\n".join("• " + x for x in _layout_problems)
                        + "\n请把游戏窗口恢复到标定时的尺寸，或重新标定所有区域后再开始。"
                    )
            enabled_indices = cfg.enabled_template_indices()
            if not enabled_indices:
                raise ValueError("「干员图像识别」和「装备图像识别」里还没有启用的模板，请至少启用一张。")
            templates = load_templates([cfg.templates[i] for i in enabled_indices])
            if not templates:
                raise ValueError("没有可用的模板图片。")
            template_labels = [
                (str(cfg.template_names[i]).strip()
                 if i < len(cfg.template_names) and str(cfg.template_names[i]).strip()
                 else Path(cfg.templates[i]).stem)
                for i in enabled_indices
            ]
            template_ocr_keywords = [
                (str(cfg.template_ocr_keywords[i]).strip()
                 if i < len(cfg.template_ocr_keywords)
                 and str(cfg.template_ocr_keywords[i]).strip() else "")
                for i in enabled_indices
            ]
            # 干员模板才参与奖励选择和买卖干员流程；装备模板只走普通“识别→购买”。
            operator_local_indices = [
                local_i for local_i, original_i in enumerate(enabled_indices)
                if cfg.template_kind_at(original_i) == "operator"
            ]
            equipment_local_indices = [
                local_i for local_i, original_i in enumerate(enabled_indices)
                if cfg.template_kind_at(original_i) == "equipment"
            ]
            operator_templates = [templates[local_i] for local_i in operator_local_indices]
            operator_labels = [template_labels[local_i] for local_i in operator_local_indices]
            # 注意：MatchResult.template_index 是“所有启用模板（含装备）”里的下标。
            # 不能用只含干员的过滤列表去索引；模板顺序混过装备时会越界/读错关键词。
            operator_keyword_by_local = map_enabled_operator_keywords(
                template_ocr_keywords, operator_local_indices)
            # 「领奖时排除干员」是独立于买牌模板的另一组图；只在自动处理晋升奖励时使用。
            reward_exclude_templates: list[TemplateImage] = []
            reward_exclude_labels: list[str] = []
            if cfg.reward_enabled:
                for i in cfg.enabled_reward_exclude_indices():
                    p = cfg.reward_exclude_templates[i]
                    try:
                        reward_exclude_templates.append(load_template(p))
                    except Exception as exc:
                        raise ValueError(f"「领奖排除干员」模板无法使用（{Path(p).name}）：{exc}") from exc
                    alias = (str(cfg.reward_exclude_names[i]).strip()
                             if i < len(cfg.reward_exclude_names) else "")
                    reward_exclude_labels.append(alias or Path(p).stem)
            money_min_funds = [
                max(0, int(cfg.template_min_funds[i]))
                if i < len(cfg.template_min_funds) else 0
                for i in enabled_indices
            ]
            need_money = any(v > 0 for v in money_min_funds)
            money_digit_templates: Optional[np.ndarray] = None
            if need_money and self._money_ocr_reader is None:
                try:
                    money_digit_templates = load_money_digit_templates(cfg.money_templates)
                except Exception as exc:
                    raise ValueError(f"资金数字模板不可用：{exc}") from exc
            region, base_click, _origin = self.screen_geometry()
            for t in templates:
                if t.width > region[2] or t.height > region[3]:
                    raise ValueError(
                        f"模板「{Path(t.path).name}」({t.width}x{t.height}) 比检测区域"
                        f"({region[2]}x{region[3]}) 还大，无法匹配。请重新截图或扩大检测区域。"
                    )

            # 给开启了“买后立即卖”或“精锐后再卖”的模板预先算好本体 SIFT 特征。
            # 字典的 key 是过滤后 templates 的下标（也就是 MatchResult.template_index）。
            auto_sell_bodies: dict[int, BodyTemplate] = {}
            elite_sell_bodies: dict[int, BodyTemplate] = {}
            for local_index, original_index in enumerate(enabled_indices):
                if cfg.template_kind_at(original_index) != "operator":
                    continue
                auto_flag = (original_index < len(cfg.template_auto_sell)
                             and cfg.template_auto_sell[original_index])
                elite_flag = (original_index < len(cfg.template_elite_sell)
                              and cfg.template_elite_sell[original_index])
                if not (auto_flag or elite_flag):
                    continue
                body_path = (cfg.template_bodies[original_index]
                             if original_index < len(cfg.template_bodies) else "")
                try:
                    body_tpl = load_body_template(body_path)
                except Exception as exc:
                    raise ValueError(
                        f"模板「{Path(cfg.templates[original_index]).name}」的干员本体模板无法使用：{exc}"
                    ) from exc
                if auto_flag:
                    auto_sell_bodies[local_index] = body_tpl
                if elite_flag:
                    elite_sell_bodies[local_index] = body_tpl

            auto_use_coins: set[int] = set()
            coin_templates: list[TemplateImage] = []
            for local_index, original_index in enumerate(enabled_indices):
                if (cfg.template_kind_at(original_index) == "operator"
                        and original_index < len(cfg.template_use_coins)
                        and cfg.template_use_coins[original_index]):
                    auto_use_coins.add(local_index)
            if auto_use_coins:
                if not cfg.coin_templates:
                    raise ValueError("已开启「买后自动用金币」，但没有可用的金币模板。")
                try:
                    coin_templates = load_templates(cfg.coin_templates)
                except Exception as exc:
                    raise ValueError(
                        "「金币识别模板」无法读取："
                        f"{exc}。请到「金币识别模板」重新截屏添加，或点「用内置」恢复。"
                    ) from exc

            template_desc = (
                f"{len(templates)}/{len(cfg.templates)} 张（已勾选）"
                if len(templates) != len(cfg.templates) else f"{len(templates)} 张"
            )
            template_desc += (
                f"（干员 {len(operator_templates)} 张、装备 {len(equipment_local_indices)} 张）"
            )
            shop_ocr_mode = self._shop_ocr_reader is not None
            match_threshold = (SHOP_OCR_NAME_MIN_CONFIDENCE if shop_ocr_mode
                               else float(cfg.threshold))
            if shop_ocr_mode:
                self._log(
                    "开始运行：连点间隔 {}ms，识别间隔 {}ms，MaaOCR名称置信度门槛 {:.2f}，名称条目 {}".format(
                        cfg.click_interval_ms, cfg.detect_interval_ms, match_threshold, template_desc
                    )
                )
                self._log(
                    "MaaFW实验版：商店牌只用 MaaOCR 读干员名/装备名，不再用卡面模板匹配；"
                    "模板的显示名必须写对：与游戏内正式名称完全一致（如「迷迭香」「凯瑟琳」），"
                    "不能写昵称、简写、同音字或错字；名字写错会识别不到或出售校验失败。"
                )
                for kw_label, kw_raw in zip(template_labels, template_ocr_keywords):
                    kw_tokens = parse_ocr_keywords(kw_raw)
                    if kw_tokens:
                        self._log(
                            f"MaaOCR盟约关键词「{kw_label}」："
                            + "、".join(kw_tokens)
                            + "（名称读不出/读错时，要求这些词全部出现在同一张卡上）"
                        )
            else:
                self._log(
                    "开始运行：连点间隔 {}ms，识别间隔 {}ms，阈值 {:.2f}，模板 {}".format(
                        cfg.click_interval_ms, cfg.detect_interval_ms, cfg.threshold, template_desc
                    )
                )
            if reward_exclude_templates:
                self._log(
                    "领奖排除干员已启用：" + "、".join(reward_exclude_labels)
                    + "（三选一里命中这些模板的选项会跳过）"
                )
            if auto_sell_bodies:
                sell_key = str(cfg.sell_key).strip().upper()
                sell_how = ("用完金币后拖到右下角出售；其他模板按 "
                            f"{sell_key}" if cfg.coin_sell_use_drag
                            else f"出售键 {sell_key}（用完金币后也按 X）")
                self._log(f"买后立即卖已开启：{len(auto_sell_bodies)} 张模板，{sell_how}")
            if elite_sell_bodies:
                elite_names = "、".join(template_labels[i] for i in elite_sell_bodies)
                self._log(
                    f"精锐后再卖已开启：{elite_names}（买下先留着，累计3张合成精锐；"
                    "领完精锐奖励后在备战区卖掉这张精锐）"
                )
            if auto_use_coins:
                self._log(f"买后自动用金币已开启：{len(auto_use_coins)} 张模板，金币模板 {len(coin_templates)} 张")
            # 低分辨率提醒：不阻止运行，但明确告诉用户为什么可能漏识/误识。
            # 模板与截图同分辨率、同窗口大小时识别才最稳；改过分辨率必须重截模板/重标区域。
            try:
                win_size = (self.backend.client_size(cfg.target_window)
                            if cfg.target_window.strip() else None)
            except Exception:
                win_size = None
            if win_size is not None:
                win_w, win_h = int(win_size[0]), int(win_size[1])
                if 0 < win_w < 1800 or 0 < win_h < 1000:
                    self._log(
                        f"分辨率提醒：目标窗口只有 {win_w}×{win_h}，低于约1920×1080。"
                        "低分辨率下小图标、资金数字和卡面更容易漏识或误识，建议调高游戏分辨率；"
                        "改过分辨率/窗口大小后必须重新截模板并标定区域。"
                    )
            if need_money:
                conditions = "，".join(
                    f"{template_labels[i]}≥{money_min_funds[i]}"
                    for i in range(len(templates)) if money_min_funds[i] > 0
                )
                self._log(f"最低资金条件已开启：{conditions}（读不到资金时只买没有资金条件的模板）")
            next_click = clock()
            next_detect = clock()
            last_shop_ocr_error = ""
            # single_trigger 的“已触发”记录： (模板索引, 匹配中心 x, 匹配中心 y)。
            # 用位置而不是一个全局布尔值，这样同一家商店里同时出现两张要买的牌
            # （例如锏 + 逻各斯）时，买完第一张还能继续买第二张；但同一张牌
            # 买下前的“确认购买”高亮不会被反复点击。
            blocked_match: Optional[tuple[int, int, int]] = None
            was_gated = False
            last_money_skip_msg = ""
            # 最近一次买下的模板（用于精锐后再卖：领完精锐奖励后知道该卖哪一张精锐）。
            last_bought_local: Optional[int] = None

            while not self._stop_event.is_set():
                now = clock()
                self._set(elapsed=now - started)

                # 1) 左上角紧急停止
                if cfg.corner_stop:
                    cx, cy = self.backend.cursor_pos()
                    if cx <= 2 and cy <= 2:
                        self._requested_reason = "鼠标移到屏幕左上角，紧急停止"
                        break

                # 2) 前台窗口门控：不满足时完全不发鼠标事件
                if cfg.foreground_only and cfg.target_window.strip():
                    active = self.backend.is_foreground(cfg.target_window)
                    if not active:
                        if not was_gated:
                            self._log(f"等待「{cfg.target_window}」处于前台…")
                            was_gated = True
                        self._stop_event.wait(0.03)
                        continue
                    if was_gated:
                        self._log("目标窗口已在前台，继续。")
                        was_gated = False

                # 3) 识别。每次连点（刷新）期限到达时也强制先识别一次：
                #    否则如果识别间隔比连点间隔慢，某个商店画面可能在两次
                #    “识别间隔”之间就被下一次刷新盖掉，看起来就是“刷太快没识别出来”。
                if now >= next_detect or clock() >= next_click:
                    region, base_click, origin = self.screen_geometry()
                    reward_bench_snapshot = None
                    if cfg.reward_enabled and cfg.reward_auto_sell:
                        shot, reward_bench_snapshot = self._grab_shop_with_reward_baseline(
                            cfg, region, origin)
                    else:
                        shot = self.backend.grab(region)
                    if cfg.reward_enabled:
                        try:
                            reward_handled = self._handle_reward_screen(
                                cfg, shot, region, operator_templates, operator_labels,
                                reward_exclude_templates, reward_exclude_labels,
                                self._reward_ocr_reader)
                        except (RewardOptionsExcluded, RewardAutoSellError):
                            raise
                        except Exception as exc:  # noqa: BLE001 - 单次奖励处理失败
                            if cfg.stop_on_error:
                                raise
                            self._log(f"晋升奖励处理出错，已跳过并继续刷新：{exc}")
                            self._stop_event.wait(0.4)
                            now3 = clock()
                            next_detect = now3
                            next_click = now3
                            continue
                        if reward_handled:
                            # F9 may arrive in the middle of reward confirmation. _handle_reward_screen
                            # returns True on interruption so callers know it saw the screen, but that is
                            # NOT proof the choice was completed. Never claim reward / start selling after stop.
                            if self._stop_event.is_set():
                                break
                            elite_idx = last_bought_local
                            last_bought_local = None
                            auto_sold_name = self._last_reward_auto_sold_name
                            self._last_reward_auto_sold_name = ""
                            same_elite_already_sold = False
                            if (elite_idx is not None and elite_idx in elite_sell_bodies
                                    and auto_sold_name):
                                elite_label_for_match = template_labels[elite_idx]
                                if same_reward_operator_name(auto_sold_name, elite_label_for_match):
                                    same_elite_already_sold = True
                                    self._log(
                                        f"奖励后自动卖出：刚售出的奖励干员「{auto_sold_name}」与"
                                        f"同名合成的精锐「{elite_label_for_match}」是同一格位；"
                                        "旧的「精锐后再卖」已完成，跳过第二次寻找，避免重复出售。"
                                    )
                                else:
                                    self._log(
                                        f"奖励后自动卖出：已先售出奖励干员「{auto_sold_name}」；"
                                        f"它不同于刚升精锐的「{elite_label_for_match}」，"
                                        "继续按旧「精锐后再卖」出售后者。"
                                    )
                            if (elite_idx is not None and elite_idx in elite_sell_bodies
                                    and not same_elite_already_sold):
                                self._log(
                                    f"精锐后再卖：精锐奖励已领取，开始在备战区出售"
                                    f"「{template_labels[elite_idx]}」的精锐…"
                                )
                                try:
                                    completed = self._sell_new_operator(
                                        cfg, elite_sell_bodies[elite_idx],
                                        use_coins=elite_idx in auto_use_coins,
                                        coin_templates=coin_templates,
                                        all_templates=operator_templates,
                                        template_labels=operator_labels,
                                        reward_exclude_templates=reward_exclude_templates,
                                        reward_exclude_labels=reward_exclude_labels,
                                        operator_name=template_labels[elite_idx],
                                        operator_keywords=operator_keyword_by_local.get(elite_idx, ""),
                                    )
                                except (RewardOptionsExcluded, RewardAutoSellError):
                                    raise
                                except Exception as exc:  # noqa: BLE001 - 单次买后处理失败
                                    if cfg.stop_on_error:
                                        raise
                                    self._log(
                                        "本次精锐后再卖处理出错，已跳过并继续刷新"
                                        f"（未勾选“出错时停止”）：{exc}"
                                    )
                                else:
                                    if not completed:
                                        break
                            blocked_match = None
                            now3 = clock()
                            next_detect = now3
                            next_click = now3
                            continue
                    ocr_results: list[MatchResult] = []
                    if shop_ocr_mode:
                        try:
                            ocr_results = self._recognize_shop_ocr(
                                shot, template_labels, template_ocr_keywords)
                            last_shop_ocr_error = ""
                            result = (max(ocr_results,
                                          key=lambda r: (r.score, -r.template_index))
                                      if ocr_results else MatchResult())
                        except Exception as exc:  # noqa: BLE001 - 单次OCR失败不崩主循环
                            message = f"MaaOCR 读取商店牌名失败，本次不买：{exc}"
                            if message != last_shop_ocr_error:
                                self._log(message)
                                last_shop_ocr_error = message
                            ocr_results = []
                            result = MatchResult()
                    else:
                        result = best_match(shot, templates)
                    if need_money and result.score >= match_threshold:
                        # 有目标才读资金（小区域截图）；按「启用模板中当前买得起
                        # 的最高分」重新选，资金不够的高分牌直接跳过。
                        top_result = result
                        money_read = self._read_money(cfg, money_digit_templates)
                        funds_now = money_read[0] if money_read is not None else None
                        self._set(funds=funds_now)
                        eligible_indices = [
                            i for i, need in enumerate(money_min_funds)
                            if need == 0 or (funds_now is not None and funds_now >= need)
                        ]
                        if eligible_indices:
                            if shop_ocr_mode:
                                affordable = [
                                    ocr_results[i] for i in eligible_indices
                                    if i < len(ocr_results)
                                    and ocr_results[i].template_index >= 0
                                    and ocr_results[i].score >= match_threshold
                                ]
                                result = (max(affordable,
                                              key=lambda r: (r.score, -r.template_index))
                                          if affordable else MatchResult())
                            else:
                                sub = best_match(shot, [templates[i] for i in eligible_indices])
                                if sub.template_index >= 0 and sub.score >= cfg.threshold:
                                    sub.template_index = eligible_indices[sub.template_index]
                                    result = sub
                                else:
                                    result = MatchResult()
                        else:
                            result = MatchResult()
                        top_i = top_result.template_index
                        top_label = (template_labels[top_i]
                                     if 0 <= top_i < len(template_labels) else "?")
                        top_need = (money_min_funds[top_i]
                                    if 0 <= top_i < len(money_min_funds) else 0)
                        if result.score >= match_threshold:
                            last_money_skip_msg = ""
                            if result.template_index != top_i:
                                chosen_label = template_labels[result.template_index]
                                self._log(
                                    f"资金条件：当前资金 {funds_now}，跳过资金不足的"
                                    f"「{top_label}」（需要 ≥{top_need}）→ 改选「{chosen_label}」"
                                )
                        else:
                            if funds_now is None:
                                msg = (f"资金条件：读不到资金数字，先不买「{top_label}」"
                                       f"（需要资金 ≥{top_need}）。请检查「资金数字区域」标定。")
                            else:
                                msg = (f"资金条件：当前资金 {funds_now} <「{top_label}」"
                                       f"所需的 ≥{top_need}，这次不点它。")
                            if msg != last_money_skip_msg:
                                self._log(msg)
                                last_money_skip_msg = msg
                    self._set(score=clamp_score(result.score))

                    if cfg.single_trigger and blocked_match is not None:
                        center_tolerance = 12 if shop_ocr_mode else 5
                        same_match = (
                            result.template_index == blocked_match[0]
                            and abs(result.center[0] - blocked_match[1]) <= center_tolerance
                            and abs(result.center[1] - blocked_match[2]) <= center_tolerance
                        )
                        if (not same_match
                                or (not shop_ocr_mode
                                    and result.score < match_threshold - 0.03)):
                            # 原来那张已经消失 / 分数回落，或者最高匹配换成了另一张牌
                            blocked_match = None

                    ready = result.score >= match_threshold and (not cfg.single_trigger or blocked_match is None)

                    if ready and cfg.verify_click and shop_ocr_mode and result.ocr_context:
                        # 实验版：同一次OCR里名称/盟约已共同确认（或盟约词完整确认了
                        # 被误认的单字名）。盟约词OCR稳定，直接信任这张截图并立即点，
                        # 不再等250ms重读；否则低分单字名短暂出现时永远等不到第二次。
                        mode_text = ("名称+盟约词" if result.ocr_source == "name+context"
                                     else "盟约词")
                        self._log(
                            f"复核：MaaOCR {mode_text}「{result.ocr_context}」已在该帧确认"
                            f"目标「{template_labels[result.template_index]}」，直接按OCR框中心"
                            f" {result.center} 点击（不再等待重读）"
                        )
                    if ready and cfg.verify_click and not (shop_ocr_mode and result.ocr_context):
                        # 防刷新竞态：刚看到模板时先暂停连点（不用再点刷新），
                        # 等一小会儿后重新截图。只要还是同一张模板就算数：
                        # 1) 22:08 的 9.47s，落位动画让中心从 (448,319) 移到 (448,295)，
                        #    旧代码的 ±5px 判定会把同一张牌误当成“画面变了”；
                        # 2) 22:31 的 28.7s，刷新光效渐暗让分数从 0.934 掉到 0.841，
                        #    旧代码的复核要求仍 ≥0.88，同样会放弃。现在允许同模板
                        #    比阈值低 0.10 以内，且按复核到的最新中心和分数点击。
                        # 如果复核时换成了别的模板，或分数掉超过容差，才放弃。
                        if cfg.verify_delay_ms > 0:
                            self._stop_event.wait(cfg.verify_delay_ms / 1000.0)
                        if self._stop_event.is_set():
                            break
                        region, base_click, _origin = self.screen_geometry()
                        # 只复核最初选中的那一张。不能拿「所有模板的最高分」来比：
                        # 若最高分那张因资金不够被跳过、改选了分数稍低的买得起
                        # 的牌，这里会再次看到那张买不起的牌而误判「不是同一张」。
                        if shop_ocr_mode:
                            try:
                                check_list = self._recognize_shop_ocr(
                                    self.backend.grab(region),
                                    [template_labels[result.template_index]],
                                    [template_ocr_keywords[result.template_index]],
                                )
                                check = check_list[0]
                            except Exception as exc:  # noqa: BLE001 - 复核失败不点
                                self._log(f"复核：MaaOCR 读取名字失败，本次不点：{exc}")
                                now3 = clock()
                                next_detect = now3
                                next_click = now3
                                continue
                            check.template_index = result.template_index
                        else:
                            check = match_one(self.backend.grab(region),
                                              templates[result.template_index])
                            check.template_index = result.template_index
                        self._set(score=clamp_score(check.score))
                        still_same = verify_same_match(result, check, match_threshold)
                        if not still_same:
                            # 画面在点击前变了（刷新出了下一家商店）：不点击，重新识别。
                            now3 = clock()
                            next_detect = now3
                            next_click = now3
                            continue
                        verify_need = (money_min_funds[result.template_index]
                                       if result.template_index < len(money_min_funds) else 0)
                        if verify_need > 0:
                            money_check = self._read_money(cfg, money_digit_templates)
                            funds_after = money_check[0] if money_check is not None else None
                            self._set(funds=funds_after)
                            if funds_after is None:
                                self._log(
                                    f"复核：读不到资金数字，不能确认资金 ≥{verify_need}，"
                                    "这次先不点。"
                                )
                                now3 = clock()
                                next_detect = now3
                                next_click = now3
                                continue
                            if funds_after < verify_need:
                                self._log(
                                    f"复核：当前资金 {funds_after}，已不足 "
                                    f"「{template_labels[result.template_index]}」所需的 ≥{verify_need}，"
                                    "这次先不点。"
                                )
                                now3 = clock()
                                next_detect = now3
                                next_click = now3
                                continue
                            self._log(
                                f"复核：当前资金 {funds_after}，仍满足 "
                                f"「{template_labels[result.template_index]}」的 ≥{verify_need} 条件"
                            )
                        if (check.center != result.center
                                or check.score < match_threshold
                                or abs(check.score - result.score) > 0.03):
                            if shop_ocr_mode:
                                if check.ocr_source == "context":
                                    raw_note = (f"OCR名字仍读成「{check.ocr_text}」，"
                                                if check.ocr_text else "名称OCR仍没读出，")
                                    self._log(
                                        f"复核：MaaOCR {raw_note}但盟约词「{check.ocr_context}」"
                                        f" 仍全部命中（最低置信度 {result.score:.3f}→{check.score:.3f}），"
                                        f"确认仍是目标「{template_labels[result.template_index]}」，"
                                        f"按最新位置点击 {check.center}"
                                    )
                                else:
                                    self._log(
                                        f"复核：MaaOCR「{check.ocr_text or template_labels[result.template_index]}」"
                                        f" 置信度 {result.score:.3f}→{check.score:.3f}，"
                                        f"名字框中心 {result.center}→{check.center}，仍是同一张，"
                                        "按复核到的最新位置点击"
                                    )
                            else:
                                self._log(
                                    f"复核：{Path(templates[result.template_index].path).name} "
                                    f"分数 {result.score:.3f}→{check.score:.3f}，"
                                    f"中心 {result.center}→{check.center}，仍是同一张，"
                                    "按复核到的最新位置点击"
                                )
                        result = check

                    if ready:
                        self._set(hits=self.state.hits + 1)
                        hit_no = self.state.hits
                        if cfg.reward_auto_sell and reward_bench_snapshot is not None:
                            # 只把“已确认要买这张牌的同一张正常截图”作为领奖前基线。
                            # 买下后的入场/变暗/合成动画绝不能覆盖它（v13实际因此把
                            # 全屏变暗帧当基线，导致奖励后差分整片过宽而拒卖）。
                            self._reward_bench_baseline = reward_bench_snapshot
                        tx = region[0] + result.center[0] + cfg.offset_x
                        ty = region[1] + result.center[1] + cfg.offset_y
                        clicks = max(1, int(cfg.hit_clicks))
                        suffix = f" ×{clicks}" if clicks > 1 else ""
                        if shop_ocr_mode:
                            if result.ocr_source == "context":
                                raw_note = (f"（OCR名字原文「{result.ocr_text}」读错/不稳定）"
                                            if result.ocr_text else "（名字OCR没读出）")
                                self._log(
                                    f"命中 #{hit_no}：MaaOCR 用盟约词「{result.ocr_context}」"
                                    f" 确认目标「{template_labels[result.template_index]}」{raw_note}"
                                    f"（盟约词最低置信度 {result.score:.3f}）"
                                    f" → 点击 ({tx}, {ty}){suffix}"
                                )
                            else:
                                self._log(
                                    f"命中 #{hit_no}：MaaOCR 名字「{result.ocr_text or template_labels[result.template_index]}」"
                                    + (f"（+盟约「{result.ocr_context}」同帧确认）" if result.ocr_context else "")
                                    + f" → 目标「{template_labels[result.template_index]}」"
                                    f"（置信度 {result.score:.3f}） → 点击 ({tx}, {ty}){suffix}"
                                )
                        else:
                            self._log(
                                f"命中 #{hit_no}：匹配 {result.score:.3f}（{Path(templates[result.template_index].path).name}）"
                                f" → 点击 ({tx}, {ty}){suffix}"
                            )
                        action_start = clock()
                        # 卫戍协议买干员：第一次点卡片是“选中”，再点一次“确认购买”。
                        # 两次点击之间沿用「连点间隔」；只点一次只会选中、不会买下。
                        for click_i in range(clicks):
                            if self._stop_event.is_set():
                                break
                            self._click_screen(tx, ty)
                            if click_i + 1 < clicks:
                                if self._stop_event.wait(max(0.01, cfg.click_interval_ms / 1000.0)):
                                    break
                        if self._stop_event.is_set():
                            break
                        if cfg.single_trigger:
                            blocked_match = (result.template_index, result.center[0], result.center[1])

                        # 精锐后再卖：先不卖。等之后出现精锐奖励（三张合成）并领取完，
                        # 顶部的晋升奖励分支会用这里的最近购买记录找到该精锐并卖掉。
                        last_bought_local = result.template_index
                        if result.template_index in elite_sell_bodies:
                            self._log(
                                f"精锐后再卖：「{template_labels[result.template_index]}」已买下，先留着；"
                                "出现精锐奖励并领完后再卖。"
                            )

                        # 3.5) 买后立即卖：在备战区找本体 → 点击 → 按出售键 → 确认售出
                        if result.template_index in auto_sell_bodies:
                            try:
                                completed = self._sell_new_operator(
                                    cfg, auto_sell_bodies[result.template_index],
                                    use_coins=result.template_index in auto_use_coins,
                                    coin_templates=coin_templates,
                                    all_templates=operator_templates,
                                    template_labels=operator_labels,
                                    reward_exclude_templates=reward_exclude_templates,
                                    reward_exclude_labels=reward_exclude_labels,
                                    operator_name=template_labels[result.template_index],
                                    operator_keywords=operator_keyword_by_local.get(result.template_index, ""),
                                )
                            except (RewardOptionsExcluded, RewardAutoSellError):
                                raise
                            except Exception as exc:  # noqa: BLE001 - 单次买后处理失败
                                if cfg.stop_on_error:
                                    raise
                                self._log(
                                    "本次买后处理出错，已跳过并继续刷新"
                                    f"（未勾选“出错时停止”）：{exc}"
                                )
                            else:
                                if not completed:
                                    break

                        # 4) 触发后等待：从首次触发算起。期间不识别也不连点
                        pause_until = action_start + cfg.after_trigger_ms / 1000.0
                        self._stop_event.wait(max(0.0, pause_until - clock()))
                        now2 = clock()
                        next_detect = now2
                        next_click = now2
                        continue

                    # 从这一轮「开始截图」的时刻算下一次识别，而不是等截图+匹配
                    # 全部做完之后再额外加 detect_interval。后者实测让一轮变成
                    # 截图约110ms + 奖励检查约10ms + 模板匹配约73ms + 间隔80ms
                    # ≈ 280ms；有的目标商店只显示约230ms，就会随机被刷新漏掉。
                    # 改成按开始时间排期后，一轮约190ms，目标是≥80ms就立刻下一轮。
                    next_detect = now + cfg.detect_interval_ms / 1000.0

                # 5) 常规连点
                if clock() >= next_click:
                    region, base_click, _origin = self.screen_geometry()
                    self._click_screen(base_click[0], base_click[1])
                    next_click = clock() + cfg.click_interval_ms / 1000.0

                # 6) 睡到下一个日程点（但保持对停止信号的敏感）
                now = clock()
                timeout = max(0.0, min(next_detect - now, next_click - now, 0.05))
                if timeout > 0.0005:
                    self._stop_event.wait(timeout)

        except Exception as exc:  # noqa: BLE001 - 工作线程必须把错误交回界面
            self._set(last_error=str(exc))
            self._log(f"出错，已停止：{exc}")
        finally:
            elapsed = clock() - started
            if self._requested_reason:
                reason = self._requested_reason
            elif self.state.last_error:
                reason = "出错停止"
            else:
                reason = "已停止"
            self._set(running=False, elapsed=elapsed, stop_reason=reason)
            self._log(f"已停止（运行 {elapsed:.1f} 秒，命中 {self.state.hits} 次）")
            if self._finished_callback:
                try:
                    self._finished_callback()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# 配置文件辅助
# ---------------------------------------------------------------------------


def save_config_file(path: str | Path, config: ClickerConfig) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = config.to_dict()
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(p)


def load_config_file(path: str | Path) -> ClickerConfig:
    p = Path(path)
    if not p.exists():
        return ClickerConfig()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return ClickerConfig.from_dict(data)
    except (OSError, ValueError, json.JSONDecodeError):
        return ClickerConfig()
