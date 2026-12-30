"""卫戍自动倒转助手

一个 Windows 桌面小工具：按设定的间隔在固定位置连点鼠标，同时不断在一个
指定屏幕区域里寻找模板图片；一旦匹配分数达到阈值，就点击匹配到的位置。

用法：
    python auto_clicker.py

依赖：Pillow、numpy、opencv-python-headless（见 requirements.txt）。
"""
from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk

import numpy as np
from PIL import Image, ImageGrab, ImageTk

import core
import winapi
from core import ClickerConfig, Engine, EngineState, VERSION


# ---------------------------------------------------------------------------
# 目录 / 资源
# ---------------------------------------------------------------------------


def app_dir() -> Path:
    """可写目录：源码运行时是脚本目录，打包后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resource_dir() -> Path:
    """只读资源目录：打包后位于 PyInstaller 的临时解包目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) if meipass else Path(__file__).resolve().parent


def builtin_coin_template_paths() -> list[str]:
    """内置的盟约之币图标模板（assets/coin_templates 里，随 exe 一起打包）。

    同时包含旧 2560 宽窗口的 5 张模板，以及 2026-12-27 的 1920×1080 录屏
    新裁的 3 张动画状态模板；低分辨率下内置模板认不到时，用户可在界面
    「金币识别模板」截屏添加自己的模板覆盖内置列表。
    """
    try:
        folder = resource_dir() / "assets" / "coin_templates"
        return [str(p) for p in sorted(folder.glob("*.png")) if p.is_file()]
    except Exception:
        return []


def builtin_money_template_paths() -> list[str]:
    """内置资金数字 0~9 模板（assets/money_digits 里，随 exe 一起打包）。"""
    try:
        folder = resource_dir() / "assets" / "money_digits"
        files = [p for p in folder.glob("*.png") if p.is_file()]
        return [str(p) for p in sorted(files, key=lambda p: p.stem)]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# 配色 & 字体
# ---------------------------------------------------------------------------

BG = "#eef4fb"
CARD = "#ffffff"
CARD_ALT = "#f6f9fd"
BORDER = "#dbe4ef"
TEXT = "#122033"
MUTED = "#68788d"
ACCENT = "#2f6bff"
ACCENT_HOVER = "#1b54e0"
ACCENT_SOFT = "#e7efff"
GREEN = "#0a9161"
GREEN_SOFT = "#e3f7ef"
RED = "#c54141"
WARN = "#b46a0a"
NAVY = "#12314e"
NAVY_SOFT = "#1b466a"
NAVY_SUBTITLE = "#b8d5ee"
DOCK_BG = "#f8fbff"

# 字号倍率只影响文字，不影响截图识别/点击；小/标准/大/特大。
UI_FONT_OPTIONS = (("小", 0.90), ("标准", 1.00), ("大", 1.15), ("特大", 1.30))
UI_FONT_SPECS = (
    ("f_title", 24, "bold"),
    ("f_subtitle", 11, "normal"),
    ("f_section", 11, "bold"),
    ("f_body", 12, "normal"),
    ("f_body_bold", 12, "bold"),
    ("f_small", 10, "normal"),
    ("f_tiny", 9, "normal"),
    ("f_button", 12, "bold"),
    ("f_big_button", 14, "bold"),
    ("f_log", 10, "normal"),
    ("f_mono_value", 10, "bold"),
)


def _pick_font_family(root: tk.Misc) -> str:
    try:
        installed = set(tkfont.families(root))
    except Exception:
        installed = set()
    for name in ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "Segoe UI", "SimHei"):
        if name in installed:
            return name
    return "TkDefaultFont"


class SlimSlider(tk.Canvas):
    """一条细长的蓝色滑杆（tk.Scale 在高分屏下滑块容易和背景融为一体）。"""

    def __init__(self, parent, variable: tk.DoubleVar, command=None, *,
                 width: int = 200, height: int = 26, bg: str = CARD,
                 accent: str = ACCENT, trough: str = "#dbe7fa"):
        super().__init__(parent, width=width, height=height, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2", takefocus=0)
        self.variable = variable
        self.command = command
        self.accent = accent
        self.trough = trough
        self._h = height
        self._w_pref = width
        self._pressed = False
        self._trace = variable.trace_add("write", self._on_var_changed)
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda _e: self._redraw())
        self.after_idle(self._redraw)

    @property
    def disabled(self) -> bool:
        try:
            return str(self.cget("state")) == "disabled"
        except Exception:
            return False

    def _value(self) -> float:
        try:
            return max(0.0, min(1.0, float(self.variable.get())))
        except Exception:
            return 0.0

    def _on_var_changed(self, *_args) -> None:
        self._redraw()

    def _on_press(self, event) -> None:
        if self.disabled:
            return
        self._pressed = True
        self._set_from_x(event.x)

    def _on_drag(self, event) -> None:
        if self.disabled or not self._pressed:
            return
        self._set_from_x(event.x)

    def _on_release(self, _event) -> None:
        self._pressed = False

    def _set_from_x(self, x: int) -> None:
        w = max(self.winfo_width(), self._w_pref)
        r = self._h / 2.0
        usable = max(1.0, w - 2 * r)
        val = max(0.0, min(1.0, (x - r) / usable))
        val = round(val, 2)
        self.variable.set(val)
        self._redraw()
        if self.command:
            self.command(val)

    def _redraw(self) -> None:
        try:
            w = max(self.winfo_width(), self._w_pref)
            h = max(self.winfo_height(), self._h)
            self.delete("all")
            cy = h / 2.0
            r = min(h * 0.28, 9 * max(1.0, h / self._h))
            x0, x1 = r + 1, w - r - 1
            val = self._value()
            x = x0 + (x1 - x0) * val
            track_w = max(4, int(h * 0.24))
            self.create_line(x0, cy, x1, cy, width=track_w, fill=self.trough, capstyle="round")
            if x > x0 + 1:
                self.create_line(x0, cy, x, cy, width=track_w, fill=self.accent, capstyle="round")
            # 白色描边让滑块更立体
            self.create_oval(x - r - 1, cy - r - 1, x + r + 1, cy + r + 1,
                             fill="#ffffff", outline="#ffffff")
            self.create_oval(x - r, cy - r, x + r, cy + r, fill=self.accent, outline=self.accent)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 主应用
# ---------------------------------------------------------------------------


class AutoClickerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.base_dir = app_dir()
        self.config_file = self.base_dir / "config.json"
        self.templates_dir = self.base_dir / "templates"
        try:
            self.templates_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        # ---- 缩放 ----
        try:
            dpi = float(root.winfo_fpixels("1i"))
        except Exception:
            dpi = 96.0
        self.S = max(0.8, dpi / 96.0)
        self.font_family = _pick_font_family(root)
        self._ui_font_scale = 1.0
        self.ui_font_buttons: dict[float, tk.Button] = {}

        self.backend = winapi.WindowsBackend()
        self.engine: Optional[Engine] = None
        self._engine_generation = 0
        self.events: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self.template_paths: list[Path] = []
        self.template_enabled: list[bool] = []
        self.template_names: list[str] = []
        self.template_ocr_keywords: list[str] = []
        self.template_kind: list[str] = []
        self.template_bodies: list[str] = []
        self.template_auto_sell: list[bool] = []
        self.template_elite_sell: list[bool] = []
        self.template_use_coins: list[bool] = []
        self.template_min_funds: list[int] = []
        self.reward_exclude_paths: list[Path] = []
        self.reward_exclude_enabled: list[bool] = []
        self.reward_exclude_names: list[str] = []
        self.coin_custom_paths: list[Path] = []
        self._thumbnails: list[ImageTk.PhotoImage] = []
        self._template_cards: dict[int, dict] = {}
        self._reward_exclude_cards: dict[int, dict] = {}
        self._coin_template_cards: dict[int, dict] = {}
        self.template_summary_labels: dict[str, tk.Label] = {}
        self.template_empty_labels: dict[str, tk.Label] = {}
        self.template_summary_label: Optional[tk.Label] = None
        self.template_empty_label: Optional[tk.Label] = None
        self._sell_min_inliers = 8
        self._sell_after_buy_ms = 500
        self._sell_after_select_ms = 140
        self._sell_after_key_ms = 250
        self._coin_match_threshold = 0.70
        self._coin_drag_hold_ms = 120
        self._coin_drag_steps = 12
        self._coin_drag_step_ms = 20
        self._coin_after_drag_ms = 350
        self._coin_zoom_scale = 1.195
        self._coin_drop_offset_y = 90
        self._reward_match_threshold = 0.82
        self._reward_confirm_delay_ms = 800
        self._money_digit_threshold = 0.80
        self._capture_body_index: Optional[int] = None
        self._capture_kind: str = "operator"
        self._bench_calib_first: Optional[tuple[int, int]] = None
        self._coin_calib_first: Optional[tuple[int, int]] = None
        self._money_calib_first: Optional[tuple[int, int]] = None
        self._elevation_relaunching = False
        self._elevation_prompt_count = 0

        # ---- 状态 ----
        self._countdown_job: Optional[str] = None
        self._countdown: Optional[dict] = None
        self._log_history: list[str] = []
        self._hotkey_capture: Optional[str] = None
        self._capture_overlay: Optional[tk.Toplevel] = None
        self._capture_photo: Optional[ImageTk.PhotoImage] = None
        self._capture_shot: Optional[Image.Image] = None
        self._capture_origin = (0, 0)
        self._capture_start: Optional[tuple[int, int]] = None
        self._capture_rect_id: Optional[int] = None
        self._capture_size_id: Optional[int] = None
        self._closing = False
        self._tick_job: Optional[str] = None
        self._stop_requested = False
        self._config_widgets: list[tk.Misc] = []
        self._last_finished_state: Optional[EngineState] = None
        self._last_triggered_at = 0.0
        self._hotkey_monitor: Optional[winapi.HotkeyMonitor] = None

        self._make_vars()
        self._build_fonts()
        self._build_styles()
        self._build_ui()
        self._load_config()
        self._setup_hotkeys()
        self._setup_bindings()
        self._log("程序已启动")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._tick)
        if not os.environ.get("AUTO_CLICKER_SKIP_ELEVATION_CHECK"):
            self.root.after(220, self._check_elevation_on_startup)

    # ------------------------------------------------------------------
    # 缩放 & 字体
    # ------------------------------------------------------------------
    def px(self, value: float) -> int:
        return max(1, int(round(value * self.S)))

    def _build_fonts(self) -> None:
        fam = self.font_family
        for attr, size, weight in UI_FONT_SPECS:
            setattr(self, attr, tkfont.Font(
                root=self.root, family=fam,
                size=-self.px(size * self._ui_font_scale), weight=weight,
            ))

    def _set_ui_font_scale(self, scale: float, *, persist: bool = True) -> None:
        """调整整套界面字号并可选保存；不改图片模板尺度，也不改识别参数。"""
        try:
            val = max(0.80, min(1.40, float(scale)))
        except (TypeError, ValueError):
            return
        self._ui_font_scale = val
        for attr, size, _weight in UI_FONT_SPECS:
            getattr(self, attr).configure(size=-self.px(size * val))
        for option_scale, btn in getattr(self, "ui_font_buttons", {}).items():
            active = abs(option_scale - val) < 0.01
            try:
                btn.configure(
                    bg=ACCENT if active else "#eef4fb",
                    fg="#ffffff" if active else TEXT,
                    activebackground=ACCENT_HOVER if active else "#e0eaf8",
                    activeforeground="#ffffff" if active else TEXT,
                )
            except Exception:
                pass
        if hasattr(self, "scroll_canvas"):
            try:
                self._apply_initial_geometry()
                self.root.update_idletasks()
                self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox("all"))
                # 改字号后回到顶部，避免滚动位置按旧内容高度跑到半截。
                self.scroll_canvas.yview_moveto(0.0)
            except Exception:
                pass
        for summary in getattr(self, "template_summary_labels", {}).values():
            try:
                summary.configure(wraplength=self.px(270 * val))
            except Exception:
                pass
        if persist and not self._closing:
            name = next((n for n, v in UI_FONT_OPTIONS if abs(v - val) < 0.01), "自定义")
            self._log(f"界面字号已设为「{name}」（{round(val * 100)}%），自动保存。")
            self._save_config_silent()

    # ------------------------------------------------------------------
    # ttk 样式
    # ------------------------------------------------------------------
    def _build_styles(self) -> None:
        self.style = ttk.Style(self.root)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self.style.configure(
            "Template.Treeview",
            background=CARD_ALT,
            fieldbackground=CARD_ALT,
            foreground=TEXT,
            borderwidth=0,
            relief="flat",
            rowheight=self.px(46),
            font=self.f_body,
        )
        self.style.map(
            "Template.Treeview",
            background=[("selected", ACCENT_SOFT)],
            foreground=[("selected", TEXT)],
        )
        self.style.layout("Template.Treeview", [
            ("Template.Treeview.treearea", {"sticky": "nswe"}),
        ])
        self.style.configure(
            "Vertical.TScrollbar",
            gripcount=0,
            background="#cbd8e8",
            darkcolor="#cbd8e8",
            lightcolor="#cbd8e8",
            troughcolor=BG,
            bordercolor=BG,
            arrowcolor=MUTED,
            relief="flat",
            width=self.px(11),
        )

    # ------------------------------------------------------------------
    # tk 变量
    # ------------------------------------------------------------------
    def _make_vars(self) -> None:
        self.var_click_x = tk.StringVar(master=self.root, value="")
        self.var_click_y = tk.StringVar(master=self.root, value="")
        self.var_click_interval = tk.StringVar(master=self.root, value="150")
        self.var_threshold = tk.DoubleVar(master=self.root, value=0.85)
        self.var_detect_interval = tk.StringVar(master=self.root, value="80")
        self.var_after_trigger = tk.StringVar(master=self.root, value="301")
        self.var_hit_clicks = tk.StringVar(master=self.root, value="2")
        self.var_verify_click = tk.BooleanVar(master=self.root, value=True)
        self.var_verify_delay = tk.StringVar(master=self.root, value="250")
        self.var_offset_x = tk.StringVar(master=self.root, value="0")
        self.var_offset_y = tk.StringVar(master=self.root, value="0")
        self.var_target = tk.StringVar(master=self.root, value="明日方舟")
        self.var_region = tk.StringVar(master=self.root, value="")
        self.var_bench_region = tk.StringVar(master=self.root, value="")
        self.var_coin_region = tk.StringVar(master=self.root, value="")
        self.var_money_region = tk.StringVar(master=self.root, value="")
        self.var_sell_key = tk.StringVar(master=self.root, value="X")
        self.var_relative = tk.BooleanVar(master=self.root, value=True)
        self.var_foreground_only = tk.BooleanVar(master=self.root, value=True)
        self.var_corner_stop = tk.BooleanVar(master=self.root, value=True)
        self.var_single_trigger = tk.BooleanVar(master=self.root, value=True)
        self.var_stop_on_error = tk.BooleanVar(master=self.root, value=False)
        self.var_coin_sell_use_drag = tk.BooleanVar(master=self.root, value=False)
        self.var_reward_enabled = tk.BooleanVar(master=self.root, value=True)
        self.var_reward_auto_sell = tk.BooleanVar(master=self.root, value=False)
        self.var_hotkey_start = tk.StringVar(master=self.root, value="F8")
        self.var_hotkey_stop = tk.StringVar(master=self.root, value="F9")
        self.var_threshold_label = tk.StringVar(master=self.root, value="0.85")
        self.var_status = tk.StringVar(master=self.root, value="○ 未运行")
        self.var_tip = tk.StringVar(master=self.root, value="")
        self.var_advanced_open = tk.BooleanVar(master=self.root, value=False)
        self.var_hotkey_start_label = tk.StringVar(master=self.root, value="开始 · F8")
        self.var_hotkey_stop_label = tk.StringVar(master=self.root, value="停止 · F9")
        self.var_advanced_label = tk.StringVar(master=self.root, value="高级设置  ▶")

    # ------------------------------------------------------------------
    # 通用控件工厂
    # ------------------------------------------------------------------
    def _label(self, parent, text="", *, muted=False, small=False, bold=False, bg=CARD):
        return tk.Label(
            parent,
            text=text,
            bg=bg,
            fg=MUTED if muted else TEXT,
            font=self.f_small if small else (self.f_body_bold if bold else self.f_body),
            anchor="w",
            justify="left",
        )

    def _entry(self, parent, var: tk.StringVar, *, width=6, justify="center"):
        e = tk.Entry(
            parent,
            textvariable=var,
            width=width,
            justify=justify,
            font=self.f_body,
            relief="flat",
            bd=0,
            bg=CARD_ALT,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            disabledbackground="#eef2f7",
            disabledforeground="#93a1b4",
        )
        return e

    def _spinbox(self, parent, var: tk.StringVar, *, from_: int = 0, to: int = 999999,
                 width=6, increment=1):
        s = tk.Spinbox(
            parent,
            textvariable=var,
            from_=from_,
            to=to,
            increment=increment,
            width=width,
            justify="center",
            font=self.f_body,
            relief="flat",
            bd=0,
            bg=CARD_ALT,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            buttonbackground="#eaf1fa",
            disabledbackground="#eef2f7",
            disabledforeground="#93a1b4",
            repeatdelay=250,
            repeatinterval=25,
        )
        return s

    def _button(self, parent, text, command, *, kind="secondary", small=False,
                padx=10, pady=4, width=None) -> tk.Button:
        if kind == "primary":
            bg, fg, hover, active = ACCENT, "#ffffff", ACCENT_HOVER, "#1b4bd0"
        elif kind == "ghost":
            bg, fg, hover, active = CARD, TEXT, "#edf3fb", "#e2ecfa"
        else:
            bg, fg, hover, active = "#edf3fb", TEXT, "#e0eaf8", "#d4e2f7"
        b = tk.Button(
            parent,
            text=text,
            command=command,
            font=self.f_small if small else self.f_body_bold,
            relief="flat",
            bd=0,
            bg=bg,
            fg=fg,
            activebackground=active,
            activeforeground=fg,
            disabledforeground="#9cafc4",
            highlightthickness=0,
            padx=self.px(padx),
            pady=self.px(pady),
            cursor="hand2",
            takefocus=0,
            width=width,
        )

        def _enter(_e, b=b, color=hover):
            if str(b.cget("state")) != "disabled":
                b.configure(bg=color)

        def _leave(_e, b=b, color=bg):
            if str(b.cget("state")) != "disabled":
                b.configure(bg=color)

        b.bind("<Enter>", _enter)
        b.bind("<Leave>", _leave)
        return b

    def _checkbutton(self, parent, text, var, command=None, *, bg=CARD, wrap=None, small=True):
        cb = tk.Checkbutton(
            parent,
            text=text,
            variable=var,
            command=command,
            bg=bg,
            fg=TEXT,
            activebackground=bg,
            activeforeground=TEXT,
            selectcolor="#ffffff",
            disabledforeground="#9cafc4",
            font=self.f_small if small else self.f_body,
            anchor="w",
            justify="left",
            highlightthickness=0,
            bd=0,
            padx=0,
            cursor="hand2",
            takefocus=0,
        )
        if wrap:
            cb.configure(wraplength=self.px(wrap))
        return cb

    def _make_card(self, parent, title: str) -> tk.Frame:
        """创建一个白色带边框的“卡片”，返回里面用来放内容的 body。"""
        outer = tk.Frame(parent, bg=CARD, highlightthickness=1,
                         highlightbackground=BORDER, highlightcolor=BORDER)
        outer.pack(fill="x", padx=self.px(14), pady=(self.px(10), 0))
        tk.Label(outer, text=f"▍ {title}", bg=CARD, fg=ACCENT, font=self.f_section,
                 anchor="w").pack(fill="x", padx=self.px(14), pady=(self.px(9), self.px(2)))
        body = tk.Frame(outer, bg=CARD)
        body.pack(fill="x", padx=self.px(14), pady=(0, self.px(11)))
        return body

    def _register_config_widget(self, widget: tk.Misc) -> tk.Misc:
        self._config_widgets.append(widget)
        return widget

    # ------------------------------------------------------------------
    # 固定顶栏 / 底部操作条 / 一键回顶
    # ------------------------------------------------------------------
    def _build_topbar(self) -> None:
        px = self.px
        bar = tk.Frame(self.root, bg=NAVY)
        self.topbar = bar
        bar.pack(side="top", fill="x")
        inner = tk.Frame(bar, bg=NAVY)
        inner.pack(fill="x", padx=px(16), pady=(px(11), px(10)))
        icon_path = resource_dir() / "assets" / "icon.png"
        if icon_path.exists():
            try:
                self._brand_logo = ImageTk.PhotoImage(
                    Image.open(icon_path).resize((px(52), px(52)), Image.LANCZOS)
                )
                tk.Label(inner, image=self._brand_logo, bg=NAVY, bd=0).pack(side="left")
            except Exception:
                pass
        text = tk.Frame(inner, bg=NAVY)
        text.pack(side="left", fill="x", expand=True, padx=(px(10), 0))
        line = tk.Frame(text, bg=NAVY)
        line.pack(fill="x")
        tk.Label(line, text=core.APP_NAME, bg=NAVY, fg="#ffffff",
                 font=self.f_title, anchor="w").pack(side="left")
        tk.Label(line, text=f" {core.EDITION} v{core.VERSION} ", bg=ACCENT, fg="#ffffff",
                 font=self.f_small, padx=px(6), pady=px(2)).pack(
                     side="left", padx=(px(8), 0), pady=(px(3), 0)
                 )
        tk.Label(text, text="图像识别 · 自动买牌 / 卖牌 · 奖励选择",
                 bg=NAVY, fg=NAVY_SUBTITLE, font=self.f_subtitle,
                 anchor="w").pack(fill="x", pady=(px(1), 0))

    def _build_action_dock(self) -> None:
        """开始/停止/状态固定在窗口底部，不用滚到页面末尾才能操作。"""
        px = self.px
        dock = tk.Frame(self.root, bg=DOCK_BG, highlightthickness=1,
                        highlightbackground=BORDER, highlightcolor=BORDER)
        self.action_dock = dock
        dock.pack(side="bottom", fill="x")
        inner = tk.Frame(dock, bg=DOCK_BG)
        inner.pack(fill="x", padx=px(14), pady=(px(9), px(8)))
        action = tk.Frame(inner, bg=DOCK_BG)
        action.pack(fill="x")
        action.grid_columnconfigure(0, weight=1, uniform="act")
        action.grid_columnconfigure(1, weight=1, uniform="act")
        self.btn_start = tk.Button(
            action, text="▶  开始", command=self._start_clicking,
            bg=ACCENT, fg="#ffffff", activebackground=ACCENT_HOVER, activeforeground="#ffffff",
            disabledforeground="#d5e0f5", font=self.f_big_button,
            relief="flat", bd=0, highlightthickness=0, padx=px(10), pady=px(8),
            cursor="hand2", takefocus=0,
        )
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, px(5)))
        self.btn_stop = tk.Button(
            action, text="■  停止", command=lambda: self._stop_clicking("点击「停止」"),
            bg="#eaf1fb", fg=TEXT, activebackground="#dce8fa", activeforeground=TEXT,
            disabledforeground="#a9b8cb", font=self.f_big_button,
            relief="flat", bd=0, highlightthickness=0, padx=px(10), pady=px(8),
            cursor="hand2", takefocus=0, state="disabled",
        )
        self.btn_stop.grid(row=0, column=1, sticky="ew", padx=(px(5), 0))
        self._bind_hover(self.btn_start, ACCENT, ACCENT_HOVER)
        self._bind_hover(self.btn_stop, "#eaf1fb", "#dce8fa")

        status_row = tk.Frame(inner, bg=DOCK_BG)
        status_row.pack(fill="x", pady=(px(6), 0))
        self.lbl_status = tk.Label(
            status_row, textvariable=self.var_status, bg=DOCK_BG, fg=MUTED,
            font=self.f_body_bold, anchor="w",
        )
        self.lbl_status.pack(side="left", fill="x", expand=True)
        self.btn_scroll_top = self._button(
            status_row, "↑ 顶部", self._scroll_to_top, kind="ghost",
            small=True, padx=8, pady=2,
        )
        self.btn_scroll_top.pack(side="right")
        self.lbl_tip = tk.Label(
            inner, textvariable=self.var_tip, bg=DOCK_BG, fg=ACCENT,
            font=self.f_small, anchor="w", justify="left",
        )
        self.lbl_tip.pack(fill="x")

    def _scroll_to_top(self) -> None:
        try:
            self.scroll_canvas.yview_moveto(0.0)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 界面搭建
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        px = self.px
        root = self.root
        root.title(f"{core.APP_NAME} {core.EDITION} v{core.VERSION}")
        root.configure(bg=BG)

        # 顶部图标
        icon_path = resource_dir() / "assets" / "icon.png"
        if icon_path.exists():
            try:
                self._window_icon = ImageTk.PhotoImage(Image.open(icon_path).resize((px(48), px(48)), Image.LANCZOS))
                root.iconphoto(True, self._window_icon)
            except Exception:
                pass

        # 固定品牌顶栏 + 固定底部操作条；中间内容可以滚动。
        self._build_topbar()
        self._build_action_dock()

        # 可滚动的容器
        self.scroll_canvas = tk.Canvas(root, bg=BG, highlightthickness=0, bd=0)
        self.scrollbar = ttk.Scrollbar(root, orient="vertical", command=self.scroll_canvas.yview)
        self.scroll_canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.scroll_canvas.pack(side="left", fill="both", expand=True)
        self.content = tk.Frame(self.scroll_canvas, bg=BG)
        self._content_window = self.scroll_canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.content.bind("<Configure>", self._on_content_configure)
        self.scroll_canvas.bind("<Configure>", self._on_canvas_configure)

        # ---------------- 界面显示 / 字号 ----------------
        body = self._make_card(self.content, "界面显示")
        row = tk.Frame(body, bg=CARD)
        row.pack(fill="x")
        tk.Label(row, text="界面字号", bg=CARD, fg=TEXT,
                 font=self.f_body_bold).pack(side="left", padx=(0, px(8)))
        for option_label, option_scale in UI_FONT_OPTIONS:
            b = tk.Button(
                row, text=option_label, command=lambda s=option_scale: self._set_ui_font_scale(s),
                bg="#eef4fb", fg=TEXT, activebackground="#e0eaf8", activeforeground=TEXT,
                font=self.f_small, relief="flat", bd=0, highlightthickness=0,
                padx=px(11), pady=px(3), cursor="hand2", takefocus=0,
            )
            b.pack(side="left", padx=(0, px(5)))
            self.ui_font_buttons[option_scale] = b
        tk.Label(body, text="点一下立即生效并保存；只改文字大小，不影响识别、点击或截图。",
                 bg=CARD, fg=MUTED, font=self.f_small, anchor="w").pack(fill="x", pady=(px(5), 0))
        self.lbl_resolution_warning = tk.Label(
            body,
            text="【重要提醒｜模板名字必须写对】干员模板的“显示名”必须与游戏内正式干员名完全一致，"
                 "例如「诗怀雅」；不能写昵称、简写、同音字或错字。名字写错会导致识别不到，"
                 "或选中后OCR校验不通过而停止。装备模板同样必须写正式名称。"
                 "请勿随意重命名程序文件「卫戍自动倒转助手.exe」；要区分版本请解压到不同文件夹。\n"
                 "【MaaFW实验版】商店识别由 MaaOCR 按显示名匹配：模板截图不再用于卡面比较。"
                 "识别稳定性提醒：推荐分辨率 2560×1440，至少 1920×1080（UI缩放100%）。"
                 "分辨率越低，金币、资金数字和小文字越容易漏识；改过分辨率、窗口大小或界面缩放后，"
                 "请重新标定区域；买后自动用金币若认不到金币，"
                 "请到下方「金币识别模板」截屏添加当前分辨率下的金币模板。",
            bg=CARD, fg=WARN, font=self.f_small, anchor="w", justify="left",
            wraplength=px(440 * self._ui_font_scale),
        )
        self.lbl_resolution_warning.pack(fill="x", pady=(px(6), 0))

        # ---------------- 连点 ----------------
        body = self._make_card(self.content, "连点")
        body.grid_columnconfigure(1, weight=1)
        lbl = self._label(body, "连点位置")
        lbl.grid(row=0, column=0, sticky="w", pady=(0, px(7)))
        row = tk.Frame(body, bg=CARD)
        row.grid(row=0, column=1, columnspan=3, sticky="w", pady=(0, px(7)))
        e = self._entry(row, self.var_click_x, width=6)
        e.pack(side="left", ipady=px(3))
        self._register_config_widget(e)
        tk.Label(row, text=",", bg=CARD, fg=MUTED, font=self.f_body).pack(side="left", padx=px(4))
        e = self._entry(row, self.var_click_y, width=6)
        e.pack(side="left", ipady=px(3))
        self._register_config_widget(e)
        self.btn_pick_click = self._button(row, "拾取", self._pick_click_point, small=True, padx=9, pady=3)
        self.btn_pick_click.pack(side="left", padx=(px(9), 0))
        self._register_config_widget(self.btn_pick_click)

        lbl = self._label(body, "连点间隔")
        lbl.grid(row=1, column=0, sticky="w")
        row = tk.Frame(body, bg=CARD)
        row.grid(row=1, column=1, columnspan=3, sticky="w")
        sp = self._spinbox(row, self.var_click_interval, from_=10, to=60000, width=6)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text="毫秒", bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        # ---------------- 识别 ----------------
        body = self._make_card(self.content, "识别")
        body.grid_columnconfigure(1, weight=1)

        lbl = self._label(body, "名称识别（MaaOCR）")
        lbl.grid(row=0, column=0, sticky="nw", pady=(px(2), 0))
        sub = tk.Frame(body, bg=CARD)
        sub.grid(row=0, column=1, columnspan=3, sticky="ew", pady=(0, px(7)))
        sub.grid_columnconfigure(0, weight=1)

        # 两类识别完全分开显示、分别添加：干员模板走买牌/卖牌/奖励流程，
        # 装备模板只走普通买装备（勾了“自动使用”的再由装备流程拖给干员）。
        # 每类内部仍按方块卡片平铺（每行 3 张）：点卡片切换启用/停用。
        self.operator_template_list_frame = tk.Frame(
            sub, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER,
        )
        self.equipment_template_list_frame = tk.Frame(
            sub, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER,
        )
        self.reward_exclude_list_frame = tk.Frame(
            sub, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER,
        )
        self.coin_template_list_frame = tk.Frame(
            sub, bg=CARD_ALT, highlightthickness=1, highlightbackground=BORDER,
        )
        self.template_list_frame = self.operator_template_list_frame  # 兼容旧代码/旧探针
        self.template_group_hints: dict[str, tk.Label] = {}
        group_specs = [
            ("干员名称（MaaOCR）", "显示名必须写对：\n与游戏内正式名完全一致\n不能写昵称、简写、\n同音字或错字",
             "operator", self.operator_template_list_frame),
            ("装备名称（MaaOCR）", "自动买装备 · 显示名须为正式名",
             "equipment", self.equipment_template_list_frame),
        ]
        for group_i, (title, hint, kind, frame) in enumerate(group_specs):
            head = tk.Frame(sub, bg=CARD)
            head.grid(row=group_i * 2, column=0, sticky="ew",
                      pady=(px(10) if group_i else 0, px(2)))
            tk.Label(head, text=title, bg=CARD, fg=TEXT,
                     font=self.f_body_bold, anchor="w").pack(anchor="w")
            # 警示单独放下一行并限制换行宽度；和标题挤在同一行时，窄窗口会被裁掉。
            hint_label = tk.Label(
                head, text=hint, bg=CARD, fg=WARN if kind == "operator" else MUTED,
                font=self.f_small, anchor="w", justify="left", wraplength=px(260),
            )
            hint_label.pack(anchor="w", fill="x", pady=(px(1), 0))
            self.template_group_hints[kind] = hint_label
            frame.grid(row=group_i * 2 + 1, column=0, sticky="nsew")
            frame.grid_columnconfigure(0, weight=1)

            btn_col = tk.Frame(sub, bg=CARD)
            btn_col.grid(row=group_i * 2 + 1, column=1, sticky="n",
                         padx=(px(8), 0))
            b = self._button(btn_col, "添加...",
                             lambda k=kind: self._add_templates_via_dialog(k),
                             small=True, padx=10, pady=3)
            b.pack(fill="x", pady=(0, px(3)))
            self._register_config_widget(b)
            b = self._button(btn_col, "截屏添加",
                             lambda k=kind: self._capture_template(k),
                             small=True, padx=10, pady=3)
            b.pack(fill="x", pady=(0, px(3)))
            self._register_config_widget(b)

        # 精锐奖励排除名单：独立于买牌模板，领奖时只避开这里启用的干员。
        excl_head = tk.Frame(sub, bg=CARD)
        excl_head.grid(row=4, column=0, sticky="w", pady=(px(10), px(2)))
        tk.Label(excl_head, text="精锐奖励·排除干员", bg=CARD, fg=TEXT,
                 font=self.f_body_bold).pack(side="left")
        tk.Label(excl_head, text="领奖三选一时避开这些干员", bg=CARD, fg=MUTED,
                 font=self.f_small).pack(side="left", padx=(px(6), 0))
        self.reward_exclude_list_frame.grid(row=5, column=0, sticky="nsew")
        self.reward_exclude_list_frame.grid_columnconfigure(0, weight=1)
        excl_btns = tk.Frame(sub, bg=CARD)
        excl_btns.grid(row=5, column=1, sticky="n", padx=(px(8), 0))
        b = self._button(excl_btns, "添加...", self._add_reward_exclude_via_dialog,
                         small=True, padx=10, pady=3)
        b.pack(fill="x", pady=(0, px(3)))
        self._register_config_widget(b)
        b = self._button(excl_btns, "截屏添加",
                         lambda: self._capture_template("reward_exclude"),
                         small=True, padx=10, pady=3)
        b.pack(fill="x", pady=(0, px(3)))
        self._register_config_widget(b)

        # 金币模板（买后自动用金币）：没有自定义时用内置；添加自定义后只用自定义。
        coin_head = tk.Frame(sub, bg=CARD)
        coin_head.grid(row=6, column=0, sticky="w", pady=(px(10), px(2)))
        tk.Label(coin_head, text="金币识别模板", bg=CARD, fg=TEXT,
                 font=self.f_body_bold).pack(side="left")
        tk.Label(coin_head, text="买后自动用金币（盟约之币）", bg=CARD, fg=MUTED,
                 font=self.f_small).pack(side="left", padx=(px(6), 0))
        self.coin_template_list_frame.grid(row=7, column=0, sticky="nsew")
        self.coin_template_list_frame.grid_columnconfigure(0, weight=1)
        coin_btns = tk.Frame(sub, bg=CARD)
        coin_btns.grid(row=7, column=1, sticky="n", padx=(px(8), 0))
        b = self._button(coin_btns, "添加...", self._add_coin_templates_via_dialog,
                         small=True, padx=10, pady=3)
        b.pack(fill="x", pady=(0, px(3)))
        self._register_config_widget(b)
        b = self._button(coin_btns, "截屏添加",
                         lambda: self._capture_template("coin"),
                         small=True, padx=10, pady=3)
        b.pack(fill="x", pady=(0, px(3)))
        self._register_config_widget(b)
        self.btn_coin_builtin = self._button(coin_btns, "用内置",
                                             self._use_builtin_coin_templates,
                                             small=True, padx=10, pady=3)
        self.btn_coin_builtin.pack(fill="x", pady=(0, px(3)))
        self._register_config_widget(self.btn_coin_builtin)
        # 匹配阈值
        lbl = self._label(body, "奖励模板阈值")
        lbl.grid(row=1, column=0, sticky="w")
        row = tk.Frame(body, bg=CARD)
        row.grid(row=1, column=1, columnspan=3, sticky="ew")
        row.grid_columnconfigure(0, weight=1)
        self.threshold_scale = SlimSlider(
            row, self.var_threshold, self._on_threshold_changed,
            width=px(200), height=px(26), bg=CARD,
        )
        self.threshold_scale.grid(row=0, column=0, sticky="ew", padx=(0, px(8)))
        self._register_config_widget(self.threshold_scale)
        self.lbl_threshold = tk.Label(row, textvariable=self.var_threshold_label, bg=CARD,
                                       fg=TEXT, font=self.f_mono_value, width=5, anchor="w")
        self.lbl_threshold.grid(row=0, column=1, sticky="e")

        # 识别间隔
        lbl = self._label(body, "识别间隔")
        lbl.grid(row=2, column=0, sticky="w", pady=(px(3), 0))
        row = tk.Frame(body, bg=CARD)
        row.grid(row=2, column=1, columnspan=3, sticky="w", pady=(px(3), 0))
        sp = self._spinbox(row, self.var_detect_interval, from_=10, to=60000, width=6)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text="毫秒", bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        # 触发后等待
        lbl = self._label(body, "触发后等待")
        lbl.grid(row=3, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(body, bg=CARD)
        row.grid(row=3, column=1, columnspan=3, sticky="w", pady=(px(6), 0))
        sp = self._spinbox(row, self.var_after_trigger, from_=0, to=60000, width=6)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text="毫秒", bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        # 触发偏移
        lbl = self._label(body, "触发偏移")
        lbl.grid(row=4, column=0, sticky="w", pady=(px(7), 0))
        row = tk.Frame(body, bg=CARD)
        row.grid(row=4, column=1, columnspan=3, sticky="w", pady=(px(7), 0))
        sp = self._spinbox(row, self.var_offset_x, from_=-9999, to=9999, width=5)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text=",", bg=CARD, fg=MUTED, font=self.f_body).pack(side="left", padx=px(4))
        sp = self._spinbox(row, self.var_offset_y, from_=-9999, to=9999, width=5)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text="像素", bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        # 高级设置开关
        self.advanced_toggle = tk.Button(
            body, textvariable=self.var_advanced_label, command=self._toggle_advanced,
            bg=CARD, fg=TEXT, activebackground=CARD, activeforeground=TEXT,
            font=self.f_small, relief="flat", bd=0, highlightthickness=0,
            padx=0, pady=0, cursor="hand2", takefocus=0, anchor="w",
        )
        self.advanced_toggle.grid(row=5, column=0, columnspan=4, sticky="w", pady=(px(8), px(4)))

        # 高级设置内容
        self.advanced_frame = tk.Frame(body, bg=CARD)
        self.advanced_frame.grid(row=6, column=0, columnspan=4, sticky="ew")
        self.advanced_frame.grid_columnconfigure(1, weight=1)

        r = 0
        lbl = self._label(self.advanced_frame, "目标窗口")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(3), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="ew", pady=(px(3), 0))
        row.grid_columnconfigure(0, weight=1)
        e = self._entry(row, self.var_target, width=16, justify="left")
        e.grid(row=0, column=0, sticky="ew", ipady=px(3))
        self._register_config_widget(e)
        self.btn_choose_window = self._button(row, "选择 ▼", self._show_window_menu, small=True, padx=8, pady=3)
        self.btn_choose_window.grid(row=0, column=1, padx=(px(6), 0))
        self._register_config_widget(self.btn_choose_window)

        r = 1
        lbl = self._label(self.advanced_frame, "检测区域")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="ew", pady=(px(6), 0))
        row.grid_columnconfigure(0, weight=1)
        e = self._entry(row, self.var_region, width=19, justify="left")
        e.grid(row=0, column=0, sticky="ew", ipady=px(3))
        self._register_config_widget(e)
        self.btn_calibrate = self._button(row, "标定", self._calibrate_region, small=True, padx=9, pady=3)
        self.btn_calibrate.grid(row=0, column=1, padx=(px(5), 0))
        self._register_config_widget(self.btn_calibrate)
        self.btn_preview_region = self._button(row, "预览", self._preview_detection_region, small=True, padx=9, pady=3)
        self.btn_preview_region.grid(row=0, column=2, padx=(px(4), 0))
        self._register_config_widget(self.btn_preview_region)
        self.btn_clear_region = self._button(row, "清除", self._clear_region, small=True, padx=9, pady=3)
        self.btn_clear_region.grid(row=0, column=3, padx=(px(4), 0))
        self._register_config_widget(self.btn_clear_region)

        r = 2
        lbl = self._label(self.advanced_frame, "备战区区域")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="ew", pady=(px(6), 0))
        row.grid_columnconfigure(0, weight=1)
        e = self._entry(row, self.var_bench_region, width=19, justify="left")
        e.grid(row=0, column=0, sticky="ew", ipady=px(3))
        self._register_config_widget(e)
        self.btn_calibrate_bench = self._button(row, "标定", self._calibrate_bench_region, small=True, padx=9, pady=3)
        self.btn_calibrate_bench.grid(row=0, column=1, padx=(px(5), 0))
        self._register_config_widget(self.btn_calibrate_bench)
        self.btn_preview_bench = self._button(row, "预览", self._preview_bench_region, small=True, padx=9, pady=3)
        self.btn_preview_bench.grid(row=0, column=2, padx=(px(4), 0))
        self._register_config_widget(self.btn_preview_bench)
        self.btn_clear_bench = self._button(row, "清除", self._clear_bench_region, small=True, padx=9, pady=3)
        self.btn_clear_bench.grid(row=0, column=3, padx=(px(4), 0))
        self._register_config_widget(self.btn_clear_bench)

        r = 3
        lbl = self._label(self.advanced_frame, "出售键")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="w", pady=(px(6), 0))
        e = self._entry(row, self.var_sell_key, width=3)
        e.pack(side="left", ipady=px(2))
        self._register_config_widget(e)
        tk.Label(row, text="（单个字母/数字，默认 X；买后立即卖时按它）",
                 bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        r = 4
        lbl = self._label(self.advanced_frame, "装备槽区域")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="ew", pady=(px(6), 0))
        row.grid_columnconfigure(0, weight=1)
        e = self._entry(row, self.var_coin_region, width=19, justify="left")
        e.grid(row=0, column=0, sticky="ew", ipady=px(3))
        self._register_config_widget(e)
        self.btn_calibrate_coin = self._button(row, "标定", self._calibrate_coin_region, small=True, padx=9, pady=3)
        self.btn_calibrate_coin.grid(row=0, column=1, padx=(px(5), 0))
        self._register_config_widget(self.btn_calibrate_coin)
        self.btn_preview_coin = self._button(row, "预览", self._preview_coin_region, small=True, padx=9, pady=3)
        self.btn_preview_coin.grid(row=0, column=2, padx=(px(4), 0))
        self._register_config_widget(self.btn_preview_coin)
        self.btn_clear_coin = self._button(row, "清除", self._clear_coin_region, small=True, padx=9, pady=3)
        self.btn_clear_coin.grid(row=0, column=3, padx=(px(4), 0))
        self._register_config_widget(self.btn_clear_coin)

        r = 5
        lbl = self._label(self.advanced_frame, "命中后点击")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="w", pady=(px(6), 0))
        sp = self._spinbox(row, self.var_hit_clicks, from_=1, to=10, width=4)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text="次（买干员用 2：选中 + 确认购买；两次间隔 = 连点间隔）",
                 bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        r = 6
        self.chk_verify = self._checkbutton(
            self.advanced_frame, "命中前复核：点击前先等画面稳定，确认还是同一张牌（推荐，防刷新瞬间点错）",
            self.var_verify_click,
        )
        self.chk_verify.grid(row=r, column=0, columnspan=4, sticky="w", pady=(px(6), 0))
        self._register_config_widget(self.chk_verify)

        r = 7
        lbl = self._label(self.advanced_frame, "复核等待")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(3), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="w", pady=(px(3), 0))
        sp = self._spinbox(row, self.var_verify_delay, from_=0, to=5000, width=5)
        sp.pack(side="left", ipady=px(2))
        self._register_config_widget(sp)
        tk.Label(row, text="毫秒（让刷新后的画面稳定，再截图复核；复核不过就不点）",
                 bg=CARD, fg=MUTED, font=self.f_small).pack(side="left", padx=(px(6), 0))

        self.chk_relative = self._checkbutton(
            self.advanced_frame, "坐标相对目标窗口（窗口移动后仍可识别点击）",
            self.var_relative, self._on_toggle_relative,
        )
        self.chk_relative.grid(row=8, column=0, columnspan=4, sticky="w", pady=(px(6), 0))
        self._register_config_widget(self.chk_relative)
        hint = tk.Label(self.advanced_frame, text="相对坐标以目标窗口客户区左上角为原点（不含标题栏）",
                        bg=CARD, fg=MUTED, font=self.f_tiny, anchor="w", justify="left")
        hint.grid(row=9, column=0, columnspan=4, sticky="w", pady=(0, px(4)))

        self.chk_foreground = self._checkbutton(
            self.advanced_frame, "仅当目标窗口在前台时点击（推荐，防止误点其他窗口）",
            self.var_foreground_only,
        )
        self.chk_foreground.grid(row=10, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_foreground)
        self.chk_corner = self._checkbutton(
            self.advanced_frame, "鼠标移到屏幕左上角时紧急停止",
            self.var_corner_stop,
        )
        self.chk_corner.grid(row=11, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_corner)
        self.chk_single = self._checkbutton(
            self.advanced_frame, "每次出现只触发一次（匹配分数回落后才再次允许）",
            self.var_single_trigger,
        )
        self.chk_single.grid(row=12, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_single)
        self.chk_stop_on_error = self._checkbutton(
            self.advanced_frame, "买后处理出错时停止（取消勾选：记录错误并继续刷新）",
            self.var_stop_on_error,
        )
        self.chk_stop_on_error.grid(row=13, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_stop_on_error)
        self.chk_coin_sell_use_drag = self._checkbutton(
            self.advanced_frame,
            "用完金币后拖到右下角出售（不勾选：按 X，更稳；只影响用金币的模板）",
            self.var_coin_sell_use_drag,
        )
        self.chk_coin_sell_use_drag.grid(row=14, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_coin_sell_use_drag)
        self.chk_reward_enabled = self._checkbutton(
            self.advanced_frame,
            "自动处理精锐晋升奖励（有启用目标优先选，否则选最左；点两下确认）",
            self.var_reward_enabled,
        )
        self.chk_reward_enabled.grid(row=15, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_reward_enabled)
        self.chk_reward_auto_sell = self._checkbutton(
            self.advanced_frame,
            "自动卖出奖励干员（实验，详情名复核领奖名字；可与精锐后再卖同时开启）",
            self.var_reward_auto_sell,
        )
        self.chk_reward_auto_sell.grid(row=16, column=0, columnspan=4, sticky="w")
        self._register_config_widget(self.chk_reward_auto_sell)

        r = 17
        lbl = self._label(self.advanced_frame, "资金数字区域")
        lbl.grid(row=r, column=0, sticky="w", pady=(px(6), 0))
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=1, columnspan=3, sticky="ew", pady=(px(6), 0))
        row.grid_columnconfigure(0, weight=1)
        e = self._entry(row, self.var_money_region, width=19, justify="left")
        e.grid(row=0, column=0, sticky="ew", ipady=px(3))
        self._register_config_widget(e)
        self.btn_calibrate_money = self._button(
            row, "标定", self._calibrate_money_region, small=True, padx=9, pady=3)
        self.btn_calibrate_money.grid(row=0, column=1, padx=(px(5), 0))
        self._register_config_widget(self.btn_calibrate_money)
        self.btn_preview_money = self._button(
            row, "预览", self._preview_money_region, small=True, padx=9, pady=3)
        self.btn_preview_money.grid(row=0, column=2, padx=(px(4), 0))
        self._register_config_widget(self.btn_preview_money)
        self.btn_clear_money = self._button(
            row, "清除", self._clear_money_region, small=True, padx=9, pady=3)
        self.btn_clear_money.grid(row=0, column=3, padx=(px(4), 0))
        self._register_config_widget(self.btn_clear_money)

        r = 18
        row = tk.Frame(self.advanced_frame, bg=CARD)
        row.grid(row=r, column=0, columnspan=4, sticky="w", pady=(px(3), 0))
        self.btn_test_money = self._button(
            row, "测试读资金", self._test_money_reading, small=True, padx=8, pady=3)
        self.btn_test_money.pack(side="left")
        self._register_config_widget(self.btn_test_money)
        tk.Label(
            row, text="只框住右下角金字数字（如 47），不要框左边金色菱形图标和边框",
            bg=CARD, fg=MUTED, font=self.f_small,
        ).pack(side="left", padx=(px(6), 0))

        r = 19
        self.lbl_money_ocr_mode = tk.Label(
            self.advanced_frame,
            text="【MaaFW 实验版】资金数字由 MaaFramework OCR 直接读取（不再使用旧金色数字模板）。只读截图、不发送鼠标键盘；准确率仍在实测，不要无人值守。",
            bg=CARD, fg=ACCENT, font=self.f_small, anchor="w", justify="left",
            wraplength=px(440 * self._ui_font_scale),
        )
        self.lbl_money_ocr_mode.grid(row=r, column=0, columnspan=4, sticky="w", pady=(px(4), px(4)))

        # ---------------- 全局热键 ----------------
        body = self._make_card(self.content, "全局热键")
        row = tk.Frame(body, bg=CARD)
        row.pack(fill="x")
        row.grid_columnconfigure(0, weight=1, uniform="hk")
        row.grid_columnconfigure(1, weight=1, uniform="hk")
        self.btn_hotkey_start = tk.Button(
            row, textvariable=self.var_hotkey_start_label, command=lambda: self._begin_hotkey_capture("start"),
            bg="#eef4fc", fg=TEXT, activebackground="#e0eaf8", font=self.f_body_bold,
            relief="flat", bd=0, highlightthickness=0, padx=px(8), pady=px(8),
            cursor="hand2", takefocus=0,
        )
        self.btn_hotkey_start.grid(row=0, column=0, sticky="ew", padx=(0, px(5)))
        self.btn_hotkey_stop = tk.Button(
            row, textvariable=self.var_hotkey_stop_label, command=lambda: self._begin_hotkey_capture("stop"),
            bg="#eef4fc", fg=TEXT, activebackground="#e0eaf8", font=self.f_body_bold,
            relief="flat", bd=0, highlightthickness=0, padx=px(8), pady=px(8),
            cursor="hand2", takefocus=0,
        )
        self.btn_hotkey_stop.grid(row=0, column=1, sticky="ew", padx=(px(5), 0))
        self._register_config_widget(self.btn_hotkey_start)
        self._register_config_widget(self.btn_hotkey_stop)
        tk.Label(body, text="点击按键框后按下新键（支持组合键）；Esc 取消",
                 bg=CARD, fg=MUTED, font=self.f_tiny, anchor="w").pack(fill="x", pady=(px(5), 0))

        # ---------------- 日志 ----------------
        log_wrap = tk.Frame(self.content, bg=BG)
        log_wrap.pack(fill="both", expand=True, padx=px(14), pady=(px(6), px(14)))
        log_head = tk.Frame(log_wrap, bg=BG)
        log_head.pack(fill="x", padx=px(4), pady=(0, px(3)))
        tk.Label(log_head, text="运行日志", bg=BG, fg=MUTED, font=self.f_section,
                 anchor="w").pack(side="left")
        self.btn_export_log = self._button(
            log_head, "导出日志", self._export_log, kind="ghost", small=True,
            padx=8, pady=2,
        )
        self.btn_export_log.pack(side="right")
        text_wrap = tk.Frame(log_wrap, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        text_wrap.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            text_wrap, height=7, wrap="word", bg=CARD, fg=TEXT, relief="flat", bd=0,
            font=self.f_log, padx=px(8), pady=px(6), insertbackground=TEXT,
            highlightthickness=0, selectbackground=ACCENT_SOFT, selectforeground=TEXT,
        )
        self.log_scroll = ttk.Scrollbar(text_wrap, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=self.log_scroll.set)
        self.log_scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.configure(state="disabled")
        self.log_text.bind("<Button-1>", lambda _e: "break")
        self.log_text.bind("<Key>", lambda _e: "break")

        # 默认收起高级设置，常用项和开始/停止一眼可见；点“高级设置”随时展开。
        if not self.var_advanced_open.get():
            self.advanced_frame.grid_remove()

        # 宽度 / 高度
        self._apply_initial_geometry()

    def _bind_hover(self, button: tk.Button, normal: str, hover: str) -> None:
        def enter(_e):
            if str(button.cget("state")) != "disabled":
                button.configure(bg=hover)
        def leave(_e):
            if str(button.cget("state")) != "disabled":
                button.configure(bg=normal)
        button.bind("<Enter>", enter)
        button.bind("<Leave>", leave)

    def _apply_initial_geometry(self) -> None:
        root = self.root
        root.update_idletasks()
        # 标准字号下比旧窗口略宽，标题和常用操作不必挤在一起；字号越大窗口略加宽。
        width = self.px(int(round(540 + max(0.0, self._ui_font_scale - 1.0) * 240)))
        content_h = self.content.winfo_reqheight()
        chrome_h = self.topbar.winfo_reqheight() + self.action_dock.winfo_reqheight()
        max_h = max(self.px(420), root.winfo_screenheight() - self.px(80))
        height = min(content_h + chrome_h + self.px(6), max_h)
        root.geometry(f"{width}x{height}+{(root.winfo_screenwidth() - width) // 2}+"
                      f"{max(0, (root.winfo_screenheight() - height) // 2 - self.px(20))}")
        root.minsize(self.px(450), min(self.px(360), height))
        root.maxsize(root.winfo_screenwidth(), root.winfo_screenheight())

    def _on_content_configure(self, _event=None) -> None:
        try:
            self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox("all"))
        except Exception:
            pass

    def _on_canvas_configure(self, event) -> None:
        try:
            self.scroll_canvas.itemconfigure(self._content_window, width=event.width)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 高级设置折叠 / 阈值显示
    # ------------------------------------------------------------------
    def _toggle_advanced(self) -> None:
        if self.var_advanced_open.get():
            self.advanced_frame.grid_remove()
            self.var_advanced_open.set(False)
            self.var_advanced_label.set("高级设置  ▶")
        else:
            self.advanced_frame.grid()
            self.var_advanced_open.set(True)
            self.var_advanced_label.set("高级设置  ▼")
        self.root.after(30, self._on_content_configure)

    def _on_threshold_changed(self, value=None) -> None:
        try:
            v = float(value) if value is not None else float(self.var_threshold.get())
            self.var_threshold_label.set(f"{v:.2f}")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 配置：从界面读取 / 写回 / 保存
    # ------------------------------------------------------------------
    def _parse_optional_int(self, text: str, name: str) -> Optional[int]:
        text = (text or "").strip()
        if text == "":
            return None
        try:
            return int(text)
        except ValueError:
            raise ValueError(f"「{name}」必须是整数，现在是：{text!r}")

    def _parse_required_int(self, text: str, name: str) -> int:
        v = self._parse_optional_int(text, name)
        if v is None:
            raise ValueError(f"「{name}」不能为空。")
        return v

    def _read_config_from_ui(self) -> ClickerConfig:
        cfg = ClickerConfig()
        cfg.click_x = self._parse_optional_int(self.var_click_x.get(), "连点位置 X")
        cfg.click_y = self._parse_optional_int(self.var_click_y.get(), "连点位置 Y")
        cfg.click_interval_ms = self._parse_required_int(self.var_click_interval.get(), "连点间隔")
        cfg.ui_font_scale = float(self._ui_font_scale)
        cfg.threshold = float(self.var_threshold.get())
        cfg.detect_interval_ms = self._parse_required_int(self.var_detect_interval.get(), "识别间隔")
        cfg.after_trigger_ms = self._parse_required_int(self.var_after_trigger.get(), "触发后等待")
        cfg.hit_clicks = self._parse_required_int(self.var_hit_clicks.get(), "命中后点击次数")
        cfg.verify_click = bool(self.var_verify_click.get())
        cfg.verify_delay_ms = self._parse_required_int(self.var_verify_delay.get(), "复核等待")
        cfg.offset_x = self._parse_required_int(self.var_offset_x.get(), "触发偏移 X")
        cfg.offset_y = self._parse_required_int(self.var_offset_y.get(), "触发偏移 Y")
        cfg.templates = [str(p) for p in self.template_paths]
        cfg.template_enabled = [
            bool(self.template_enabled[i]) if i < len(self.template_enabled) else True
            for i in range(len(self.template_paths))
        ]
        cfg.template_names = [
            str(self.template_names[i]) if i < len(self.template_names) else ""
            for i in range(len(self.template_paths))
        ]
        cfg.template_ocr_keywords = [
            str(self.template_ocr_keywords[i]) if i < len(self.template_ocr_keywords) else ""
            for i in range(len(self.template_paths))
        ]
        cfg.template_kind = [
            self._template_kind_at(i) for i in range(len(self.template_paths))
        ]
        cfg.template_bodies = [
            str(self.template_bodies[i]) if i < len(self.template_bodies) else ""
            for i in range(len(self.template_paths))
        ]
        cfg.template_auto_sell = [
            bool(self.template_auto_sell[i]) if i < len(self.template_auto_sell) else False
            for i in range(len(self.template_paths))
        ]
        cfg.template_elite_sell = [
            bool(self.template_elite_sell[i]) if i < len(self.template_elite_sell) else False
            for i in range(len(self.template_paths))
        ]
        cfg.template_use_coins = [
            bool(self.template_use_coins[i]) if i < len(self.template_use_coins) else False
            for i in range(len(self.template_paths))
        ]
        cfg.template_min_funds = [
            max(0, int(self.template_min_funds[i])) if i < len(self.template_min_funds) else 0
            for i in range(len(self.template_paths))
        ]
        cfg.reward_exclude_templates = [str(p) for p in self.reward_exclude_paths]
        cfg.reward_exclude_enabled = [
            self._is_reward_exclude_enabled(i) for i in range(len(self.reward_exclude_paths))
        ]
        cfg.reward_exclude_names = [
            str(self.reward_exclude_names[i]) if i < len(self.reward_exclude_names) else ""
            for i in range(len(self.reward_exclude_paths))
        ]
        region_text = self.var_region.get().strip()
        if region_text:
            l, t, w, h = core.parse_region_text(region_text)
            cfg.region_left, cfg.region_top, cfg.region_width, cfg.region_height = l, t, w, h
        bench_text = self.var_bench_region.get().strip()
        if bench_text:
            l, t, w, h = core.parse_region_text(bench_text)
            cfg.bench_region_left, cfg.bench_region_top = l, t
            cfg.bench_region_width, cfg.bench_region_height = w, h
        coin_text = self.var_coin_region.get().strip()
        if coin_text:
            l, t, w, h = core.parse_region_text(coin_text)
            cfg.coin_region_left, cfg.coin_region_top = l, t
            cfg.coin_region_width, cfg.coin_region_height = w, h
        money_text = self.var_money_region.get().strip()
        if money_text:
            l, t, w, h = core.parse_region_text(money_text)
            cfg.money_region_left, cfg.money_region_top = l, t
            cfg.money_region_width, cfg.money_region_height = w, h
        # 原生核心只吃一份生效模板：自定义非空就只用自定义，否则使用内置。
        cfg.coin_templates = (
            [str(p) for p in self.coin_custom_paths]
            if self.coin_custom_paths else builtin_coin_template_paths()
        )
        cfg.money_templates = builtin_money_template_paths()
        cfg.money_digit_threshold = float(self._money_digit_threshold)
        cfg.coin_match_threshold = float(self._coin_match_threshold)
        cfg.coin_drag_hold_ms = int(self._coin_drag_hold_ms)
        cfg.coin_drag_steps = int(self._coin_drag_steps)
        cfg.coin_drag_step_ms = int(self._coin_drag_step_ms)
        cfg.coin_after_drag_ms = int(self._coin_after_drag_ms)
        cfg.coin_zoom_scale = float(self._coin_zoom_scale)
        cfg.coin_drop_offset_y = int(self._coin_drop_offset_y)
        cfg.sell_key = self.var_sell_key.get().strip().upper() or "X"
        cfg.sell_min_inliers = int(self._sell_min_inliers)
        cfg.sell_after_buy_ms = int(self._sell_after_buy_ms)
        cfg.sell_after_select_ms = int(self._sell_after_select_ms)
        cfg.sell_after_key_ms = int(self._sell_after_key_ms)
        cfg.coin_sell_use_drag = bool(self.var_coin_sell_use_drag.get())
        cfg.relative_to_window = bool(self.var_relative.get())
        cfg.target_window = self.var_target.get().strip()
        cfg.hotkey_start = self.var_hotkey_start.get().strip()
        cfg.hotkey_stop = self.var_hotkey_stop.get().strip()
        cfg.foreground_only = bool(self.var_foreground_only.get())
        cfg.corner_stop = bool(self.var_corner_stop.get())
        cfg.single_trigger = bool(self.var_single_trigger.get())
        cfg.stop_on_error = bool(self.var_stop_on_error.get())
        cfg.reward_enabled = bool(self.var_reward_enabled.get())
        cfg.reward_auto_sell = bool(self.var_reward_auto_sell.get())
        cfg.reward_match_threshold = float(self._reward_match_threshold)
        cfg.reward_confirm_delay_ms = int(self._reward_confirm_delay_ms)
        return cfg

    def _relative_template_path(self, p: Path) -> str:
        try:
            return os.path.relpath(str(p), str(self.base_dir))
        except ValueError:
            return str(p)

    def _save_config_silent(self) -> bool:
        """把当前界面（即使不完整）写回 config.json；失败不弹窗。"""
        try:
            cfg = self._read_config_from_ui()
        except Exception:
            return False
        cfg.templates = [self._relative_template_path(p) for p in self.template_paths]
        cfg.template_bodies = [
            self._relative_template_path(Path(p)) if str(p).strip() else ""
            for p in self.template_bodies
        ]
        cfg.reward_exclude_templates = [
            self._relative_template_path(p) for p in self.reward_exclude_paths
        ]
        # 只持久化用户自定义金币模板；空列表代表下次启动仍用内置。
        cfg.coin_templates = [self._relative_template_path(p) for p in self.coin_custom_paths]
        # 内置资金数字模板同理，不写进 config.json。
        cfg.money_templates = []
        try:
            core.save_config_file(self.config_file, cfg)
            return True
        except Exception:
            return False

    def _load_config(self) -> None:
        cfg = core.load_config_file(self.config_file)
        self.var_click_x.set("" if cfg.click_x is None else str(cfg.click_x))
        self.var_click_y.set("" if cfg.click_y is None else str(cfg.click_y))
        self.var_click_interval.set(str(cfg.click_interval_ms))
        self.var_threshold.set(cfg.threshold)
        self.var_threshold_label.set(f"{cfg.threshold:.2f}")
        self.var_detect_interval.set(str(cfg.detect_interval_ms))
        self.var_after_trigger.set(str(cfg.after_trigger_ms))
        self.var_hit_clicks.set(str(cfg.hit_clicks))
        self.var_verify_click.set(bool(cfg.verify_click))
        self.var_verify_delay.set(str(cfg.verify_delay_ms))
        self.var_offset_x.set(str(cfg.offset_x))
        self.var_offset_y.set(str(cfg.offset_y))
        if None not in (cfg.region_left, cfg.region_top, cfg.region_width, cfg.region_height):
            self.var_region.set(core.format_region_text(cfg.region_left, cfg.region_top,
                                                        cfg.region_width, cfg.region_height))
        else:
            self.var_region.set("")
        if None not in (cfg.bench_region_left, cfg.bench_region_top,
                        cfg.bench_region_width, cfg.bench_region_height):
            self.var_bench_region.set(core.format_region_text(
                cfg.bench_region_left, cfg.bench_region_top,
                cfg.bench_region_width, cfg.bench_region_height,
            ))
        else:
            self.var_bench_region.set("")
        if None not in (cfg.coin_region_left, cfg.coin_region_top,
                        cfg.coin_region_width, cfg.coin_region_height):
            self.var_coin_region.set(core.format_region_text(
                cfg.coin_region_left, cfg.coin_region_top,
                cfg.coin_region_width, cfg.coin_region_height,
            ))
        else:
            self.var_coin_region.set("")
        if None not in (cfg.money_region_left, cfg.money_region_top,
                        cfg.money_region_width, cfg.money_region_height):
            self.var_money_region.set(core.format_region_text(
                cfg.money_region_left, cfg.money_region_top,
                cfg.money_region_width, cfg.money_region_height,
            ))
        else:
            self.var_money_region.set("")
        self.var_sell_key.set(str(cfg.sell_key or "X").upper())
        self._sell_min_inliers = int(cfg.sell_min_inliers)
        self._sell_after_buy_ms = int(cfg.sell_after_buy_ms)
        self._sell_after_select_ms = int(cfg.sell_after_select_ms)
        self._sell_after_key_ms = int(cfg.sell_after_key_ms)
        self.var_coin_sell_use_drag.set(bool(cfg.coin_sell_use_drag))
        self._coin_match_threshold = float(cfg.coin_match_threshold)
        self._coin_drag_hold_ms = int(cfg.coin_drag_hold_ms)
        self._coin_drag_steps = int(cfg.coin_drag_steps)
        self._coin_drag_step_ms = int(cfg.coin_drag_step_ms)
        self._coin_after_drag_ms = int(cfg.coin_after_drag_ms)
        self._coin_zoom_scale = float(cfg.coin_zoom_scale)
        self._coin_drop_offset_y = int(cfg.coin_drop_offset_y)
        self.var_relative.set(bool(cfg.relative_to_window))
        self.var_target.set(cfg.target_window or "明日方舟")
        self.var_hotkey_start.set(cfg.hotkey_start or "F8")
        self.var_hotkey_stop.set(cfg.hotkey_stop or "F9")
        self.var_foreground_only.set(bool(cfg.foreground_only))
        self.var_corner_stop.set(bool(cfg.corner_stop))
        self.var_single_trigger.set(bool(cfg.single_trigger))
        self.var_stop_on_error.set(bool(cfg.stop_on_error))
        self.var_reward_enabled.set(bool(cfg.reward_enabled))
        self.var_reward_auto_sell.set(bool(cfg.reward_auto_sell))
        self._reward_match_threshold = float(cfg.reward_match_threshold)
        self._reward_confirm_delay_ms = int(cfg.reward_confirm_delay_ms)
        self._money_digit_threshold = float(cfg.money_digit_threshold)

        self.template_paths = []
        self.template_enabled = []
        self.template_names = []
        self.template_ocr_keywords = []
        self.template_kind = []
        self.template_bodies = []
        self.template_auto_sell = []
        self.template_elite_sell = []
        self.template_use_coins = []
        self.template_min_funds = []
        for item in cfg.templates:
            p = Path(item)
            if not p.is_absolute():
                p = (self.base_dir / p).resolve()
            else:
                p = p.resolve()
            self.template_paths.append(p)
            i = len(self.template_paths) - 1
            self.template_enabled.append(
                bool(cfg.template_enabled[i]) if i < len(cfg.template_enabled) else True
            )
            self.template_names.append(
                str(cfg.template_names[i]) if i < len(cfg.template_names) else ""
            )
            self.template_ocr_keywords.append(
                str(cfg.template_ocr_keywords[i]) if i < len(cfg.template_ocr_keywords) else ""
            )
            raw_body = (str(cfg.template_bodies[i])
                        if i < len(cfg.template_bodies) else "").strip()
            if raw_body:
                bp = Path(raw_body)
                if not bp.is_absolute():
                    bp = (self.base_dir / bp).resolve()
                else:
                    bp = bp.resolve()
                self.template_bodies.append(str(bp))
            else:
                self.template_bodies.append("")
            self.template_auto_sell.append(
                bool(cfg.template_auto_sell[i]) if i < len(cfg.template_auto_sell) else False
            )
            self.template_elite_sell.append(
                bool(cfg.template_elite_sell[i]) if i < len(cfg.template_elite_sell) else False
            )
            self.template_use_coins.append(
                bool(cfg.template_use_coins[i]) if i < len(cfg.template_use_coins) else False
            )
            self.template_min_funds.append(
                max(0, int(cfg.template_min_funds[i])) if i < len(cfg.template_min_funds) else 0
            )
            self.template_kind.append(cfg.template_kind_at(i))
        self.reward_exclude_paths = []
        self.reward_exclude_enabled = []
        self.reward_exclude_names = []
        for i, item in enumerate(cfg.reward_exclude_templates):
            p = Path(item)
            p = (self.base_dir / p) if not p.is_absolute() else p
            self.reward_exclude_paths.append(p.resolve())
            self.reward_exclude_enabled.append(
                bool(cfg.reward_exclude_enabled[i]) if i < len(cfg.reward_exclude_enabled) else True
            )
            self.reward_exclude_names.append(
                str(cfg.reward_exclude_names[i]) if i < len(cfg.reward_exclude_names) else ""
            )
        self.coin_custom_paths = []
        for item in cfg.coin_templates:
            p = Path(item)
            p = (self.base_dir / p) if not p.is_absolute() else p
            self.coin_custom_paths.append(p.resolve())
        self._refresh_template_tree()
        self._refresh_hotkey_labels()
        self._on_threshold_changed()
        self._set_ui_font_scale(float(cfg.ui_font_scale), persist=False)

    # ------------------------------------------------------------------
    # 模板列表
    # ------------------------------------------------------------------
    def _make_thumb(self, path: Path) -> Optional[ImageTk.PhotoImage]:
        try:
            with Image.open(path) as im:
                im = im.convert("RGBA")
                im.thumbnail((self.px(38), self.px(38)), Image.LANCZOS)
                bg = Image.new("RGBA", (self.px(40), self.px(40)), (246, 249, 253, 255))
                x = (bg.width - im.width) // 2
                y = (bg.height - im.height) // 2
                bg.alpha_composite(im, (max(0, x), max(0, y)))
                return ImageTk.PhotoImage(bg)
        except Exception:
            return None

    def _refresh_template_tree(self) -> None:
        self._thumbnails = []
        self._template_cards = {}
        self._reward_exclude_cards = {}
        self._coin_template_cards = {}
        self.template_summary_labels = {}
        self.template_empty_labels = {}
        self.template_summary_label = None
        self.template_empty_label = None
        frames = (
            ("operator", self.operator_template_list_frame),
            ("equipment", self.equipment_template_list_frame),
        )
        for _kind, frame in frames:
            try:
                for child in frame.winfo_children():
                    child.destroy()
            except Exception:
                pass
            try:
                for c in range(4):
                    frame.grid_columnconfigure(c, weight=0, uniform="")
            except Exception:
                pass

        for kind, frame in frames:
            indices = [i for i in range(len(self.template_paths))
                       if self._template_kind_at(i) == kind]
            # 已启用的模板优先显示，一眼看到当前真正会参与识别的卡。
            indices.sort(key=lambda i: (not self._is_template_enabled(i), i))
            if not indices:
                text = ("还没有干员图像识别\n点右侧「添加...」或「截屏添加」"
                        if kind == "operator"
                        else "还没有装备图像识别\n点右侧「添加...」或「截屏添加」")
                empty = tk.Label(
                    frame, text=text, bg=CARD_ALT, fg=MUTED,
                    font=self.f_tiny, justify="center",
                )
                empty.grid(row=0, column=0, columnspan=3, sticky="ew", pady=self.px(20))
                self.template_empty_labels[kind] = empty
                if kind == "operator":
                    self.template_empty_label = empty
                continue

            cols = 3
            for c in range(cols):
                frame.grid_columnconfigure(c, weight=1, uniform=f"tpl_{kind}")
            for pos, i in enumerate(indices):
                p = self.template_paths[i]
                photo = self._make_thumb(p) if p.exists() else None
                if photo is not None:
                    self._thumbnails.append(photo)
                enabled = self._is_template_enabled(i)
                row, col = divmod(pos, cols)

                card = tk.Frame(
                    frame, bg=CARD_ALT,
                    highlightthickness=max(1, self.px(2 if enabled else 1)),
                    highlightbackground=GREEN if enabled else BORDER,
                )
                card.grid(row=row, column=col, sticky="nsew", padx=self.px(3), pady=self.px(3))
                card.grid_columnconfigure(0, weight=1)

                if photo is not None:
                    thumb = tk.Label(card, image=photo, bg=CARD_ALT, bd=0, cursor="hand2")
                    thumb.grid(row=0, column=0, padx=self.px(4), pady=(self.px(4), self.px(2)))
                else:
                    thumb = tk.Label(
                        card, text="无缩略图", bg=CARD_ALT, fg=MUTED, font=self.f_tiny, cursor="hand2",
                    )
                    thumb.grid(row=0, column=0, padx=self.px(4), pady=(self.px(18), self.px(16)))

                name = tk.Label(
                    card, text=self._template_card_text(i), bg=CARD_ALT,
                    fg=GREEN if enabled else MUTED, font=self.f_small, anchor="center", justify="center",
                    cursor="hand2", padx=self.px(2),
                )
                name.grid(row=1, column=0, sticky="ew", padx=self.px(3))

                # 整张卡片的大图 / 名字都是启用/停用开关；不用去点小按钮。
                for widget in (card, thumb, name):
                    widget.bind("<Button-1>", lambda _e, idx=i: self._toggle_template_at(idx))
                    widget.bind("<Button-3>", lambda e, idx=i: self._show_template_menu(idx, e))
                self._template_cards[i] = {
                    "card": card, "thumb": thumb, "name": name,
                }

            summary = tk.Label(
                frame, text=self._template_summary_text(kind), bg=CARD_ALT,
                fg=MUTED, font=self.f_tiny, anchor="w", justify="left",
                wraplength=self.px(270 * self._ui_font_scale),
            )
            summary.grid(
                row=(len(indices) - 1) // cols + 1, column=0, columnspan=cols, sticky="w",
                padx=self.px(4), pady=(self.px(1), self.px(4)),
            )
            self.template_summary_labels[kind] = summary
            if kind == "operator":
                self.template_summary_label = summary
        self._refresh_reward_exclude_tree()
        self._refresh_coin_template_tree()

    def _refresh_reward_exclude_tree(self) -> None:
        """绘制「领奖时排除的干员」独立名单（不使用主买牌模板的数组下标）。"""
        frame = self.reward_exclude_list_frame
        self._reward_exclude_cards = {}
        try:
            for child in frame.winfo_children():
                child.destroy()
            for c in range(4):
                frame.grid_columnconfigure(c, weight=0, uniform="")
        except Exception:
            pass
        count = len(self.reward_exclude_paths)
        if not count:
            empty = tk.Label(
                frame, text="还没有排除的干员\n点右侧「添加...」或「截屏添加」",
                bg=CARD_ALT, fg=MUTED, font=self.f_tiny, justify="center",
            )
            empty.grid(row=0, column=0, columnspan=3, sticky="ew", pady=self.px(20))
            self.reward_exclude_empty_label = empty
            return
        cols = 3
        for c in range(cols):
            frame.grid_columnconfigure(c, weight=1, uniform="reward_exclude")
        for pos, i in enumerate(range(count)):
            p = self.reward_exclude_paths[i]
            photo = self._make_thumb(p) if p.exists() else None
            if photo is not None:
                self._thumbnails.append(photo)
            enabled = self._is_reward_exclude_enabled(i)
            row, col = divmod(pos, cols)
            card = tk.Frame(
                frame, bg=CARD_ALT,
                highlightthickness=max(1, self.px(2 if enabled else 1)),
                highlightbackground=WARN if enabled else BORDER,
            )
            card.grid(row=row, column=col, sticky="nsew", padx=self.px(3), pady=self.px(3))
            card.grid_columnconfigure(0, weight=1)
            if photo is not None:
                thumb = tk.Label(card, image=photo, bg=CARD_ALT, bd=0, cursor="hand2")
                thumb.grid(row=0, column=0, padx=self.px(4), pady=(self.px(4), self.px(2)))
            else:
                thumb = tk.Label(card, text="无缩略图", bg=CARD_ALT, fg=MUTED,
                                 font=self.f_tiny, cursor="hand2")
                thumb.grid(row=0, column=0, padx=self.px(4), pady=(self.px(18), self.px(16)))
            name = self._reward_exclude_name(i)
            if len(name) > 7:
                name = name[:6] + "…"
            label_text = ("✕ 排除 " if enabled else "○ 已停用 ") + name
            lbl = tk.Label(card, text=label_text, bg=CARD_ALT,
                           fg=WARN if enabled else MUTED, font=self.f_small,
                           anchor="center", justify="center", cursor="hand2", padx=self.px(2))
            lbl.grid(row=1, column=0, sticky="ew", padx=self.px(3))
            for widget in (card, thumb, lbl):
                widget.bind("<Button-1>", lambda _e, idx=i: self._toggle_reward_exclude_at(idx))
                widget.bind("<Button-3>", lambda e, idx=i: self._show_reward_exclude_menu(idx, e))
            self._reward_exclude_cards[i] = {"card": card, "thumb": thumb, "name": lbl}
        enabled_count = sum(1 for i in range(count) if self._is_reward_exclude_enabled(i))
        summary = tk.Label(
            frame, text=f"已启用排除 {enabled_count}/{count} · 点卡片启用/停用；右键可改名/移除",
            bg=CARD_ALT, fg=MUTED, font=self.f_tiny, anchor="w", justify="left",
            wraplength=self.px(270 * self._ui_font_scale),
        )
        summary.grid(row=(count - 1) // cols + 1, column=0, columnspan=cols,
                     sticky="w", padx=self.px(4), pady=(self.px(1), self.px(4)))

    def _is_reward_exclude_enabled(self, index: int) -> bool:
        if index < 0 or index >= len(self.reward_exclude_paths):
            return False
        return (bool(self.reward_exclude_enabled[index])
                if index < len(self.reward_exclude_enabled) else True)

    def _reward_exclude_name(self, index: int) -> str:
        alias = (str(self.reward_exclude_names[index]).strip()
                 if index < len(self.reward_exclude_names) else "")
        return alias or self.reward_exclude_paths[index].stem

    def _refresh_coin_template_tree(self) -> None:
        """金币模板区：自定义会完全替换内置；没有自定义就显示内置数量说明。"""
        frame = self.coin_template_list_frame
        self._coin_template_cards = {}
        try:
            for child in frame.winfo_children():
                child.destroy()
            for c in range(4):
                frame.grid_columnconfigure(c, weight=0, uniform="")
        except Exception:
            pass
        count = len(self.coin_custom_paths)
        if not count:
            builtin_count = len(builtin_coin_template_paths())
            text = (f"当前使用内置金币模板（{builtin_count}张）\n"
                    "若换了分辨率/窗口大小后认不到金币：点右侧「截屏添加」，"
                    "框住装备槽里的盟约之币；建议隔几帧再加一张作备用。")
            empty = tk.Label(
                frame, text=text, bg=CARD_ALT, fg=MUTED,
                font=self.f_tiny, justify="center", wraplength=self.px(270 * self._ui_font_scale),
            )
            empty.grid(row=0, column=0, columnspan=3, sticky="ew", pady=self.px(16))
            self.coin_template_empty_label = empty
            self.btn_coin_builtin.configure(state="disabled")
            return
        cols = 3
        for c in range(cols):
            frame.grid_columnconfigure(c, weight=1, uniform="coin_templates")
        for i, p in enumerate(self.coin_custom_paths):
            photo = self._make_thumb(p) if p.exists() else None
            if photo is not None:
                self._thumbnails.append(photo)
            row, col = divmod(i, cols)
            card = tk.Frame(frame, bg=CARD_ALT,
                            highlightthickness=max(1, self.px(2)),
                            highlightbackground=ACCENT)
            card.grid(row=row, column=col, sticky="nsew", padx=self.px(3), pady=self.px(3))
            card.grid_columnconfigure(0, weight=1)
            if photo is not None:
                thumb = tk.Label(card, image=photo, bg=CARD_ALT, bd=0)
                thumb.grid(row=0, column=0, padx=self.px(4), pady=(self.px(4), self.px(2)))
            else:
                thumb = tk.Label(card, text="无缩略图", bg=CARD_ALT, fg=MUTED, font=self.f_tiny)
                thumb.grid(row=0, column=0, padx=self.px(4), pady=(self.px(18), self.px(16)))
            lbl = tk.Label(card, text=f"自定义 {i + 1}", bg=CARD_ALT, fg=ACCENT,
                           font=self.f_small, anchor="center", justify="center", padx=self.px(2))
            lbl.grid(row=1, column=0, sticky="ew", padx=self.px(3))
            for widget in (card, thumb, lbl):
                widget.bind("<Button-3>", lambda e, idx=i: self._show_coin_template_menu(idx, e))
            self._coin_template_cards[i] = {"card": card, "thumb": thumb, "name": lbl}
        summary = tk.Label(
            frame, text=f"自定义 {count} 张（已替换内置，不再用内置）· 右键可移除；点右侧「用内置」恢复",
            bg=CARD_ALT, fg=MUTED, font=self.f_tiny, anchor="w", justify="left",
            wraplength=self.px(270 * self._ui_font_scale),
        )
        summary.grid(row=(count - 1) // cols + 1, column=0, columnspan=cols,
                     sticky="w", padx=self.px(4), pady=(self.px(1), self.px(4)))
        self.btn_coin_builtin.configure(state="normal")

    def _is_template_enabled(self, index: int) -> bool:
        """模板默认启用；旧配置的 template_enabled 为空时也全部视为启用。"""
        if index < 0 or index >= len(self.template_paths):
            return False
        return bool(self.template_enabled[index]) if index < len(self.template_enabled) else True

    def _template_kind_at(self, index: int) -> str:
        if 0 <= index < len(self.template_kind):
            return "equipment" if self.template_kind[index] == "equipment" else "operator"
        return "operator"

    def _template_summary_text(self, kind: str = "operator") -> str:
        indices = [i for i in range(len(self.template_paths))
                   if self._template_kind_at(i) == kind]
        enabled = sum(1 for i in indices if self._is_template_enabled(i))
        if kind == "equipment":
            right = "右键：改名 / 最低资金 / 移除"
        else:
            right = "右键可设本体、卖牌、金币、最低资金"
        return (f"已启用 {enabled}/{len(indices)} · 点卡片启用/停用；"
                f"{right}")

    def _template_name_full(self, index: int) -> str:
        alias = ""
        if index < len(self.template_names):
            alias = str(self.template_names[index]).strip()
        if alias:
            return alias
        return self.template_paths[index].stem

    def _template_card_text(self, index: int) -> str:
        name = self._template_name_full(index)
        auto_sell = self._is_template_auto_sell(index)
        elite_sell = self._is_template_elite_sell(index)
        use_coins = self._is_template_use_coins(index)
        min_fund = self._template_min_fund(index)
        keyword_count = self._template_ocr_keyword_count(index)
        limit = 4 if (auto_sell or elite_sell or use_coins or min_fund > 0 or keyword_count > 0) else 6
        if len(name) > limit:
            name = name[:limit - 1] + "…"
        enabled = self._is_template_enabled(index)
        suffix = (("·卖" if auto_sell else "")
                  + ("·精" if elite_sell else "")
                  + ("·币" if use_coins else ""))
        if keyword_count > 0:
            suffix += "·盟"
        if min_fund > 0:
            suffix += f"·≥{min_fund}"
        return ("✓ " if enabled else "○ ") + name + (" " + suffix if suffix else "")

    def _toggle_template_at(self, idx: int) -> None:
        """点击整张模板卡片：切换该模板的启用状态（模板文件保留）。"""
        if self._is_busy_ui():
            return
        if not (0 <= idx < len(self.template_paths)):
            return
        if len(self.template_enabled) < len(self.template_paths):
            self.template_enabled += [True] * (len(self.template_paths) - len(self.template_enabled))
        self.template_enabled[idx] = not self.template_enabled[idx]
        enabled = bool(self.template_enabled[idx])
        tile = self._template_cards.get(idx)
        if tile is not None:
            try:
                tile["card"].configure(highlightbackground=GREEN if enabled else BORDER)
                tile["name"].configure(
                    text=self._template_card_text(idx), fg=GREEN if enabled else MUTED,
                )
            except Exception:
                pass
        summary = self.template_summary_labels.get(self._template_kind_at(idx))
        if summary is not None:
            summary.configure(text=self._template_summary_text(self._template_kind_at(idx)))
        action = "已勾选（启用）" if enabled else "已取消勾选（停用）"
        self._log(f"{action}识别图像：{self.template_paths[idx].name}")
        self._save_config_silent()

    def _rename_template(self, idx: int) -> None:
        if self._is_busy_ui():
            return
        if not (0 <= idx < len(self.template_paths)):
            return
        current = self.template_names[idx] if idx < len(self.template_names) else ""
        new_name = simpledialog.askstring(
            "重命名模板（必须写正式名）",
            "请填写该模板对应的游戏内正式干员/装备名称（显示名），必须与游戏里完全一致。\n"
            "不能写昵称、简写、同音字或错字；写错会导致识别不到或出售校验失败。\n"
            f"例如：诗怀雅。当前文件：{self.template_paths[idx].stem}\n"
            "留空会恢复使用原文件名（原文件名不是正式名时也会识别失败）：",
            initialvalue=current, parent=self.root,
        )
        if new_name is None:
            return
        new_name = " ".join(str(new_name).split())
        if len(self.template_names) < len(self.template_paths):
            self.template_names += [""] * (len(self.template_paths) - len(self.template_names))
        self.template_names[idx] = new_name
        self._refresh_template_tree()
        shown = new_name or self.template_paths[idx].stem
        self._log(f"识别图像已重命名：{shown}")
        self._save_config_silent()

    def _template_ocr_keyword_count(self, idx: int) -> int:
        if not (0 <= idx < len(self.template_ocr_keywords)):
            return 0
        return len(core.parse_ocr_keywords(self.template_ocr_keywords[idx]))

    def _set_template_ocr_keywords(self, idx: int) -> None:
        """设置OCR盟约/辅助关键词；独立于模板显示名，不需要重命名模板。"""
        if self._is_busy_ui():
            return
        if not (0 <= idx < len(self.template_paths)):
            return
        current = self.template_ocr_keywords[idx] if idx < len(self.template_ocr_keywords) else ""
        new_text = simpledialog.askstring(
            "设置OCR盟约/辅助词",
            f"给「{self._template_name_full(idx)}」设置可选辅助词，逗号分隔。\n"
            "只有在OCR读不出/读错干员名时，才要求列出的词全部出现在同一张卡上。\n"
            "例子（锏）：卡西米尔,谢拉格,莱塔尼亚\n"
            "留空 = 仍只按显示名识别；不需要改模板名字。",
            initialvalue=str(current), parent=self.root,
        )
        if new_text is None:
            return
        tokens = core.parse_ocr_keywords(new_text)
        while len(self.template_ocr_keywords) < len(self.template_paths):
            self.template_ocr_keywords.append("")
        self.template_ocr_keywords[idx] = ", ".join(tokens)
        self._refresh_template_tree()
        name = self._template_name_full(idx)
        if tokens:
            self._log(f"已设置「{name}」OCR盟约关键词：{'、'.join(tokens)}（名称OCR不稳定时全部词共同确认）")
        else:
            self._log(f"已清空「{name}」的OCR盟约关键词，只按显示名识别。")
        self._save_config_silent()

    def _ensure_template_lists(self) -> None:
        n = len(self.template_paths)
        while len(self.template_enabled) < n:
            self.template_enabled.append(True)
        while len(self.template_names) < n:
            self.template_names.append("")
        while len(self.template_ocr_keywords) < n:
            self.template_ocr_keywords.append("")
        while len(self.template_kind) < n:
            self.template_kind.append("operator")
        while len(self.template_bodies) < n:
            self.template_bodies.append("")
        while len(self.template_auto_sell) < n:
            self.template_auto_sell.append(False)
        while len(self.template_elite_sell) < n:
            self.template_elite_sell.append(False)
        while len(self.template_use_coins) < n:
            self.template_use_coins.append(False)
        while len(self.template_min_funds) < n:
            self.template_min_funds.append(0)

    def _is_template_auto_sell(self, index: int) -> bool:
        return bool(self.template_auto_sell[index]) if index < len(self.template_auto_sell) else False

    def _is_template_elite_sell(self, index: int) -> bool:
        return (bool(self.template_elite_sell[index])
                if index < len(self.template_elite_sell) else False)

    def _is_template_use_coins(self, index: int) -> bool:
        return bool(self.template_use_coins[index]) if index < len(self.template_use_coins) else False

    def _template_min_fund(self, index: int) -> int:
        return max(0, int(self.template_min_funds[index])) if index < len(self.template_min_funds) else 0

    def _template_body_path(self, index: int) -> str:
        return str(self.template_bodies[index]).strip() if index < len(self.template_bodies) else ""

    def _set_template_body(self, idx: int, path: Path, *, copy: bool = True) -> None:
        """给某张识别模板指定“干员本体”图片（用于在备战区里找到它）。"""
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        if self._template_kind_at(idx) != "operator":
            return
        try:
            dest = self._copy_template_into_dir(Path(path)) if copy else Path(path)
            core.load_body_template(dest)   # 验证图片可读、SIFT 特征足够
        except Exception as exc:
            messagebox.showwarning(
                "无法使用干员本体模板",
                f"{Path(path).name}：\n{exc}\n\n请在备战区截取干员本体（头像/上半身），不要带等级数字或金币等会变化的东西。",
                parent=self.root,
            )
            return
        self._ensure_template_lists()
        self.template_bodies[idx] = str(dest.resolve())
        self._refresh_template_tree()
        shown = self._template_name_full(idx)
        self._log(f"已设置「{shown}」的干员本体模板：{Path(dest).name}")
        self._save_config_silent()

    def _capture_body_template(self, idx: int) -> None:
        if self._is_busy_ui() or self._capture_overlay is not None:
            return
        if not (0 <= idx < len(self.template_paths)):
            return
        self._begin_capture(idx)

    def _choose_body_template(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        path = filedialog.askopenfilename(
            parent=self.root,
            title=f"选择「{self._template_name_full(idx)}」的干员本体图片",
            initialdir=str(self.templates_dir if self.templates_dir.exists() else self.base_dir),
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.webp"), ("所有文件", "*.*")],
        )
        if path:
            self._set_template_body(idx, Path(path), copy=True)

    def _clear_template_body(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        self._ensure_template_lists()
        self.template_bodies[idx] = ""
        if self.template_auto_sell[idx]:
            self.template_auto_sell[idx] = False
        if self._is_template_elite_sell(idx):
            self.template_elite_sell[idx] = False
        if idx < len(self.template_use_coins):
            self.template_use_coins[idx] = False
        self._refresh_template_tree()
        self._log(f"已清除「{self._template_name_full(idx)}」的干员本体模板，并关闭买后立即卖 / 精锐后再卖 / 用金币。")
        self._save_config_silent()

    def _set_template_auto_sell(self, idx: int, enabled: bool) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        self._ensure_template_lists()
        if self._template_kind_at(idx) != "operator":
            messagebox.showinfo(
                "这是装备图像识别模板",
                "「买后立即卖」只用于干员图像识别；装备模板不参与卖干员。",
                parent=self.root,
            )
            return
        if enabled and self._is_template_elite_sell(idx):
            messagebox.showinfo(
                "先关闭精锐后再卖",
                "同一张模板不能同时开启「买后立即卖」和「精锐后再卖」。\n\n"
                "请先右键关闭「精锐后再卖」，再开启「买后立即卖」。",
                parent=self.root,
            )
            return
        if enabled and not self._template_body_path(idx):
            messagebox.showinfo(
                "先设置干员本体模板",
                "这张模板还没有「干员本体」图片。\n\n请先右键卡片 →「截屏设置本体模板…」"
                "（在备战区里框住这个干员的角色本体，不要带等级数字或金币），"
                "然后再开启「买后立即卖」。",
                parent=self.root,
            )
            return
        self.template_auto_sell[idx] = bool(enabled)
        if not enabled and idx < len(self.template_use_coins):
            self.template_use_coins[idx] = False
        self._refresh_template_tree()
        self._log(("已开启" if enabled else "已关闭") + f"「{self._template_name_full(idx)}」的买后立即卖。")
        self._save_config_silent()

    def _set_template_elite_sell(self, idx: int, enabled: bool) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        self._ensure_template_lists()
        if self._template_kind_at(idx) != "operator":
            messagebox.showinfo(
                "这是装备图像识别模板",
                "「精锐后再卖」只用于干员图像识别；装备模板不参与卖干员。",
                parent=self.root,
            )
            return
        if enabled and self._is_template_auto_sell(idx):
            messagebox.showinfo(
                "先关闭买后立即卖",
                "同一张模板不能同时开启「买后立即卖」和「精锐后再卖」。\n\n"
                "请先右键关闭「买后立即卖」（金币选项也会一起关闭），再开启「精锐后再卖」。",
                parent=self.root,
            )
            return
        if enabled and not self._template_body_path(idx):
            messagebox.showinfo(
                "先设置干员本体模板",
                "这张模板还没有「干员本体」图片。\n\n"
                "请先右键卡片 →「截屏设置本体模板…」或「选择本体图片…」，"
                "再开启「精锐后再卖」。",
                parent=self.root,
            )
            return
        self.template_elite_sell[idx] = bool(enabled)
        if not enabled and idx < len(self.template_use_coins):
            self.template_use_coins[idx] = False
        self._refresh_template_tree()
        self._log(("已开启" if enabled else "已关闭") + f"「{self._template_name_full(idx)}」的精锐后再卖。")
        if enabled:
            self._log("提示：精锐后再卖需要「自动处理精锐晋升奖励」开启；买第一、二张先不卖，领完精锐奖励后卖精锐。")
        self._save_config_silent()

    def _set_template_use_coins(self, idx: int, enabled: bool) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        self._ensure_template_lists()
        if self._template_kind_at(idx) != "operator":
            messagebox.showinfo(
                "这是装备图像识别模板",
                "「买后自动用金币」只用于干员图像识别；装备模板不会执行卖牌或用金币。",
                parent=self.root,
            )
            return
        if enabled and not (self._is_template_auto_sell(idx) or self._is_template_elite_sell(idx)):
            messagebox.showinfo(
                "先开启卖干员策略",
                "自动用金币会接在卖干员流程里：\n"
                "·「买后立即卖」：买下干员 → 用金币 → 卖干员。\n"
                "·「精锐后再卖」：买满三张合成精锐、领完精锐奖励 → 用金币 → 卖精锐。\n\n"
                "请先给这张模板设置本体模板并开启其中一种卖法，再开启「买后自动用金币」。",
                parent=self.root,
            )
            return
        self.template_use_coins[idx] = bool(enabled)
        self._refresh_template_tree()
        self._log(("已开启" if enabled else "已关闭") + f"「{self._template_name_full(idx)}」的买后自动用金币。")
        if enabled and self.var_coin_region.get().strip() == "":
            self._log("提醒：还没有标定「装备槽区域」，标定后才能真正使用金币。")
        self._save_config_silent()

    def _set_template_min_fund(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.template_paths)):
            return
        self._ensure_template_lists()
        current = self._template_min_fund(idx)
        raw = simpledialog.askstring(
            "最低资金条件",
            f"「{self._template_name_full(idx)}」要求当前资金至少多少才买？\n"
            "填 0 或留空 = 不限制（始终可买）；例如填 20 = 资金 ≥20 才抓。",
            initialvalue=str(current), parent=self.root,
        )
        if raw is None:
            return
        text = str(raw).strip()
        if text == "":
            new_value = 0
        else:
            try:
                new_value = int(text)
            except ValueError:
                messagebox.showwarning("最低资金条件", "请输入整数，例如 0、15、20。", parent=self.root)
                return
            if new_value < 0:
                messagebox.showwarning("最低资金条件", "最低资金不能小于 0。", parent=self.root)
                return
        self.template_min_funds[idx] = new_value
        self._refresh_template_tree()
        if new_value == 0:
            self._log(f"「{self._template_name_full(idx)}」已取消最低资金限制。")
        else:
            self._log(f"「{self._template_name_full(idx)}」最低资金已设为 ≥{new_value}。")
            if self.var_money_region.get().strip() == "":
                self._log("提醒：还没有标定「资金数字区域」，设置最低资金后需要先标定才能运行。")
        self._save_config_silent()

    def _show_template_menu(self, idx: int, event) -> None:
        """右键菜单：改名 / 本体模板 / 卖牌策略（立即卖或精锐后再卖）/ 用金币 / 移除。"""
        if self._is_busy_ui():
            return
        if not (0 <= idx < len(self.template_paths)):
            return
        is_equipment = self._template_kind_at(idx) == "equipment"
        auto_sell = (not is_equipment) and self._is_template_auto_sell(idx)
        elite_sell = (not is_equipment) and self._is_template_elite_sell(idx)
        use_coins = (not is_equipment) and self._is_template_use_coins(idx)
        min_fund = self._template_min_fund(idx)
        has_body = bool(self._template_body_path(idx))
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="重命名…", command=lambda: self._rename_template(idx))
        keyword_count = self._template_ocr_keyword_count(idx)
        menu.add_command(
            label=(f"修改OCR盟约/辅助词（当前{keyword_count}个）…" if keyword_count
                   else "设置OCR盟约/辅助词…"),
            command=lambda: self._set_template_ocr_keywords(idx),
        )
        menu.add_separator()
        if is_equipment:
            menu.add_command(
                label=(f"修改最低资金（当前 ≥{min_fund}）…" if min_fund > 0
                       else "设置最低资金（默认不限制）…"),
                command=lambda: self._set_template_min_fund(idx),
            )
        else:
            menu.add_command(label="截屏设置本体模板…", command=lambda: self._capture_body_template(idx))
            menu.add_command(label="选择本体图片…", command=lambda: self._choose_body_template(idx))
            if has_body:
                menu.add_command(label="清除本体模板", command=lambda: self._clear_template_body(idx))
            menu.add_command(
                label="关闭买后立即卖" if auto_sell else "开启买后立即卖",
                command=lambda: self._set_template_auto_sell(idx, not auto_sell),
            )
            menu.add_command(
                label="关闭精锐后再卖（买满3张）" if elite_sell else "开启精锐后再卖（买满3张）",
                command=lambda: self._set_template_elite_sell(idx, not elite_sell),
            )
            menu.add_command(
                label="关闭买后自动用金币" if use_coins else "开启买后自动用金币（盟约之币）",
                command=lambda: self._set_template_use_coins(idx, not use_coins),
            )
            menu.add_command(
                label=(f"修改最低资金（当前 ≥{min_fund}）…" if min_fund > 0
                       else "设置最低资金（默认不限制）…"),
                command=lambda: self._set_template_min_fund(idx),
            )
        menu.add_separator()
        menu.add_command(label="移除这张模板", command=lambda: self._remove_template_at(idx))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _remove_template_at(self, idx: int) -> None:
        if self._is_busy_ui():
            return
        if not (0 <= idx < len(self.template_paths)):
            return
        removed = self.template_paths.pop(idx)
        if idx < len(self.template_enabled):
            self.template_enabled.pop(idx)
        if idx < len(self.template_names):
            self.template_names.pop(idx)
        if idx < len(self.template_ocr_keywords):
            self.template_ocr_keywords.pop(idx)
        if idx < len(self.template_kind):
            self.template_kind.pop(idx)
        if idx < len(self.template_bodies):
            self.template_bodies.pop(idx)
        if idx < len(self.template_auto_sell):
            self.template_auto_sell.pop(idx)
        if idx < len(self.template_elite_sell):
            self.template_elite_sell.pop(idx)
        if idx < len(self.template_use_coins):
            self.template_use_coins.pop(idx)
        if idx < len(self.template_min_funds):
            self.template_min_funds.pop(idx)
        self._refresh_template_tree()
        self._log(f"已移除识别图像：{removed.name}（剩余 {len(self.template_paths)} 张）")
        self._save_config_silent()

    def _copy_template_into_dir(self, src: Path) -> Path:
        src = src.resolve()
        self.templates_dir.mkdir(parents=True, exist_ok=True)
        try:
            if src.parent.resolve() == self.templates_dir.resolve():
                return src
        except OSError:
            pass
        dest = self.templates_dir / src.name
        i = 2
        while dest.exists():
            try:
                if dest.resolve() == src:
                    return dest
            except OSError:
                pass
            dest = self.templates_dir / f"{src.stem}_{i}{src.suffix}"
            i += 1
        shutil.copy2(src, dest)
        return dest

    def _add_template_paths(self, paths: list[Path], *, copy: bool = True,
                            kind: str = "operator") -> int:
        kind = "equipment" if kind == "equipment" else "operator"
        added = 0
        for src in paths:
            try:
                src = Path(src)
                dest = self._copy_template_into_dir(src) if copy else src
                core.load_template(dest)  # 验证真的是图片
                rp = dest.resolve()
                if rp not in [p.resolve() for p in self.template_paths]:
                    self.template_paths.append(rp)
                    self.template_enabled.append(True)   # 新加入的模板默认参与识别
                    self.template_names.append("")
                    self.template_ocr_keywords.append("")
                    self.template_kind.append(kind)
                    self.template_bodies.append("")
                    self.template_auto_sell.append(False)
                    self.template_elite_sell.append(False)
                    self.template_use_coins.append(False)
                    self.template_min_funds.append(0)
                    added += 1
            except Exception as exc:
                messagebox.showwarning("无法添加识别图像", f"{Path(src).name}：\n{exc}", parent=self.root)
        if added:
            self._refresh_template_tree()
            kind_label = "装备图像识别" if kind == "equipment" else "干员图像识别"
            self._log(f"已添加 {added} 张{kind_label}图像（共 {len(self.template_paths)} 张）")
            self._save_config_silent()
        return added

    def _add_templates_via_dialog(self, kind: str = "operator") -> None:
        if self._is_busy_ui():
            return
        kind = "equipment" if kind == "equipment" else "operator"
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="添加装备图像识别" if kind == "equipment" else "添加干员图像识别",
            initialdir=str(self.templates_dir if self.templates_dir.exists() else self.base_dir),
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.webp"), ("所有文件", "*.*")],
        )
        if not paths:
            return
        self._add_template_paths([Path(p) for p in paths], copy=True, kind=kind)

    # ------------------------------------------------------------------
    # 领奖排除名单：独立的干员模板列表，不改买牌模板
    # ------------------------------------------------------------------
    def _add_reward_exclude_paths(self, paths: list[Path], *, copy: bool = True) -> int:
        added = 0
        for src in paths:
            try:
                src = Path(src)
                dest = self._copy_template_into_dir(src) if copy else src
                core.load_template(dest)  # 验证真的是图片
                rp = dest.resolve()
                if rp not in [p.resolve() for p in self.reward_exclude_paths]:
                    self.reward_exclude_paths.append(rp)
                    self.reward_exclude_enabled.append(True)
                    self.reward_exclude_names.append("")
                    added += 1
            except Exception as exc:
                messagebox.showwarning(
                    "无法添加领奖排除干员",
                    f"{Path(src).name}：\n{exc}\n\n请截取干员卡片的头像/名字区域，不要带会变化的数字或高亮背景。",
                    parent=self.root,
                )
        if added:
            self._refresh_template_tree()
            self._log(f"已添加 {added} 张领奖排除干员模板（共 {len(self.reward_exclude_paths)} 张）")
            self._save_config_silent()
        return added

    def _add_reward_exclude_via_dialog(self) -> None:
        if self._is_busy_ui():
            return
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="添加领奖时排除的干员模板",
            initialdir=str(self.templates_dir if self.templates_dir.exists() else self.base_dir),
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.webp"), ("所有文件", "*.*")],
        )
        if paths:
            self._add_reward_exclude_paths([Path(p) for p in paths], copy=True)

    def _toggle_reward_exclude_at(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.reward_exclude_paths)):
            return
        while len(self.reward_exclude_enabled) < len(self.reward_exclude_paths):
            self.reward_exclude_enabled.append(True)
        self.reward_exclude_enabled[idx] = not self.reward_exclude_enabled[idx]
        enabled = self._is_reward_exclude_enabled(idx)
        self._refresh_template_tree()
        self._log(("已启用领奖排除" if enabled else "已停用领奖排除")
                  + f"：{self._reward_exclude_name(idx)}")
        self._save_config_silent()

    def _rename_reward_exclude(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.reward_exclude_paths)):
            return
        current = self.reward_exclude_names[idx] if idx < len(self.reward_exclude_names) else ""
        new_name = simpledialog.askstring(
            "重命名排除干员",
            f"给要排除的「{self.reward_exclude_paths[idx].stem}」起个方便看的名（留空恢复文件名）：",
            initialvalue=current, parent=self.root,
        )
        if new_name is None:
            return
        while len(self.reward_exclude_names) < len(self.reward_exclude_paths):
            self.reward_exclude_names.append("")
        self.reward_exclude_names[idx] = " ".join(str(new_name).split())
        self._refresh_template_tree()
        self._save_config_silent()

    def _remove_reward_exclude_at(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.reward_exclude_paths)):
            return
        removed = self.reward_exclude_paths.pop(idx)
        if idx < len(self.reward_exclude_enabled):
            self.reward_exclude_enabled.pop(idx)
        if idx < len(self.reward_exclude_names):
            self.reward_exclude_names.pop(idx)
        self._refresh_template_tree()
        self._log(f"已移除领奖排除干员：{removed.name}（剩余 {len(self.reward_exclude_paths)} 张）")
        self._save_config_silent()

    def _show_reward_exclude_menu(self, idx: int, event) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.reward_exclude_paths)):
            return
        enabled = self._is_reward_exclude_enabled(idx)
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="重命名…", command=lambda: self._rename_reward_exclude(idx))
        menu.add_command(label="停用这项排除" if enabled else "启用这项排除",
                         command=lambda: self._toggle_reward_exclude_at(idx))
        menu.add_separator()
        menu.add_command(label="移除这张排除模板", command=lambda: self._remove_reward_exclude_at(idx))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ------------------------------------------------------------------
    # 金币识别模板：自定义覆盖内置，内置作为默认兜底
    # ------------------------------------------------------------------
    def _add_coin_template_paths(self, paths: list[Path], *, copy: bool = True) -> int:
        added = 0
        for src in paths:
            try:
                src = Path(src)
                dest = self._copy_template_into_dir(src) if copy else src
                tpl = core.load_template(dest)  # 验证真的是图片
                if tpl.width < 16 or tpl.height < 16 or tpl.width > 180 or tpl.height > 180:
                    raise ValueError(
                        f"金币模板只有 {tpl.width}×{tpl.height}，尺寸不合适。请只框金币本体（约40~70像素见方，别框整片装备槽）"
                    )
                rp = dest.resolve()
                if rp not in [p.resolve() for p in self.coin_custom_paths]:
                    self.coin_custom_paths.append(rp)
                    added += 1
            except Exception as exc:
                messagebox.showwarning(
                    "无法添加金币模板",
                    f"{Path(src).name}：\n{exc}\n\n请截取当前分辨率/窗口大小下的盟约之币图标本体。",
                    parent=self.root,
                )
        if added:
            self._refresh_template_tree()
            self._log(
                f"已添加 {added} 张自定义金币模板（共 {len(self.coin_custom_paths)} 张）；"
                "此后只用自定义金币模板，不再使用内置模板。"
            )
            self._save_config_silent()
        return added

    def _add_coin_templates_via_dialog(self) -> None:
        if self._is_busy_ui():
            return
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="添加金币模板（盟约之币）",
            initialdir=str(self.templates_dir if self.templates_dir.exists() else self.base_dir),
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.webp"), ("所有文件", "*.*")],
        )
        if paths:
            self._add_coin_template_paths([Path(p) for p in paths], copy=True)

    def _remove_coin_template_at(self, idx: int) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.coin_custom_paths)):
            return
        removed = self.coin_custom_paths.pop(idx)
        self._refresh_template_tree()
        self._log(f"已移除自定义金币模板：{removed.name}（剩余 {len(self.coin_custom_paths)} 张）")
        self._save_config_silent()

    def _use_builtin_coin_templates(self) -> None:
        if self._is_busy_ui():
            return
        if not self.coin_custom_paths:
            return
        self.coin_custom_paths.clear()
        self._refresh_template_tree()
        self._log(f"已恢复使用内置金币模板（{len(builtin_coin_template_paths())} 张）")
        self._save_config_silent()

    def _show_coin_template_menu(self, idx: int, event) -> None:
        if self._is_busy_ui() or not (0 <= idx < len(self.coin_custom_paths)):
            return
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="移除这张金币模板", command=lambda: self._remove_coin_template_at(idx))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ------------------------------------------------------------------
    # 热键
    # ------------------------------------------------------------------
    def _refresh_hotkey_labels(self) -> None:
        s = winapi.normalize_hotkey_text(self.var_hotkey_start.get())
        t = winapi.normalize_hotkey_text(self.var_hotkey_stop.get())
        self.var_hotkey_start_label.set(f"开始 · {s}" if s else "开始 · 未设置")
        self.var_hotkey_stop_label.set(f"停止 · {t}" if t else "停止 · 未设置")

    def _setup_hotkeys(self) -> None:
        # 非法值回退到默认值，避免配置写坏后无法启动
        for var, default in ((self.var_hotkey_start, "F8"), (self.var_hotkey_stop, "F9")):
            try:
                winapi.parse_hotkey(var.get())
            except Exception:
                var.set(default)
        self._refresh_hotkey_labels()
        self._hotkey_monitor = winapi.HotkeyMonitor(self._enqueue_hotkey)
        try:
            self._hotkey_monitor.set_hotkeys(self.var_hotkey_start.get(), self.var_hotkey_stop.get())
        except Exception:
            self.var_hotkey_start.set("F8")
            self.var_hotkey_stop.set("F9")
            self._refresh_hotkey_labels()
            self._hotkey_monitor.set_hotkeys("F8", "F9")
        self._hotkey_monitor.start()

    def _enqueue_hotkey(self, kind: str) -> None:
        self.events.put(("hotkey", kind))

    def _begin_hotkey_capture(self, which: str) -> None:
        if self._is_busy_ui():
            return
        if self._hotkey_capture is not None:
            return
        self._hotkey_capture = which
        if which == "start":
            self.var_hotkey_start_label.set("请按下新按键…")
        else:
            self.var_hotkey_stop_label.set("请按下新按键…")
        self._set_tip("正在设置热键：请按下新按键（支持组合键）；Esc 取消")
        if self._hotkey_monitor:
            # 录制期间暂停全局热键，避免按到旧热键就把自己启动了
            self._hotkey_monitor.enabled = False

    def _cancel_hotkey_capture(self) -> None:
        self._hotkey_capture = None
        self._set_tip("")
        if self._hotkey_monitor:
            self._hotkey_monitor.enabled = True
        self._refresh_hotkey_labels()

    def _handle_hotkey_capture_key(self, event) -> bool:
        which = self._hotkey_capture
        if which is None:
            return False
        if event.keysym == "Escape":
            self._log("已取消设置热键。")
            self._cancel_hotkey_capture()
            return True
        vk = int(getattr(event, "keycode", 0) or 0)
        mod_vks = set(winapi._MOD_VKS["ctrl"] + winapi._MOD_VKS["alt"] +
                      winapi._MOD_VKS["shift"] + winapi._MOD_VKS["win"])
        if vk in mod_vks or vk == 0:
            return True  # 只按了修饰键，继续等主键
        mods = winapi.current_modifiers()
        try:
            text = winapi.hotkey_from_vk(vk, mods)
            winapi.parse_hotkey(text)  # 再确认一次可以解析
        except Exception as exc:
            messagebox.showwarning("热键无效", str(exc), parent=self.root)
            return True
        if which == "start":
            self.var_hotkey_start.set(text)
        else:
            self.var_hotkey_stop.set(text)
        self._hotkey_capture = None
        if self._hotkey_monitor:
            self._hotkey_monitor.enabled = True
            try:
                self._hotkey_monitor.set_hotkeys(self.var_hotkey_start.get(), self.var_hotkey_stop.get())
            except Exception as exc:
                messagebox.showwarning("热键无效", str(exc), parent=self.root)
        self._refresh_hotkey_labels()
        self._set_tip("")
        self._log(f"{'开始' if which == 'start' else '停止'}热键已设置为 {text}。")
        self._save_config_silent()
        return True

    # ------------------------------------------------------------------
    # 用户输入：选窗口、坐标、区域
    # ------------------------------------------------------------------
    def _is_busy_ui(self) -> bool:
        return self.engine is not None and self.engine.is_alive()

    def _get_origin_or_zero(self, *, warn_missing: bool = True) -> Optional[tuple[int, int]]:
        if not self.var_relative.get():
            return (0, 0)
        title = self.var_target.get().strip()
        origin = winapi.get_client_origin(title) if title else None
        if origin is None and warn_missing:
            messagebox.showwarning(
                "找不到目标窗口",
                f"找不到标题包含「{title}」的可见窗口。\n\n"
                "请先打开游戏窗口，或者在「目标窗口」里填写正确的窗口标题。",
                parent=self.root,
            )
        return origin

    def _show_window_menu(self) -> None:
        if self._is_busy_ui():
            return
        titles = [t for t in winapi.window_titles()
                  if t != self.root.title()
                  and not t.startswith("自动连点 · 图像识别")
                  and not t.startswith(core.APP_NAME)]
        menu = tk.Menu(self.root, tearoff=0)
        if not titles:
            menu.add_command(label="（没有找到可见窗口）", state="disabled")
        else:
            for title in titles[:60]:
                label = title if len(title) <= 44 else title[:42] + "…"
                menu.add_command(label=label, command=lambda t=title: self._set_target_window(t))
        try:
            x = self.btn_choose_window.winfo_rootx()
            y = self.btn_choose_window.winfo_rooty() + self.btn_choose_window.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _set_target_window(self, title: str) -> None:
        self.var_target.set(title)
        self._log(f"目标窗口已设为：{title}")
        self._save_config_silent()

    def _on_toggle_relative(self) -> None:
        """在“屏幕坐标”和“窗口相对坐标”间切换时，保持实际物理位置不变。"""
        if self._is_busy_ui():
            self.var_relative.set(not self.var_relative.get())
            return
        new_relative = bool(self.var_relative.get())
        origin = winapi.get_client_origin(self.var_target.get().strip())
        if origin is None:
            messagebox.showwarning(
                "找不到目标窗口",
                f"找不到标题包含「{self.var_target.get().strip()}」的可见窗口，无法换算坐标。\n"
                "请先打开游戏窗口，或直接从下拉里选择窗口标题。",
                parent=self.root,
            )
            self.var_relative.set(not new_relative)
            return
        ox, oy = origin
        try:
            x = self._parse_optional_int(self.var_click_x.get(), "连点位置 X")
            y = self._parse_optional_int(self.var_click_y.get(), "连点位置 Y")
            rt = self.var_region.get().strip()
            l = t = w = h = None
            if rt:
                l, t, w, h = core.parse_region_text(rt)
            bt = self.var_bench_region.get().strip()
            bl = bt_top = bw = bh = None
            if bt:
                bl, bt_top, bw, bh = core.parse_region_text(bt)
            ct = self.var_coin_region.get().strip()
            cl = ct_top = cw = ch = None
            if ct:
                cl, ct_top, cw, ch = core.parse_region_text(ct)
            mt = self.var_money_region.get().strip()
            ml = mt_top = mw = mh = None
            if mt:
                ml, mt_top, mw, mh = core.parse_region_text(mt)
            if x is not None and y is not None:
                if new_relative:
                    x, y = x - ox, y - oy
                else:
                    x, y = x + ox, y + oy
            if rt:
                l = l - ox if new_relative else l + ox
                t = t - oy if new_relative else t + oy
            if bt:
                bl = bl - ox if new_relative else bl + ox
                bt_top = bt_top - oy if new_relative else bt_top + oy
            if ct:
                cl = cl - ox if new_relative else cl + ox
                ct_top = ct_top - oy if new_relative else ct_top + oy
            if mt:
                ml = ml - ox if new_relative else ml + ox
                mt_top = mt_top - oy if new_relative else mt_top + oy
        except Exception as exc:
            self.var_relative.set(not new_relative)
            messagebox.showwarning("坐标换算失败", str(exc), parent=self.root)
            return
        # 全部算好后再写回，避免换算中途失败留下只改了一半的坐标
        if x is not None and y is not None:
            self.var_click_x.set(str(x))
            self.var_click_y.set(str(y))
        if rt:
            self.var_region.set(core.format_region_text(l, t, w, h))
        if bt:
            self.var_bench_region.set(core.format_region_text(bl, bt_top, bw, bh))
        if ct:
            self.var_coin_region.set(core.format_region_text(cl, ct_top, cw, ch))
        if mt:
            self.var_money_region.set(core.format_region_text(ml, mt_top, mw, mh))
        self._log("已切换为" + ("窗口相对坐标（客户区左上角为原点）。" if new_relative else "屏幕坐标。"))
        self._save_config_silent()

    # ---- 倒计时小工具 ----
    def _set_tip(self, text: str) -> None:
        self.var_tip.set(text)

    def _start_countdown(self, prefix: str, action: str, seconds: int, on_done) -> None:
        self._cancel_countdown(quiet=True)
        self._countdown = {"prefix": prefix, "action": action, "left": int(seconds), "on_done": on_done}
        text = self._countdown_text()
        self._set_tip(text)
        self._log(text)
        self._countdown_job = self.root.after(1000, self._countdown_tick)

    def _countdown_text(self) -> str:
        if not self._countdown:
            return ""
        c = self._countdown
        return f"{c['prefix']} · {c['left']} 秒后{c['action']}"

    def _countdown_tick(self) -> None:
        self._countdown_job = None
        if not self._countdown:
            return
        self._countdown["left"] -= 1
        if self._countdown["left"] <= 0:
            self._log(f"{self._countdown['prefix']}：时间到，{self._countdown['action']}。")
            cb = self._countdown["on_done"]
            self._countdown = None
            self._set_tip("")
            try:
                cb()
            except Exception as exc:
                messagebox.showwarning("操作失败", str(exc), parent=self.root)
            return
        text = self._countdown_text()
        self._set_tip(text)
        self._log(text)
        self._countdown_job = self.root.after(1000, self._countdown_tick)

    def _cancel_countdown(self, quiet: bool = False) -> None:
        if self._countdown_job is not None:
            try:
                self.root.after_cancel(self._countdown_job)
            except Exception:
                pass
            self._countdown_job = None
        if self._countdown is not None:
            self._countdown = None
            self._set_tip("")
            if not quiet:
                self._log("已取消。")

    def _pick_click_point(self) -> None:
        if self._is_busy_ui():
            return
        self._log("开始拾取连点位置：3 秒内把鼠标放到要连点的位置…")
        self._start_countdown("拾取连点位置", "记录鼠标位置", 3, self._finish_pick_click_point)

    def _finish_pick_click_point(self) -> None:
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None:
            return
        cx, cy = winapi.get_cursor_pos()
        x, y = cx - origin[0], cy - origin[1]
        self.var_click_x.set(str(x))
        self.var_click_y.set(str(y))
        frame = "窗口相对坐标" if self.var_relative.get() else "屏幕坐标"
        self._log(f"已拾取连点位置：({x}, {y})（{frame}）")
        self._save_config_silent()

    def _calibrate_region(self) -> None:
        if self._is_busy_ui():
            return
        self._log("标定检测区域：3 秒内把鼠标停在识别区域的一个角…")
        self._start_countdown("检测区域 1/2", "记录第 1 个角", 3, self._calibrate_first_corner)

    def _calibrate_first_corner(self) -> None:
        self._calib_first = winapi.get_cursor_pos()
        self._log(f"已记录检测区域第 1 个角：屏幕 ({self._calib_first[0]}, {self._calib_first[1]})。")
        self._set_tip("检测区域 2/2 · 3 秒后记录对角")
        self._start_countdown("检测区域 2/2", "记录对角", 3, self._calibrate_second_corner)

    def _calibrate_second_corner(self) -> None:
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None:
            return
        x1, y1 = self._calib_first
        x2, y2 = winapi.get_cursor_pos()
        l, t, w, h = core.normalize_rect(x1 - origin[0], y1 - origin[1],
                                         x2 - origin[0], y2 - origin[1])
        if w < 4 or h < 4:
            messagebox.showwarning("检测区域太小", "两次记录的点太靠近，请重新标定。", parent=self.root)
            return
        self._show_region_preview_confirm(
            "检测区域", self.var_region, (l, t, w, h), origin, self._calibrate_region,
        )

    def _clear_region(self) -> None:
        if self._is_busy_ui():
            return
        self.var_region.set("")
        self._log("已清除检测区域。")
        self._save_config_silent()

    def _calibrate_bench_region(self) -> None:
        if self._is_busy_ui():
            return
        self._log("标定备战区区域：3 秒内把鼠标停在备战区的一个角…")
        self._start_countdown("备战区区域 1/2", "记录第 1 个角", 3, self._calibrate_bench_first_corner)

    def _calibrate_bench_first_corner(self) -> None:
        self._bench_calib_first = winapi.get_cursor_pos()
        self._log(f"已记录备战区区域第 1 个角：屏幕 ({self._bench_calib_first[0]}, {self._bench_calib_first[1]})。")
        self._set_tip("备战区区域 2/2 · 3 秒后记录对角")
        self._start_countdown("备战区区域 2/2", "记录对角", 3, self._calibrate_bench_second_corner)

    def _calibrate_bench_second_corner(self) -> None:
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None:
            return
        if self._bench_calib_first is None:
            return
        x1, y1 = self._bench_calib_first
        x2, y2 = winapi.get_cursor_pos()
        l, t, w, h = core.normalize_rect(x1 - origin[0], y1 - origin[1],
                                         x2 - origin[0], y2 - origin[1])
        if w < 4 or h < 4:
            messagebox.showwarning("备战区区域太小", "两次记录的点太靠近，请重新标定。", parent=self.root)
            return
        self._show_region_preview_confirm(
            "备战区区域", self.var_bench_region, (l, t, w, h), origin, self._calibrate_bench_region,
        )

    def _clear_bench_region(self) -> None:
        if self._is_busy_ui():
            return
        self.var_bench_region.set("")
        self._log("已清除备战区区域。")
        self._save_config_silent()

    def _calibrate_coin_region(self) -> None:
        if self._is_busy_ui():
            return
        self._log("标定装备槽区域：3 秒内把鼠标停在装备槽（5 个金币位置）的一个角…")
        self._start_countdown("装备槽区域 1/2", "记录第 1 个角", 3, self._calibrate_coin_first_corner)

    def _calibrate_coin_first_corner(self) -> None:
        self._coin_calib_first = winapi.get_cursor_pos()
        self._log(f"已记录装备槽区域第 1 个角：屏幕 ({self._coin_calib_first[0]}, {self._coin_calib_first[1]})。")
        self._set_tip("装备槽区域 2/2 · 3 秒后记录对角")
        self._start_countdown("装备槽区域 2/2", "记录对角", 3, self._calibrate_coin_second_corner)

    def _calibrate_coin_second_corner(self) -> None:
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None or self._coin_calib_first is None:
            return
        x1, y1 = self._coin_calib_first
        x2, y2 = winapi.get_cursor_pos()
        l, t, w, h = core.normalize_rect(x1 - origin[0], y1 - origin[1],
                                         x2 - origin[0], y2 - origin[1])
        if w < 4 or h < 4:
            messagebox.showwarning("装备槽区域太小", "两次记录的点太靠近，请重新标定。", parent=self.root)
            return
        self._show_region_preview_confirm(
            "装备槽区域", self.var_coin_region, (l, t, w, h), origin, self._calibrate_coin_region,
        )

    def _clear_coin_region(self) -> None:
        if self._is_busy_ui():
            return
        self.var_coin_region.set("")
        self._log("已清除装备槽区域。")
        self._save_config_silent()

    def _preview_detection_region(self) -> None:
        self._preview_region_field("检测区域", self.var_region, self._calibrate_region)

    def _preview_bench_region(self) -> None:
        self._preview_region_field("备战区区域", self.var_bench_region, self._calibrate_bench_region)

    def _preview_coin_region(self) -> None:
        self._preview_region_field("装备槽区域", self.var_coin_region, self._calibrate_coin_region)

    def _calibrate_money_region(self) -> None:
        if self._is_busy_ui():
            return
        self._log("标定资金数字区域：3 秒内把鼠标停在右下角金色数字（如 47）的一个角…（只框数字，不要框左边的菱形图标）")
        self._start_countdown("资金数字区域 1/2", "记录第 1 个角", 3, self._calibrate_money_first_corner)

    def _calibrate_money_first_corner(self) -> None:
        self._money_calib_first = winapi.get_cursor_pos()
        self._log(f"已记录资金数字区域第 1 个角：屏幕 ({self._money_calib_first[0]}, {self._money_calib_first[1]})。")
        self._set_tip("资金数字区域 2/2 · 3 秒后记录对角")
        self._start_countdown("资金数字区域 2/2", "记录对角", 3, self._calibrate_money_second_corner)

    def _calibrate_money_second_corner(self) -> None:
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None or self._money_calib_first is None:
            return
        x1, y1 = self._money_calib_first
        x2, y2 = winapi.get_cursor_pos()
        l, t, w, h = core.normalize_rect(x1 - origin[0], y1 - origin[1],
                                         x2 - origin[0], y2 - origin[1])
        if w < 4 or h < 4:
            messagebox.showwarning("资金数字区域太小", "两次记录的点太靠近，请重新标定。", parent=self.root)
            return
        self._show_region_preview_confirm(
            "资金数字区域", self.var_money_region, (l, t, w, h), origin, self._calibrate_money_region,
        )

    def _clear_money_region(self) -> None:
        if self._is_busy_ui():
            return
        self.var_money_region.set("")
        self._log("已清除资金数字区域。")
        self._save_config_silent()

    def _preview_money_region(self) -> None:
        self._preview_region_field("资金数字区域", self.var_money_region, self._calibrate_money_region)

    def _test_money_reading(self) -> None:
        if self._is_busy_ui():
            return
        text = self.var_money_region.get().strip()
        if not text:
            messagebox.showinfo("还没有标定", "还没有资金数字区域，请先点「标定」。", parent=self.root)
            return
        try:
            l, t, w, h = core.parse_region_text(text)
        except Exception as exc:
            messagebox.showwarning("区域格式不对", str(exc), parent=self.root)
            return
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None:
            return
        ocr_error = ""
        try:
            shot = ImageGrab.grab(bbox=(origin[0] + l, origin[1] + t,
                                         origin[0] + l + w, origin[1] + t + h), all_screens=True)
            shot_rgb = np.ascontiguousarray(np.asarray(shot.convert("RGB"), dtype=np.uint8))
            from maa_money_ocr import MaaMoneyOCR
            reader = MaaMoneyOCR(self.var_target.get().strip() or "明日方舟")
            res = reader.read_money(shot_rgb)
            if res is None:
                ocr_error = reader.last_error or "MaaOCR 没有给出可信数字"
        except Exception as exc:
            messagebox.showwarning("MaaOCR 资金读数失败", str(exc), parent=self.root)
            return
        if res is None:
            self._log(f"测试读资金（MaaOCR）：没有读出来（{ocr_error}）。请只框住金色数字本身（如 47），不要框菱形图标、边框或下方的字。")
            messagebox.showinfo(
                "MaaOCR 没读到资金",
                f"MaaOCR 没有识别到可信的资金数字：{ocr_error}\n请检查：\n"
                "1) 只框住金色数字本身（例如 47）；\n"
                "2) 现在游戏画面里资金数字是否清楚可见；\n"
                "3) 可以点「预览」确认框到的截图。",
                parent=self.root,
            )
            return
        self._log(f"测试读资金（MaaOCR）：读到 {res[0]}（置信度 {res[1]:.3f}）")
        messagebox.showinfo("资金读数测试", f"读到资金：{res[0]}", parent=self.root)

    def _preview_region_field(self, label: str, var: tk.StringVar, redo) -> None:
        if self._is_busy_ui():
            return
        text = var.get().strip()
        if not text:
            messagebox.showinfo("还没有标定", f"还没有{label}，请先点「标定」。", parent=self.root)
            return
        try:
            rect = core.parse_region_text(text)
        except Exception as exc:
            messagebox.showwarning("区域格式不对", str(exc), parent=self.root)
            return
        origin = self._get_origin_or_zero(warn_missing=True)
        if origin is None:
            return
        self._show_region_preview_confirm(label, var, rect, origin, redo)

    def _show_region_preview_confirm(self, label: str, var: tk.StringVar,
                                     rect: tuple[int, int, int, int],
                                     origin: tuple[int, int], redo_callback) -> None:
        """标定出两个角后，先显示这个区域的截图；确认正确才写入设置。"""
        l, t, w, h = rect
        frame = "窗口相对坐标" if self.var_relative.get() else "屏幕坐标"
        left, top_abs = origin[0] + l, origin[1] + t
        try:
            shot = ImageGrab.grab(bbox=(left, top_abs, left + w, top_abs + h), all_screens=True)
            display = shot.copy()
            max_w, max_h = self.px(640), self.px(260)
            scale = min(1.0, max_w / max(1, display.width), max_h / max(1, display.height))
            if scale < 1.0:
                display = display.resize(
                    (max(1, int(display.width * scale)), max(1, int(display.height * scale))),
                    Image.LANCZOS,
                )
        except Exception as exc:
            messagebox.showwarning(
                "无法预览区域", f"截图失败，未使用本次标定结果：\n{exc}", parent=self.root,
            )
            return

        win = tk.Toplevel(self.root)
        win.title(f"{label}预览")
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        try:
            win.transient(self.root)
        except Exception:
            pass
        tk.Label(
            win, text=f"{label}预览（{frame}）", bg=BG, fg=TEXT,
            font=self.f_body_bold, anchor="w",
        ).pack(fill="x", padx=self.px(12), pady=(self.px(10), self.px(2)))
        tk.Label(
            win, text=f"left={l}, top={t}, width={w}, height={h}", bg=BG, fg=MUTED,
            font=self.f_small, anchor="w",
        ).pack(fill="x", padx=self.px(12), pady=(0, self.px(6)))
        photo = ImageTk.PhotoImage(display)
        win._preview_photo = photo   # 防止 PhotoImage 被回收
        tk.Label(win, image=photo, bg="#111111", borderwidth=1, relief="solid").pack(
            padx=self.px(12), pady=(0, self.px(8)),
        )
        tk.Label(
            win, text="上面的截图就是当前框出的区域；确认正确再使用，否则重新标定。",
            bg=BG, fg=MUTED, font=self.f_small, anchor="w",
        ).pack(fill="x", padx=self.px(12), pady=(0, self.px(8)))

        buttons = tk.Frame(win, bg=BG)
        buttons.pack(fill="x", padx=self.px(12), pady=(0, self.px(12)))
        choice = {"value": "cancel"}

        def pick(value: str) -> None:
            choice["value"] = value
            try:
                win.grab_release()
            except Exception:
                pass
            win.destroy()

        self._button(buttons, "重新标定", lambda: pick("redo"), small=True, padx=10, pady=4).pack(
            side="right", padx=(self.px(6), 0),
        )
        self._button(buttons, "取消", lambda: pick("cancel"), small=True, padx=10, pady=4).pack(
            side="right", padx=(self.px(6), 0),
        )
        self._button(buttons, "✓ 使用此区域", lambda: pick("use"), kind="primary", small=True,
                     padx=12, pady=4).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", lambda: pick("cancel"))
        win.update_idletasks()
        ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
        tx = max(0, (win.winfo_screenwidth() - ww) // 2)
        ty = max(0, (win.winfo_screenheight() - wh) // 2 - self.px(30))
        win.geometry(f"+{tx}+{ty}")
        try:
            win.grab_set()
            win.focus_force()
        except Exception:
            pass
        win.wait_window()

        if choice["value"] == "use":
            var.set(core.format_region_text(l, t, w, h))
            self._log(f"已确认{label}（{frame}）：left={l}, top={t}, width={w}, height={h}")
            self._save_config_silent()
        elif choice["value"] == "redo":
            self._log(f"重新标定{label}。")
            redo_callback()
        else:
            self._log(f"未采用本次{label}标定结果，保留原设置。")

    # ------------------------------------------------------------------
    # 交互式截屏添加模板
    # ------------------------------------------------------------------
    def _capture_template(self, kind: str = "operator") -> None:
        self._begin_capture(None, kind=kind)

    def _begin_capture(self, body_index: Optional[int], kind: str = "operator") -> None:
        if self._is_busy_ui() or self._capture_overlay is not None:
            return
        self._capture_body_index = body_index
        self._capture_kind = (kind if kind in ("operator", "equipment", "reward_exclude", "coin")
                              else "operator")
        self._cancel_countdown(quiet=True)
        self.root.withdraw()
        self.root.after(350, self._show_capture_overlay)

    def _show_capture_overlay(self) -> None:
        try:
            left, top, w, h = winapi.get_virtual_screen_rect()
            self._capture_origin = (left, top)
            shot = ImageGrab.grab(bbox=(left, top, left + w, top + h), all_screens=True)
            self._capture_shot = shot
            overlay = tk.Toplevel(self.root)
            self._capture_overlay = overlay
            overlay.overrideredirect(True)
            overlay.attributes("-topmost", True)
            overlay.geometry(f"{shot.width}x{shot.height}+{left}+{top}")
            overlay.configure(bg="black")
            canvas = tk.Canvas(overlay, width=shot.width, height=shot.height,
                               highlightthickness=0, bd=0, cursor="crosshair")
            canvas.pack(fill="both", expand=True)
            self._capture_photo = ImageTk.PhotoImage(shot)
            self._capture_canvas = canvas
            canvas.create_image(0, 0, anchor="nw", image=self._capture_photo)

            # 顶部操作提示
            if self._capture_body_index is None and self._capture_kind == "equipment":
                hint = "拖动框选装备图像（例如商店最左边的驮兽储蓄罐卡片）    松开保存    Esc 取消"
            elif self._capture_body_index is None and self._capture_kind == "reward_exclude":
                hint = "拖动框选领奖时要排除的干员（框干员头像/名字一带，别带数字）    松开保存    Esc 取消"
            elif self._capture_body_index is None and self._capture_kind == "coin":
                hint = "拖动框选装备槽里的盟约之币图标（只框金币本体；建议再截另一帧作备用）    Esc 取消"
            elif self._capture_body_index is None:
                hint = "拖动框选干员图像（例如商店里的逻各斯卡片）    松开鼠标保存    Esc / 右键取消"
            else:
                hint = ("拖动框选干员本体（备战区里的角色，尽量框上身上半部分；"
                        "不要带等级数字/金币）    松开保存    Esc 取消")
            try:
                tw = self.px(520)
                th = self.px(32)
                cx = max(0, (shot.width - tw) // 2)
                canvas.create_rectangle(cx, self.px(10), cx + tw, self.px(10) + th,
                                        fill="#0f172a", outline="#ffffff", width=1, tags="__hint")
                canvas.create_text(cx + tw // 2, self.px(10) + th // 2, text=hint,
                                   fill="#ffffff", font=self.f_body, tags="__hint")
            except Exception:
                pass

            self._capture_start = None
            self._capture_rect_id = None
            self._capture_size_id = None
            canvas.bind("<ButtonPress-1>", self._capture_press)
            canvas.bind("<B1-Motion>", self._capture_drag)
            canvas.bind("<ButtonRelease-1>", self._capture_release)
            overlay.bind("<Escape>", lambda _e: self._cancel_capture_overlay())
            overlay.bind("<ButtonRelease-3>", lambda _e: self._cancel_capture_overlay())
            overlay.update_idletasks()
            overlay.focus_force()
            overlay.lift()
            try:
                overlay.grab_set()
            except Exception:
                pass
        except Exception as exc:
            self._restore_after_capture()
            messagebox.showwarning("截屏失败", f"无法截取屏幕：\n{exc}", parent=self.root)

    def _capture_press(self, event) -> None:
        canvas = self._capture_canvas
        self._capture_start = (int(event.x), int(event.y))
        if self._capture_rect_id is not None:
            canvas.delete(self._capture_rect_id)
        if self._capture_size_id is not None:
            canvas.delete(self._capture_size_id)
        self._capture_rect_id = canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="#5aa2ff", width=max(2, self.px(2))
        )
        self._capture_size_id = canvas.create_text(
            event.x + self.px(6), event.y + self.px(16), anchor="w",
            text="", fill="#ffffff", font=self.f_small,
        )
        canvas.tag_raise(self._capture_size_id)

    def _capture_drag(self, event) -> None:
        if self._capture_start is None or self._capture_rect_id is None:
            return
        x0, y0 = self._capture_start
        canvas = self._capture_canvas
        canvas.coords(self._capture_rect_id, x0, y0, event.x, event.y)
        w, h = abs(event.x - x0), abs(event.y - y0)
        if self._capture_size_id is not None:
            canvas.coords(self._capture_size_id, min(x0, event.x) + self.px(4), min(y0, event.y) + self.px(12))
            canvas.itemconfigure(self._capture_size_id, text=f"{w} × {h}")

    def _capture_release(self, event) -> None:
        if self._capture_start is None:
            return
        x0, y0 = self._capture_start
        x1, y1 = int(event.x), int(event.y)
        left, right = sorted((x0, x1))
        top, bottom = sorted((y0, y1))
        w, h = right - left, bottom - top
        if w < 6 or h < 6:
            return
        shot = self._capture_shot
        if shot is None:
            return
        try:
            crop = shot.crop((left, top, right, bottom))
            self.templates_dir.mkdir(parents=True, exist_ok=True)
            name = f"模板_{time.strftime('%Y%m%d_%H%M%S')}.png"
            dest = self.templates_dir / name
            i = 2
            while dest.exists():
                dest = self.templates_dir / f"模板_{time.strftime('%Y%m%d_%H%M%S')}_{i}.png"
                i += 1
            crop.save(dest, format="PNG")
        except Exception as exc:
            self._capture_body_index = None
            self._capture_kind = "operator"
            self._restore_after_capture()
            messagebox.showwarning("保存模板失败", str(exc), parent=self.root)
            return
        body_index = self._capture_body_index
        capture_kind = self._capture_kind
        self._capture_body_index = None
        self._capture_kind = "operator"
        self._restore_after_capture()
        if body_index is None:
            if capture_kind == "coin":
                self._add_coin_template_paths([dest], copy=False)
            elif capture_kind == "reward_exclude":
                self._add_reward_exclude_paths([dest], copy=False)
            else:
                self._add_template_paths([dest], copy=False, kind=capture_kind)
        else:
            self._set_template_body(body_index, dest, copy=False)

    def _cancel_capture_overlay(self) -> None:
        self._capture_body_index = None
        self._capture_kind = "operator"
        self._restore_after_capture()
        self._log("已取消截屏。")

    def _restore_after_capture(self) -> None:
        overlay = self._capture_overlay
        self._capture_overlay = None
        if overlay is not None:
            try:
                overlay.grab_release()
            except Exception:
                pass
            try:
                overlay.destroy()
            except Exception:
                pass
        self._capture_photo = None
        self._capture_shot = None
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 启动 / 停止
    # ------------------------------------------------------------------
    def _relaunch_as_admin(self) -> bool:
        """通过 ShellExecuteW 的 runas 动作请求 UAC 重启当前工具。"""
        if getattr(sys, "frozen", False):
            executable = sys.executable
            args = sys.argv[1:]
        else:
            executable = sys.executable
            args = sys.argv
        params = subprocess.list2cmdline([str(a) for a in args])
        return winapi.shell_execute_runas(executable, params, str(self.base_dir))

    def _offer_admin_restart(self, title: str) -> bool:
        """目标游戏比当前进程权限高时，询问用户是否用 UAC 自动重启。

        Windows 的 UIPI 安全边界不允许普通权限进程向管理员进程注入模拟输入；
        这不是换一个发送鼠标 API 就能可靠绕过的。能做的稳妥改进是：
        普通双击也能发现权限不一致，并让用户“一键”通过 UAC 重启，不再需要
        自己判断该双击哪个 bat。返回 True 表示已经发起并准备关闭当前窗口。
        """
        if self._elevation_relaunching:
            return False
        self._elevation_prompt_count += 1
        self._log(
            f"权限检查：目标窗口「{title}」权限高于当前工具（通常是管理员运行）。"
            "Windows 会拦截普通权限程序向它发送模拟点击/按键。"
        )
        answer = messagebox.askyesno(
            "需要管理员权限",
            "检测到游戏以管理员身份运行，而工具当前是普通权限。\n\n"
            "Windows 会阻止普通权限程序向管理员游戏发送鼠标点击、拖拽和按键，"
            "可能表现为“显示运行中但完全不动”。\n\n"
            "点「是」：现在以管理员身份重新启动工具（会弹 UAC 确认）。\n"
            "点「否」：留在当前窗口；之后可关闭它，再双击同目录的「以管理员身份启动.bat」。\n\n"
            "如果游戏其实不是管理员运行，点「否」后重试或反馈日志即可。",
            parent=self.root,
        )
        if not answer:
            self._log("权限检查：未以管理员身份重启；普通权限下可能无法向管理员游戏发送点击。")
            return False
        self._elevation_relaunching = True
        if self._relaunch_as_admin():
            self._log("正在以管理员身份重新启动工具，请在 UAC 窗口点「是」…")
            # 新的提权实例由 ShellExecuteW 启动；关闭当前普通权限窗口，避免两个实例并存。
            self._on_close()
            return True
        self._elevation_relaunching = False
        messagebox.showwarning(
            "管理员启动失败",
            "没有成功请求管理员权限（可能取消了 UAC）。\n\n"
            "请关闭工具后，右键同目录的「以管理员身份启动.bat」→ 以管理员身份运行，"
            "或者直接右键「卫戍自动倒转助手.exe」→ 以管理员身份运行。",
            parent=self.root,
        )
        return False

    def _check_elevation_on_startup(self) -> None:
        try:
            if self._closing or self._elevation_relaunching:
                return
            title = self.var_target.get().strip()
            if title and winapi.target_requires_elevation(title):
                self._offer_admin_restart(title)
        except Exception:
            # 权限探测是增强提示，不能让一个探测失败把正常启动变成启动失败。
            pass

    def _start_clicking(self) -> None:
        if self._closing:
            return
        if self.engine is not None and self.engine.is_alive():
            return
        if self._capture_overlay is not None:
            return
        self._cancel_countdown(quiet=True)
        if self._hotkey_capture is not None:
            self._cancel_hotkey_capture()
        try:
            cfg = self._read_config_from_ui()
            cfg.validate()
        except Exception as exc:
            self._set_tip(str(exc))
            messagebox.showwarning("还不能开始", str(exc), parent=self.root)
            return

        # 额外、友好的前置检查
        missing = [str(p) for i, p in enumerate(self.template_paths)
                   if self._is_template_enabled(i) and not p.exists()]
        if missing:
            msg = "以下识别图像不存在，请重新添加：\n" + "\n".join(Path(m).name for m in missing)
            messagebox.showwarning("还没有准备好", msg, parent=self.root)
            return
        missing_bodies = []
        for i in cfg.auto_sell_template_indices():
            body = cfg.template_bodies[i] if i < len(cfg.template_bodies) else ""
            if not body or not Path(body).is_file():
                missing_bodies.append(self._template_name_full(i))
        if missing_bodies:
            msg = ("以下已开启「买后立即卖」的模板找不到干员本体图片：\n"
                   + "\n".join(missing_bodies)
                   + "\n\n请在模板卡片上右键 →「截屏设置本体模板…」重新设置。")
            messagebox.showwarning("还没有准备好", msg, parent=self.root)
            return
        if cfg.relative_to_window:
            origin = winapi.get_client_origin(cfg.target_window)
            if origin is None:
                msg = (f"找不到标题包含「{cfg.target_window}」的窗口。\n\n"
                       "请先打开游戏窗口；或者选择正确的窗口标题；"
                       "也可以取消勾选「坐标相对目标窗口」并改用屏幕坐标。")
                messagebox.showwarning("还没有准备好", msg, parent=self.root)
                return
            size = winapi.get_client_size(cfg.target_window)
            problems = cfg.geometry_problems(*size) if size is not None else []
            if problems:
                msg = (
                    "当前游戏窗口尺寸和已标定的坐标对不上，继续点会点到其它窗口，已拒绝启动。\n\n"
                    + "\n".join("• " + x for x in problems)
                    + f"\n\n当前游戏客户区：{size[0]}×{size[1]}。\n"
                    "请先把游戏窗口恢复到调校时的尺寸（不要拖窗口边框/改分辨率），"
                    "或者重新标定除「连点位置」之外的所有区域。"
                )
                self._log("已拒绝启动：" + msg.replace("\n", " "))
                messagebox.showwarning("窗口大小与标定不一致", msg, parent=self.root)
                return
        if cfg.foreground_only and cfg.target_window.strip():
            if not winapi.is_foreground(cfg.target_window):
                # 这不是错误：引擎会等待窗口切到前台。这里只提醒一下。
                self._log(f"提示：目标窗口「{cfg.target_window}」当前不在前台，运行后会等待它激活。")

        # 普通权限不能向管理员窗口发送模拟输入（Windows UIPI）。
        # 与稳定版 v2.11.3 相同：如果权限不一致，先提示并支持一键 UAC 重启。
        if cfg.target_window.strip() and winapi.target_requires_elevation(cfg.target_window):
            if self._offer_admin_restart(cfg.target_window):
                return
            self._log("权限不足：未开始自动操作。请以管理员身份重新启动工具后再试。")
            messagebox.showwarning(
                "需要管理员权限",
                "游戏以管理员身份运行，而工具当前不是管理员，Windows 会拦截模拟点击。\n\n"
                "本次没有开始运行。请关闭工具，使用「以管理员身份启动.bat」重新打开。",
                parent=self.root,
            )
            return

        self._save_config_silent()
        self._set_running_ui(True)
        self._last_finished_state = None
        self._stop_requested = False
        self._engine_generation += 1
        gen = self._engine_generation
        # 【MaaFW实验分支】资金数字直接由 MaaOCR 读取，不再走旧数字模板。
        # 读取器延迟初始化；构造本身很轻，首次真正读资金时才加载 MaaFW/模型。
        money_ocr_reader = None
        try:
            from maa_money_ocr import MaaMoneyOCR
            def _on_maa_warmup(ok, error):
                if ok:
                    self.events.put(("log", "MaaOCR 后台预热完成，首次读资金无需再等模型加载。"))
                else:
                    self.events.put(("log", f"MaaOCR 后台预热失败：{error}"))
            money_ocr_reader = MaaMoneyOCR(cfg.target_window, on_warmup_done=_on_maa_warmup)
            self._log("MaaFW实验版：资金数字将由 MaaOCR 直接读取（不使用旧金色数字模板）")
            self._log("MaaFW实验版：商店牌将由 MaaOCR 按模板显示名识别（不再比较模板截图）")
            money_ocr_reader.start_warmup()
            self._log("MaaOCR 正在后台预热模型…")
        except Exception as exc:  # noqa: BLE001
            self._log(f"MaaOCR 加载失败，本次资金读不出来时不会自动买牌：{exc}")
        self.engine = Engine(
            cfg, self.backend,
            log_callback=lambda line: self.events.put(("log", line)),
            finished_callback=lambda: self.events.put(("finished", gen)),
            money_ocr_reader=money_ocr_reader,
            reward_ocr_reader=(money_ocr_reader.recognize_texts
                               if money_ocr_reader is not None else None),
            shop_ocr_reader=(money_ocr_reader.recognize_texts
                             if money_ocr_reader is not None else None),
            name=f"auto-clicker-engine-{gen}",
        )
        self.engine.start()

    def _stop_clicking(self, reason: str = "用户停止") -> None:
        eng = self.engine
        if eng is None or not eng.is_alive():
            return
        if self._stop_requested:
            return
        self._stop_requested = True
        self._log("正在停止…")
        eng.request_stop(reason)
        try:
            self.btn_stop.configure(state="disabled")
        except Exception:
            pass

    def _set_running_ui(self, running: bool) -> None:
        self.btn_start.configure(state="disabled" if running else "normal",
                                 bg=ACCENT if not running else "#9eb9f7")
        self.btn_stop.configure(state="normal" if running else "disabled")
        for w in self._config_widgets:
            try:
                w.configure(state="disabled" if running else "normal")
            except Exception:
                pass
        if self._hotkey_monitor:
            self._hotkey_monitor.enabled = True  # 热键不能停用，否则没法用热键停止

    def _on_engine_finished(self, generation: int) -> None:
        if generation != self._engine_generation:
            return
        eng = self.engine
        if eng is not None:
            try:
                eng.join(timeout=0.2)
            except Exception:
                pass
            self._last_finished_state = eng.snapshot()
        self.engine = None
        self._stop_requested = False
        self._set_running_ui(False)

    # ------------------------------------------------------------------
    # 事件循环
    # ------------------------------------------------------------------
    def _tick(self) -> None:
        if self._closing:
            return
        try:
            if self._hotkey_capture is not None and winapi.foreground_pid() != os.getpid():
                self._log("焦点已离开本窗口，已取消设置热键。")
                self._cancel_hotkey_capture()
            self._drain_events()
            self._update_status()
        except Exception:
            # 事件循环里不要崩：把错误记录到文件，继续运行
            try:
                (self.base_dir / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            except Exception:
                pass
        finally:
            if not self._closing:
                self._tick_job = self.root.after(60, self._tick)

    def _drain_events(self) -> None:
        for _ in range(200):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(str(payload))
            elif kind == "finished":
                self._on_engine_finished(int(payload))  # type: ignore[arg-type]
            elif kind == "hotkey":
                self._handle_hotkey(str(payload))

    def _handle_hotkey(self, kind: str) -> None:
        if self._capture_overlay is not None or self._hotkey_capture is not None:
            return
        if kind == "start":
            if self.engine is None or not self.engine.is_alive():
                self._start_clicking()
        elif kind == "stop":
            if self.engine is not None and self.engine.is_alive():
                self._stop_clicking("全局热键停止")

    def _update_status(self) -> None:
        eng = self.engine
        if eng is not None and eng.is_alive():
            st = eng.snapshot()
            secs = int(st.elapsed)
            mm, ss = divmod(max(0, secs), 60)
            money_suffix = f" · 资金 {st.funds}" if st.funds is not None else ""
            self.var_status.set(
                f"● 运行中 · 命中 {st.hits} 次 · {mm:02d}:{ss:02d} · 匹配 {st.score:.2f}{money_suffix}"
            )
            self.lbl_status.configure(fg=GREEN)
        elif self._stop_requested:
            self.var_status.set("● 正在停止…")
            self.lbl_status.configure(fg=GREEN)
        else:
            last = self._last_finished_state
            if last is not None and last.last_error:
                self.var_status.set(f"● 已停止（出错：{last.last_error}）")
                self.lbl_status.configure(fg=RED)
            elif last is not None and self._last_finished_state.hits > 0:
                self.var_status.set(f"○ 未运行 · 上次命中 {last.hits} 次")
                self.lbl_status.configure(fg=MUTED)
            else:
                self.var_status.set("○ 未运行")
                self.lbl_status.configure(fg=MUTED)

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def _append_log(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        formatted = f"[{ts}] {line}"
        # Keep the complete session history for export; the on-screen box only shows the latest ~500 lines.
        self._log_history.append(formatted)
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", formatted + "\n")
            # 只保留最近 500 行
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 520:
                self.log_text.delete("1.0", f"{line_count - 500}.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _log(self, message: str) -> None:
        self._append_log(message)

    def _export_log(self) -> None:
        """把本次启动以来的完整运行日志另存为 UTF-8 文本，方便反馈问题。"""
        default_name = f"卫戍自动倒转助手_运行日志_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        initial_dir = self.base_dir / "logs"
        try:
            initial_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            initial_dir = self.base_dir
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="导出运行日志",
            initialdir=str(initial_dir),
            initialfile=default_name,
            defaultextension=".txt",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        lines = list(self._log_history)
        exported_at = time.strftime("%Y-%m-%d %H:%M:%S")
        body = "\n".join(lines)
        text = (
            f"卫戍自动倒转助手 {core.EDITION} v{VERSION} 运行日志\n"
            f"导出时间：{exported_at}\n"
            f"本次启动以来共 {len(lines)} 行\n"
            + "=" * 56 + "\n"
            + body
            + ("\n" if body else "")
        )
        try:
            Path(path).write_text(text, encoding="utf-8-sig")
        except Exception as exc:  # noqa: BLE001 - show the real filesystem error to the user
            self._log(f"导出运行日志失败：{exc}")
            messagebox.showerror("导出日志失败", f"没能保存日志文件：\n{exc}", parent=self.root)
            return
        self._log(f"运行日志已导出（{len(lines)} 行）：{path}")
        messagebox.showinfo("日志已导出", f"已导出 {len(lines)} 行运行日志：\n{path}", parent=self.root)

    # ------------------------------------------------------------------
    # 键盘 / 事件绑定 / 配置更新事件
    # ------------------------------------------------------------------
    def _setup_bindings(self) -> None:
        self.root.bind_all("<KeyPress>", self._on_global_key_press, add="+")
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.root.bind_all("<Button-1>", self._on_any_click, add="+")
        # 用户在输入框里改完参数、点别处时顺手保存
        for var in (self.var_click_x, self.var_click_y, self.var_click_interval,
                    self.var_detect_interval, self.var_after_trigger,
                    self.var_hit_clicks, self.var_verify_delay,
                    self.var_offset_x, self.var_offset_y, self.var_region,
                    self.var_bench_region, self.var_coin_region, self.var_sell_key,
                    self.var_target):
            var.trace_add("write", self._schedule_save)
        for var in (self.var_relative, self.var_foreground_only, self.var_corner_stop,
                    self.var_single_trigger, self.var_verify_click, self.var_stop_on_error,
                    self.var_coin_sell_use_drag, self.var_reward_enabled,
                    self.var_reward_auto_sell):
            var.trace_add("write", self._schedule_save)

    def _schedule_save(self, *_args) -> None:
        # 防抖：不要每输入一个字符就写一次磁盘
        if getattr(self, "_save_job", None):
            try:
                self.root.after_cancel(self._save_job)
            except Exception:
                pass
        try:
            self._save_job = self.root.after(500, self._flush_scheduled_save)
        except Exception:
            self._save_job = None

    def _flush_scheduled_save(self) -> None:
        self._save_job = None
        if not self._closing:
            self._save_config_silent()

    def _on_any_click(self, event):
        if self._hotkey_capture is not None:
            expected = self.btn_hotkey_start if self._hotkey_capture == "start" else self.btn_hotkey_stop
            if event.widget is not expected:
                self._log("已取消设置热键。")
                self._cancel_hotkey_capture()
        return None

    def _on_global_key_press(self, event):
        if self._hotkey_capture is not None:
            if self._handle_hotkey_capture_key(event):
                return "break"
            return None
        if event.keysym == "Escape" and (self._countdown is not None):
            self._cancel_countdown()
            return "break"
        return None

    def _on_mousewheel(self, event):
        try:
            first, last = self.scroll_canvas.yview()
            if first <= 0.0 and last >= 1.0:
                return
            delta = int(-event.delta / 120)
            if delta:
                self.scroll_canvas.yview_scroll(delta * 2, "units")
        except Exception:
            pass

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self._cancel_countdown(quiet=True)
        except Exception:
            pass
        try:
            if self._capture_overlay is not None:
                self._restore_after_capture()
        except Exception:
            pass
        try:
            if self._hotkey_monitor:
                self._hotkey_monitor.enabled = False
                self._hotkey_monitor.stop()
        except Exception:
            pass
        try:
            if self._hotkey_capture is not None:
                self._hotkey_capture = None
        except Exception:
            pass
        self._save_config_silent()
        eng = self.engine
        if eng is not None and eng.is_alive():
            try:
                eng.request_stop("关闭程序")
                eng.join(timeout=1.5)
            except Exception:
                pass
        for job_attr in ("_tick_job", "_save_job", "_countdown_job"):
            job = getattr(self, job_attr, None)
            if job:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        try:
            self.root.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _maa_frozen_selftest() -> int:
    """实验版打包自检：不创建GUI、不点击，验证冻结后的MaaOCR读资金、奖励名、商店牌名。"""
    out_path = Path(os.environ.get("MAAFW_SELFTEST_OUT") or
                    str(app_dir() / "maa_selftest_result.txt"))
    try:
        from maa_money_ocr import MaaMoneyOCR
        bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        sample = bundle_root / "maafw_lab" / "samples" / "full_64.jpg"
        frame = np.asarray(Image.open(sample).convert("RGB"))
        shot = np.ascontiguousarray(frame[800:855, 1770:1860])
        hwnd = next(h for h, _title in winapi.enum_visible_windows())
        reader = MaaMoneyOCR(hwnd=hwnd)
        t0 = time.perf_counter()
        reader.start_warmup()
        start_ms = (time.perf_counter() - t0) * 1000.0
        warm = reader.wait_ready(30.0)
        got = reader.read_money(shot)
        reward_path = bundle_root / "maafw_lab" / "samples" / "reward_none_region.jpg"
        reward = np.ascontiguousarray(np.asarray(Image.open(reward_path).convert("RGB")))
        reward_hits = reader.recognize_texts(reward)
        expected_names = {"酒神", "帕拉斯", "史尔特尔"}
        recognized = sorted({text for text, score, _box in reward_hits
                             if score >= core.REWARD_OCR_NAME_MIN_CONFIDENCE
                             and text in expected_names})
        reward_names_ok = set(recognized) == expected_names
        shop_hits = reader.recognize_texts(np.ascontiguousarray(frame[970:1065, :]))
        shop_labels = ["寻呼模块", "凯瑟琳", "Miss.Christine", "迷迭香", "风絮", "妮芙", "远见"]
        shop_results = core.match_shop_ocr_cards(shop_hits, shop_labels)
        shop_matched = [(shop_labels[i], r.ocr_text, r.score)
                        for i, r in enumerate(shop_results) if r.template_index >= 0]
        shop_expected = shop_labels[:-1]
        shop_names_ok = ([x[0] for x in shop_matched] == shop_expected)
        shop_matched_text = [{name: text, "conf": round(score, 3)}
                             for name, text, score in shop_matched]
        single_char_ok = (core.match_shop_ocr_cards(
            [("锏", 0.694, (1534, 259, 34, 35)),
             ("CLOsURE × s0PL", 0.858, (1542, 309, 101, 26))], ["锏"])[0].template_index == 0)
        ctx_hits = [
            ("卡西米尔", 0.999, (1495, 163, 141, 33)),
            ("谢拉格", 1.0, (1495, 194, 118, 35)),
            ("梁莱塔尼亚", 0.821, (1495, 227, 142, 35)),
            ("铜", 0.582, (1546, 272, 35, 37)),
        ]
        ctx_res = core.match_shop_ocr_cards(
            ctx_hits, ["锏"], template_keywords=["卡西米尔,谢拉格,莱塔尼亚"])[0]
        context_keywords_ok = (ctx_res.template_index >= 0 and ctx_res.ocr_source == "context"
                               and ctx_res.ocr_text == "铜" and ctx_res.center == (1563, 290))
        selection_guard_ok = (
            core.classify_selected_operator_ocr(
                [("米", .8, (24, 50, 20, 30)), ("ESC", .99, (24, 170, 60, 30))],
                "锏", 300, 300)[0] == "none"
            and core.classify_selected_operator_ocr(
                [("华法琳", 1.0, (24, 50, 100, 30)), ("出售", 1.0, (130, 90, 70, 28))],
                "锏", 300, 300)[0] == "wrong_operator"
            and core.classify_selected_operator_ocr(
                [("锏", .99, (24, 50, 100, 30)), ("出售", 1.0, (130, 90, 70, 28))],
                "锏", 300, 300)[0] == "expected"
            and core.classify_selected_operator_ocr(
                [("谢拉格", .99, (24, 50, 100, 30)), ("出售", 1.0, (130, 90, 70, 28))],
                "锏", 300, 300, "卡西米尔,谢拉格,莱塔尼亚")[0] == "keyword_only"
        )
        probe_cfg = core.ClickerConfig(
            relative_to_window=True, target_window="MockGame",
            click_x=300, click_y=100, region_left=0, region_top=0,
            region_width=300, region_height=300,
        )
        pointer_safety_ok = (bool(probe_cfg.geometry_problems(300, 300))
                             and probe_cfg.geometry_problems(400, 300) == [])
        _before = np.zeros((160, 600, 3), dtype=np.uint8)
        _after = _before.copy()
        _after[35:135, 220:320] = 220
        _ambiguous = _after.copy()
        _ambiguous[35:135, 430:530] = 180
        _reward_candidate = core.find_reward_operator_candidate(_before, _after)
        _reward_visible_names = core.map_reward_ocr_visible_names(
            [(1102, 29), (1397, 29), (1692, 29)],
            [("A阿戈尔", 0.871, (905, 235, 114, 34)),
             ("克莱门莎", 1.0, (950, 279, 129, 35)),
             ("缪尔赛思", 0.998, (1242, 273, 133, 44)),
             ("史尔特尔", 1.0, (1542, 279, 125, 35))],
        )
        _reward_visible_with_trait = core.map_reward_ocr_visible_names(
            [(1325, 956), (1620, 956), (1915, 956)],
            [("派坚守", 0.954, (1122, 1160, 97, 36)),
             ("机械师", 0.945, (1168, 1200, 107, 46)),
             ("史尔特尔", 0.999, (1468, 1203, 132, 43)),
             ("耀骑士临光", 0.999, (1763, 1203, 161, 43))],
        )
        _reward_keyword_names = core.map_reward_ocr_keyword_names(
            [(1119, 41), (1414, 42), (1709, 42)],
            [("卡西米尔", 0.999, (990, 163, 141, 33)),
             ("谢拉格", 1.0, (995, 194, 118, 35)),
             ("梁莱塔尼亚", 0.821, (989, 227, 142, 35)),
             ("铜", 0.92, (1038, 292, 39, 37)),
             ("帕拉斯", 0.996, (1263, 289, 101, 39)),
             ("史尔特尔", 1.0, (1561, 291, 127, 37))],
            [("锏", "卡西米尔, 谢拉格, 莱塔尼亚")],
        )
        reward_auto_sell_ok = (
            core.analyze_reward_bench_change(_before, _after).kind == "changed"
            and core.analyze_reward_bench_change(_before, _ambiguous).kind == "ambiguous"
            and _reward_candidate.kind == "candidate"
            and 220 <= _reward_candidate.x < 320
            and [x[0] if x else None for x in _reward_visible_names]
            == ["克莱门莎", "缪尔赛思", "史尔特尔"]
            and core.same_reward_operator_name("械师", "机械师")
            and not core.same_reward_operator_name("械师", "诗怀雅")
            and (_reward_visible_with_trait[0] or ("", 0))[0] == "机械师"
            and core.operator_title_ocr_close("缪尔赛思", "膠尔赛思")
            and not core.operator_title_ocr_close("史尔特尔", "缪尔赛思")
            and (_reward_keyword_names[0] or ("", 0, ""))[0] == "锏"
            and (_reward_keyword_names[1] is None and _reward_keyword_names[2] is None)
            and issubclass(core.CoinUseIncomplete, RuntimeError)
        )
        text = (f"OK={got is not None}\nvalue={got[0] if got else None}\n"
                f"confidence={got[1] if got else None}\nlast_error={reader.last_error}\n"
                f"version={core.VERSION}\nruntime={reader.runtime_dir}\n"
                f"warmup_ready={warm}\nstart_warmup_ms={start_ms:.1f}\n"
                f"reward_names_ok={reward_names_ok}\n"
                f"reward_expected={sorted(expected_names)}\n"
                f"reward_recognized={recognized}\n"
                f"shop_names_ok={shop_names_ok}\n"
                f"shop_expected={shop_expected}\n"
                f"shop_matched={shop_matched_text}\n"
                f"single_char_ocr_ok={single_char_ok}\n"
                f"context_keywords_ok={context_keywords_ok}\n"
                f"selection_guard_ok={selection_guard_ok}\n"
                f"pointer_safety_ok={pointer_safety_ok}\n"
                f"reward_auto_sell_ok={reward_auto_sell_ok}\n")
        out_path.write_text(text, encoding="utf-8")
        return 0 if (got is not None and reward_names_ok and shop_names_ok
                     and single_char_ok and context_keywords_ok and selection_guard_ok
                     and pointer_safety_ok and reward_auto_sell_ok) else 2
    except Exception:
        try:
            out_path.write_text("ERROR\n" + traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        return 1


def main() -> int:
    if "--maa-self-test" in sys.argv:
        return _maa_frozen_selftest()
    winapi.enable_dpi_awareness()
    try:
        root = tk.Tk()
        app = AutoClickerApp(root)
        smoke_ms = os.environ.get("AUTO_CLICKER_SMOKE_TEST_MS")
        if smoke_ms:
            # 打包 / 自动化测试用：启动片刻后自行关闭
            root.after(int(smoke_ms), app._on_close)
        root.mainloop()
        return 0
    except Exception:
        err = traceback.format_exc()
        try:
            (app_dir() / "error.log").write_text(err, encoding="utf-8")
        except Exception:
            pass
        try:
            messagebox.showerror(f"{core.APP_NAME} · 启动失败", err[-1800:])
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
