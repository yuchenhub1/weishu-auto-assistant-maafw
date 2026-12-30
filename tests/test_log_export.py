"""导出运行日志按钮的离线测试：不弹真实对话框。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auto_clicker  # noqa: E402


class _DummyApp:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.root = object()
        self._log_history = ["[12:00:00] 程序已启动", "[12:00:05] 测试一行日志"]
        self.logged = []

    def _log(self, message: str) -> None:
        self.logged.append(message)


class LogExportTests(unittest.TestCase):
    def test_export_writes_full_history_as_utf8_bom_text(self):
        with tempfile.TemporaryDirectory() as d:
            dummy = _DummyApp(Path(d))
            target = Path(d) / "导出日志.txt"
            with patch.object(auto_clicker.filedialog, "asksaveasfilename", return_value=str(target)) as ask, \
                    patch.object(auto_clicker.messagebox, "showinfo") as showinfo, \
                    patch.object(auto_clicker.messagebox, "showerror") as showerror:
                auto_clicker.AutoClickerApp._export_log(dummy)
            ask.assert_called_once()
            self.assertEqual(ask.call_args.kwargs["title"], "导出运行日志")
            self.assertEqual(ask.call_args.kwargs["defaultextension"], ".txt")
            self.assertEqual(ask.call_args.kwargs["parent"], dummy.root)
            raw = target.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            text = raw.decode("utf-8-sig")
            self.assertIn("卫戍自动倒转助手 实验版 v1.0.1 运行日志", text)
            self.assertIn("本次启动以来共 2 行", text)
            self.assertIn("[12:00:00] 程序已启动", text)
            self.assertIn("[12:00:05] 测试一行日志", text)
            self.assertIn("运行日志已导出（2 行）", dummy.logged[-1])
            showinfo.assert_called_once()
            showerror.assert_not_called()

    def test_cancel_save_dialog_writes_nothing_or_logs_success(self):
        with tempfile.TemporaryDirectory() as d:
            dummy = _DummyApp(Path(d))
            with patch.object(auto_clicker.filedialog, "asksaveasfilename", return_value=""), \
                    patch.object(auto_clicker.messagebox, "showinfo") as showinfo:
                auto_clicker.AutoClickerApp._export_log(dummy)
            self.assertEqual(dummy.logged, [])
            showinfo.assert_not_called()

    def test_write_failure_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            dummy = _DummyApp(Path(d))
            # 把目录当成文件写，触发真实 OSError。
            with patch.object(auto_clicker.filedialog, "asksaveasfilename", return_value=str(Path(d))), \
                    patch.object(auto_clicker.messagebox, "showerror") as showerror:
                auto_clicker.AutoClickerApp._export_log(dummy)
            self.assertIn("导出运行日志失败", dummy.logged[-1])
            showerror.assert_called_once()


if __name__ == "__main__":
    unittest.main()
