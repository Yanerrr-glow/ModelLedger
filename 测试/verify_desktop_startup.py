import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.request import ProxyHandler, Request, build_opener

from test_temp import managed_temp_dir


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import modelledger_desktop as desktop


URL = "http://127.0.0.1:18765"
BROWSERS = [("chrome", Path("chrome.exe")), ("edge", Path("msedge.exe"))]


@unittest.skipUnless(os.name == "nt", "Windows Explorer dispatch")
class ExplorerDispatchTests(unittest.TestCase):
    def test_browser_arguments_are_forwarded_to_the_gui_launcher(self):
        arguments = [r"--user-data-dir=E:\ModelLedger Profiles\Chrome", f"--app={URL}"]
        result = subprocess.CompletedProcess([], 0)
        launcher = Mock(spec=Path, is_file=Mock(return_value=True))
        launcher.__str__ = Mock(return_value=str(ROOT / "ModelLedger.exe"))
        with patch.object(desktop, "WINDOWS_LAUNCHER", launcher), patch.object(
                desktop, "log_line"), patch.object(desktop.subprocess, "run", return_value=result) as run:
            self.assertTrue(desktop.open_from_explorer("chrome.exe", arguments))
        run.assert_called_once_with(
            [str(ROOT / "ModelLedger.exe"), "--desktop-open", "chrome.exe", subprocess.list2cmdline(arguments)],
            close_fds=True,
            timeout=desktop.EXPLORER_DISPATCH_TIMEOUT,
        )


class DesktopLifecycleTests(unittest.TestCase):
    def test_suspended_page_survives_without_process_handle(self):
        with patch.object(desktop.time, "monotonic", return_value=0) as clock:
            tracker = desktop.LifecycleTracker()
            tracker.ping("app")
            clock.return_value = 86400
            self.assertFalse(tracker.should_exit())
            tracker.bye("unknown")
            self.assertFalse(tracker.should_exit())

    def test_reload_and_last_window_close(self):
        with patch.object(desktop.time, "monotonic", return_value=0) as clock:
            tracker = desktop.LifecycleTracker()
            tracker.ping("first")
            tracker.ping("second")
            tracker.bye("first")
            clock.return_value = 86400
            self.assertFalse(tracker.should_exit())
            tracker.bye("second")
            clock.return_value += 4
            self.assertFalse(tracker.should_exit())
            tracker.ping("reloaded")
            clock.return_value += 86400
            self.assertFalse(tracker.should_exit())
            tracker.bye("reloaded")
            clock.return_value += tracker.CLOSE_GRACE
            self.assertTrue(tracker.should_exit())


class DesktopStartupTests(unittest.TestCase):
    keep_temp = False

    def setUp(self):
        self.log = self.enterContext(patch.object(desktop, "log_line"))
        self.enterContext(patch.object(desktop, "find_app_browsers", return_value=BROWSERS))
        self.enterContext(patch.object(desktop, "APP_STARTUP_TIMEOUT", 0.01))
        self.enterContext(patch.object(desktop, "TAB_STARTUP_TIMEOUT", 0.01))
        self.default = self.enterContext(patch.object(desktop.webbrowser, "open", return_value=True))
        self.explorer = self.enterContext(patch.object(desktop, "open_from_explorer", return_value=False))

    def test_successful_handoff_requires_browser_heartbeat(self):
        tracker = desktop.LifecycleTracker()
        handed_off = Mock(poll=Mock(return_value=0))
        with patch.object(desktop, "launch_browser_app", return_value=handed_off), patch.object(
            desktop.time, "sleep", side_effect=lambda _: tracker.ping("app")
        ):
            self.assertEqual(desktop.open_app_window(URL, lifecycle=tracker), (handed_off, "chrome"))
        self.default.assert_not_called()

    def test_crash_then_unresponsive_app_falls_back_to_regular_browser(self):
        tracker = desktop.LifecycleTracker()
        crashed = Mock(poll=Mock(return_value=2147483651))
        unresponsive = Mock(poll=Mock(return_value=None))
        normal_tab = Mock()

        def open_tab(*_args, **_kwargs):
            tracker.ping("tab")
            return normal_tab

        with patch.object(desktop, "launch_browser_app", side_effect=[crashed, unresponsive]), patch.object(
            desktop.subprocess, "Popen", side_effect=open_tab
        ) as shell:
            self.assertEqual(desktop.open_app_window(URL, lifecycle=tracker), (None, "chrome-tab"))
        shell.assert_called_once_with(["chrome.exe", URL], close_fds=True)
        unresponsive.terminate.assert_called_once_with()
        normal_tab.terminate.assert_not_called()
        self.default.assert_not_called()

    def test_explorer_acceptance_waits_for_page_heartbeat(self):
        tracker = desktop.LifecycleTracker()
        self.explorer.return_value = True
        with patch.object(desktop, "PROFILE_DIR", Mock(spec=Path)), patch.object(
            desktop.subprocess, "Popen"
        ) as direct, patch.object(desktop.time, "sleep", side_effect=lambda _: tracker.ping("app")):
            self.assertEqual(desktop.open_app_window(URL, lifecycle=tracker), (None, "chrome"))
        direct.assert_not_called()
        self.default.assert_not_called()

    def test_explorer_without_heartbeat_advances_to_next_browser(self):
        tracker = desktop.LifecycleTracker()
        with patch.object(desktop, "launch_browser_app", return_value=None) as app, patch.object(
            desktop, "launch_browser", return_value=None
        ), patch.object(desktop, "wait_for_browser", side_effect=[False, True]):
            self.assertEqual(desktop.open_app_window(URL, lifecycle=tracker), (None, "edge"))
        self.assertEqual([call.args[0] for call in app.call_args_list], ["chrome", "edge"])

    def test_shell_success_without_heartbeat_reaches_manual_recovery(self):
        with managed_temp_dir("verify_desktop_manual", keep=self.keep_temp) as run_dir:
            instance_path = run_dir / "desktop_instance.json"
            opener = build_opener(ProxyHandler({}))
            crashed = Mock(poll=Mock(return_value=2147483651))

            def open_manually(url, tracker, *, integrity_rid):
                self.assertEqual(integrity_rid, 0x1000)
                instance = json.loads(instance_path.read_text(encoding="utf-8"))
                self.assertEqual(instance["browser"], "manual")
                self.assertFalse(tracker.has_seen_client())
                with opener.open(url, timeout=4) as response:
                    self.assertIn(b"ModelLedger", response.read())
                with opener.open(url + "/api/health", timeout=4) as response:
                    self.assertTrue(json.load(response)["desktop_managed"])
                data = b'{"client_id":"manual-recovery-test"}'
                for path in ("/api/desktop/ping", "/api/desktop/bye"):
                    with opener.open(Request(url + path, data=data), timeout=4) as response:
                        self.assertTrue(json.load(response)["ok"])
                self.assertTrue(tracker.has_seen_client())

            with patch.object(desktop, "INSTANCE_FILE", instance_path), patch.object(
                desktop, "launch_browser_app", return_value=crashed
            ), patch.object(
                desktop, "get_current_integrity_rid", return_value=0x1000
            ), patch.object(desktop.subprocess, "Popen", return_value=crashed), patch.object(
                desktop, "show_manual_browser_window", side_effect=open_manually
            ) as recovery:
                self.assertEqual(desktop.run_desktop(19847, 19999, state_file=run_dir / "recent.json"), 0)
                recovery.assert_called_once()
            self.default.assert_called_once()
            self.assertFalse(instance_path.exists())
            self.assertTrue(any("integrity RID=0x1000" in call.args[0] for call in self.log.call_args_list))

    def test_recovery_window_shows_integrity_help_only_at_low_rid_and_copies_url(self):
        command = "icacls ModelLedger.exe /setintegritylevel Medium"
        for integrity_rid in (0x1000, 0x2000, 0x3000, None):
            with self.subTest(integrity_rid=integrity_rid):
                self.log.reset_mock()
                tk = Mock()
                with patch.dict(sys.modules, {"tkinter": tk}):
                    desktop.show_manual_browser_window(URL, desktop.LifecycleTracker(), integrity_rid=integrity_rid)

                labels = [call.kwargs["text"] for call in tk.ttk.Label.call_args_list]
                log_messages = [call.args[0] for call in self.log.call_args_list]
                self.assertEqual(any(command in label for label in labels), integrity_rid == 0x1000)
                self.assertEqual(any(command in message for message in log_messages), integrity_rid == 0x1000)
                copy_button = tk.ttk.Button.call_args_list[0]
                self.assertEqual(copy_button.kwargs["text"], "复制地址")
                copy_button.kwargs["command"]()
                tk.Tk.return_value.clipboard_append.assert_called_once_with(URL)

    def test_cancel_manual_recovery_stops_service(self):
        with managed_temp_dir("verify_desktop_cancel", keep=self.keep_temp) as run_dir:
            instance_path = run_dir / "desktop_instance.json"
            with patch.object(desktop, "INSTANCE_FILE", instance_path), patch.object(
                desktop, "open_app_window", return_value=(None, None)
            ), patch.object(desktop, "show_manual_browser_window"):
                self.assertEqual(desktop.run_desktop(19847, 19999, state_file=run_dir / "recent.json"), 0)
            self.assertFalse(instance_path.exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--keep-temp", action="store_true")
    args, unittest_args = parser.parse_known_args()
    DesktopStartupTests.keep_temp = args.keep_temp
    unittest.main(argv=[sys.argv[0], *unittest_args], verbosity=2)
