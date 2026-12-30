"""v2.11.3 hotfix regressions: Windows CRLF launchers and the UIPI privilege prompt."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auto_clicker  # noqa: E402
import core  # noqa: E402
import winapi  # noqa: E402


class Hotfix2113Tests(unittest.TestCase):
    def test_source_batch_launchers_are_windows_crlf(self):
        self.assertEqual(core.VERSION, "1.0.2")
        self.assertEqual(core.EDITION, "实验版")
        for name in ("启动助手.bat", "以管理员身份启动.bat", "run_from_source.bat"):
            raw = (ROOT / name).read_bytes()
            self.assertGreater(raw.count(b"\r\n"), 0, name)
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), name)
            self.assertEqual(raw.count(b"\r"), raw.count(b"\r\n"), name)
            self.assertTrue(raw.startswith(b"@echo off\r\n"), name)
        self.assertIn("*.bat text eol=crlf", (ROOT / ".gitattributes").read_text(encoding="utf-8"))

    def test_current_process_elevation_probe_is_readable_boolean(self):
        self.assertIn(winapi.is_process_elevated(os.getpid()), (True, False))
        self.assertIsInstance(winapi.is_current_process_elevated(), bool)
        self.assertFalse(winapi.target_requires_elevation("__不存在的目标窗口__"))

    def test_permission_mismatch_policy(self):
        with patch.object(winapi, "is_current_process_elevated", return_value=False), \
                patch.object(winapi, "window_process_id", return_value=123), \
                patch.object(winapi, "is_process_elevated", return_value=True):
            self.assertTrue(winapi.target_requires_elevation("明日方舟"))
        with patch.object(winapi, "is_current_process_elevated", return_value=False), \
                patch.object(winapi, "window_process_id", return_value=123), \
                patch.object(winapi, "is_process_elevated", return_value=False):
            self.assertFalse(winapi.target_requires_elevation("明日方舟"))
        with patch.object(winapi, "is_current_process_elevated", return_value=True), \
                patch.object(winapi, "window_process_id", return_value=123), \
                patch.object(winapi, "is_process_elevated", return_value=True):
            self.assertFalse(winapi.target_requires_elevation("明日方舟"))
        # ERROR_ACCESS_DENIED when querying an elevated target's token (None) => offer UAC.
        with patch.object(winapi, "is_current_process_elevated", return_value=False), \
                patch.object(winapi, "window_process_id", return_value=123), \
                patch.object(winapi, "is_process_elevated", return_value=None):
            self.assertTrue(winapi.target_requires_elevation("明日方舟"))

    def test_offer_admin_restart_yes_requests_uac_then_closes_old_window(self):
        class DummyApp:
            def __init__(self, relaunched: bool):
                self.root = object()
                self._elevation_relaunching = False
                self._elevation_prompt_count = 0
                self._relaunched = relaunched
                self.closed = False
                self.logged = []
            def _log(self, message): self.logged.append(message)
            def _relaunch_as_admin(self): return self._relaunched
            def _on_close(self): self.closed = True
        dummy = DummyApp(True)
        with patch.object(auto_clicker.messagebox, "askyesno", return_value=True), \
                patch.object(auto_clicker.messagebox, "showwarning") as warn:
            handled = auto_clicker.AutoClickerApp._offer_admin_restart(dummy, "明日方舟")
        self.assertTrue(handled)
        self.assertTrue(dummy.closed)
        self.assertIn("正在以管理员身份重新启动", dummy.logged[-1])
        self.assertTrue(any("权限检查" in line for line in dummy.logged))
        warn.assert_not_called()

        dummy2 = DummyApp(True)
        with patch.object(auto_clicker.messagebox, "askyesno", return_value=False):
            handled2 = auto_clicker.AutoClickerApp._offer_admin_restart(dummy2, "明日方舟")
        self.assertFalse(handled2)
        self.assertFalse(dummy2.closed)

        dummy3 = DummyApp(False)
        with patch.object(auto_clicker.messagebox, "askyesno", return_value=True), \
                patch.object(auto_clicker.messagebox, "showwarning") as warn3:
            handled3 = auto_clicker.AutoClickerApp._offer_admin_restart(dummy3, "明日方舟")
        self.assertFalse(handled3)
        self.assertFalse(dummy3.closed)
        warn3.assert_called_once()
        self.assertFalse(dummy3._elevation_relaunching)


if __name__ == "__main__":
    unittest.main()
