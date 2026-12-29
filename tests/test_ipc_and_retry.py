#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Public automated tests: IPC hard timeout/error handling, bounded retry & PS1 probe."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import round45f_code_entry_collector as r45f  # noqa: E402


class _FakeProc:
    def __init__(self, lines, *, delay_s=0.0):
        self._lines = list(lines)
        self._delay_s = delay_s
        self.stdin = mock.MagicMock()
        self.stdout = mock.MagicMock()
        self.stderr = mock.MagicMock()
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class TestIpcAndBoundedRetry(unittest.TestCase):
    def _make_driver_with_script(self, py_body: str, timeout_s: float = 1.0) -> r45f.LiveCodeEntryDriver:
        drv = r45f.LiveCodeEntryDriver(ipc_timeout_s=timeout_s)
        p = subprocess.Popen(
            [sys.executable, "-u", "-c", py_body],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        drv.proc = p
        drv._attach_io_threads(p)
        return drv

    def test_01_ipc_timeout_kills_hung_subprocess(self) -> None:
        drv = self._make_driver_with_script("import time; time.sleep(30)", timeout_s=0.5)
        try:
            with self.assertRaises(r45f.SessionTimeoutError):
                drv._send({"cmd": "ping"}, timeout_s=0.5)
            self.assertIsNone(drv.proc)
        finally:
            drv._cleanup_proc(force=True)

    def test_02_ipc_handles_early_exit(self) -> None:
        drv = self._make_driver_with_script("import sys; sys.exit(3)", timeout_s=2.0)
        try:
            with self.assertRaises(r45f.SessionExitedError):
                drv._send({"cmd": "ping"}, timeout_s=2.0)
        finally:
            drv._cleanup_proc(force=True)

    def test_03_ipc_handles_empty_and_invalid_json(self) -> None:
        drv1 = self._make_driver_with_script("import sys; sys.stdin.readline(); print('', flush=True)", timeout_s=2.0)
        try:
            with self.assertRaises(r45f.SessionEmptyResponseError):
                drv1._send({"cmd": "ping"}, timeout_s=2.0)
        finally:
            drv1._cleanup_proc(force=True)

        drv2 = self._make_driver_with_script("import sys; sys.stdin.readline(); print('{bad', flush=True)", timeout_s=2.0)
        try:
            with self.assertRaises(r45f.SessionInvalidJsonError):
                drv2._send({"cmd": "ping"}, timeout_s=2.0)
        finally:
            drv2._cleanup_proc(force=True)

    def test_04_hit_other_window_retries_bounded_and_recovers(self) -> None:
        sleeps = []
        drv = r45f.LiveCodeEntryDriver(sleep_fn=sleeps.append)
        rect = {"left": 80, "top": 200, "right": 260, "bottom": 260}
        drv._send = mock.MagicMock(side_effect=[
            {"ok": False, "error": "hit_other_window", "blocker": {"hit_proc": "OverlayTest", "hit_hwnd": 100}},
            {
                "ok": True, "is_minimized": False, "is_visible": True, "is_foreground": True,
                "win32_rect": {"left": 0, "top": 0, "right": 500, "bottom": 900},
                "controls": [
                    {"name": "扫码用电", "offscreen": False, "rect": {"left": 80, "top": 300, "right": 260, "bottom": 360}},
                    {"name": "输入编码充电", "offscreen": False, "rect": rect},
                ],
            },
            {"ok": True, "clicked": True},
        ])
        res = drv._safe_click("open_code_entry", "输入编码充电", rect)
        self.assertTrue(res["ok"])
        self.assertEqual(drv._send.call_count, 3)
        self.assertEqual(sleeps, [r45f.HIT_OTHER_WINDOW_RETRY_WAIT_S])
        self.assertEqual(drv._click_recoveries, 1)

    def test_05_non_retryable_error_stops_immediately(self) -> None:
        drv = r45f.LiveCodeEntryDriver()
        rect = {"left": 80, "top": 200, "right": 260, "bottom": 260}
        drv._send = mock.MagicMock(return_value={"ok": False, "error": "target_not_found"})
        with self.assertRaises(RuntimeError):
            drv._safe_click("open_code_entry", "输入编码充电", rect)
        self.assertEqual(drv._send.call_count, 1)

    @unittest.skipUnless(os.name == "nt", "PowerShell UIA session is Windows-only")
    def test_06_ps1_ping_quit_isolated_probe(self) -> None:
        ps1 = TOOLS / "r45f_uia_session.ps1"
        p = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-WindowTitle", "__NONEXISTENT_WINDOW__"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        out, err = p.communicate(input='{"cmd":"ping"}\n{"cmd":"quit"}\n', timeout=15.0)
        lines = [ln.lstrip("\ufeff").strip() for ln in out.splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 1, msg=f"No stdout; stderr={err}")
        self.assertTrue(json.loads(lines[0]).get("ok"))
        self.assertEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
