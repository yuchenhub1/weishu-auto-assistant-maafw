"""金币模板设置区的离线界面测试（真实隐藏Tk窗口；临时配置目录）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tkinter as tk

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 这些是离线界面测试，不能让自动权限提示真的弹出来等待用户点按钮。
os.environ.setdefault("AUTO_CLICKER_SKIP_ELEVATION_CHECK", "1")
import auto_clicker  # noqa: E402


class CoinTemplateSettingsTests(unittest.TestCase):
    def test_internal_reminder_requires_exact_operator_name_and_new_edition_title(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sample = ROOT / "assets" / "coin_templates" / "coin_6.png"
            with patch.object(auto_clicker, "app_dir", return_value=tmp):
                root = tk.Tk(); root.withdraw()
                try:
                    app = auto_clicker.AutoClickerApp(root)
                    self.assertEqual(root.title(), "卫戍自动倒转助手 实验版 v1.0.0")
                    warning = app.lbl_resolution_warning.cget("text")
                    self.assertIn("模板名字必须写对", warning)
                    self.assertIn("不能写昵称、简写、同音字或错字", warning)
                    self.assertIn("请勿随意重命名程序文件", warning)
                    template_warning = app.template_group_hints["operator"]
                    self.assertIn("显示名必须写对", template_warning.cget("text"))
                    self.assertIn("不能写昵称、简写、", template_warning.cget("text"))
                    self.assertIn("同音字或错字", template_warning.cget("text"))
                    # 不能依赖窗口宽度才换行：每句显式短行，即使字体/DPI变化也不会被右侧裁掉。
                    lines = template_warning.cget("text").splitlines()
                    self.assertEqual(len(lines), 4)
                    self.assertLessEqual(max(map(len, lines)), 12)
                    self.assertGreater(template_warning.cget("wraplength"), 0)
                    self.assertLessEqual(template_warning.winfo_reqwidth(),
                                         template_warning.cget("wraplength"))
                    self.assertEqual(app._add_template_paths([sample], copy=True, kind="operator"), 1)
                    with patch.object(auto_clicker.simpledialog, "askstring", return_value="诗怀雅") as ask:
                        app._rename_template(0)
                    self.assertIn("必须写正式名", ask.call_args.args[0])
                    self.assertIn("不能写昵称、简写、同音字或错字", ask.call_args.args[1])
                finally:
                    app._closing = True
                    root.destroy()

    def test_default_uses_builtins_custom_overrides_and_survives_reload(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sample = ROOT / "assets" / "coin_templates" / "coin_6.png"
            with patch.object(auto_clicker, "app_dir", return_value=tmp):
                root = tk.Tk(); root.withdraw()
                try:
                    app = auto_clicker.AutoClickerApp(root)
                    root.update_idletasks()
                    self.assertIn("1920×1080", app.lbl_resolution_warning.cget("text"))
                    self.assertFalse(hasattr(app, "chk_money_ocr_fallback"))
                    self.assertIn("MaaFramework OCR 直接读取", app.lbl_money_ocr_mode.cget("text"))
                    self.assertFalse(hasattr(app._read_config_from_ui(), "money_ocr_fallback"))
                    self.assertEqual(app.coin_custom_paths, [])
                    self.assertEqual(app.btn_coin_builtin.cget("state"), "disabled")
                    builtins = app._read_config_from_ui().coin_templates
                    self.assertGreaterEqual(len(builtins), 8)
                    self.assertTrue(all(Path(p).is_file() for p in builtins))
                    # 首次保存时，内置默认值不应写进 config.json。
                    self.assertTrue(app._save_config_silent())
                    raw = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
                    self.assertEqual(raw["coin_templates"], [])

                    self.assertEqual(app._add_coin_template_paths([sample], copy=True), 1)
                    root.update_idletasks()
                    self.assertEqual(len(app.coin_custom_paths), 1)
                    self.assertEqual(app._read_config_from_ui().coin_templates,
                                     [str(app.coin_custom_paths[0])])
                    raw = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
                    self.assertEqual(len(raw["coin_templates"]), 1)
                    self.assertFalse(Path(raw["coin_templates"][0]).is_absolute())
                    texts = [w.cget("text") for w in app.coin_template_list_frame.winfo_children()
                             if isinstance(w, tk.Label)]
                    self.assertTrue(any("已替换内置" in text for text in texts), texts)
                finally:
                    app._closing = True
                    root.destroy()

                # 重新启动：应恢复自定义模板，且仍然覆盖内置。
                root2 = tk.Tk(); root2.withdraw()
                try:
                    app2 = auto_clicker.AutoClickerApp(root2)
                    self.assertEqual(len(app2.coin_custom_paths), 1)
                    self.assertEqual(app2._read_config_from_ui().coin_templates,
                                     [str(app2.coin_custom_paths[0])])
                    app2._use_builtin_coin_templates()
                    active = app2._read_config_from_ui().coin_templates
                    self.assertGreaterEqual(len(active), 8)
                    raw = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
                    self.assertEqual(raw["coin_templates"], [])
                finally:
                    app2._closing = True
                    root2.destroy()

    def test_ocr_keywords_setting_persists_independently_from_template_name(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sample = ROOT / "assets" / "coin_templates" / "coin_6.png"
            with patch.object(auto_clicker, "app_dir", return_value=tmp):
                root = tk.Tk(); root.withdraw()
                try:
                    app = auto_clicker.AutoClickerApp(root)
                    self.assertEqual(app._add_template_paths([sample], copy=True, kind="operator"), 1)
                    with patch.object(auto_clicker.simpledialog, "askstring", return_value="锏"):
                        app._rename_template(0)
                    with patch.object(auto_clicker.simpledialog, "askstring",
                                      return_value="卡西米尔，谢拉格、莱塔尼亚；卡西米尔"):
                        app._set_template_ocr_keywords(0)
                    root.update_idletasks()
                    cfg = app._read_config_from_ui()
                    self.assertEqual(cfg.template_names, ["锏"])
                    self.assertEqual(cfg.template_ocr_keywords, ["卡西米尔, 谢拉格, 莱塔尼亚"])
                    self.assertIn("·盟", app._template_card_text(0))
                    self.assertTrue(app._save_config_silent())
                    raw = json.loads((tmp / "config.json").read_text(encoding="utf-8"))
                    self.assertEqual(raw["template_ocr_keywords"], ["卡西米尔, 谢拉格, 莱塔尼亚"])
                    self.assertEqual(raw["template_names"], ["锏"])
                finally:
                    app._closing = True
                    root.destroy()
                root2 = tk.Tk(); root2.withdraw()
                try:
                    app2 = auto_clicker.AutoClickerApp(root2)
                    self.assertEqual(app2._is_template_enabled(0), True)
                    self.assertEqual(app2._template_summary_text("operator").count("已启用"), 1)
                    self.assertEqual(app2._read_config_from_ui().template_ocr_keywords,
                                     ["卡西米尔, 谢拉格, 莱塔尼亚"])
                    self.assertEqual(app2._read_config_from_ui().template_names, ["锏"])
                    app2._remove_template_at(0)
                    self.assertEqual(app2.template_ocr_keywords, [])
                finally:
                    app2._closing = True
                    root2.destroy()


if __name__ == "__main__":
    unittest.main()
