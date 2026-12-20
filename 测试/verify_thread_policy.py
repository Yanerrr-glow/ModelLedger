"""Offline tests for the policy wrapper executed by Rhino's Python host."""

from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import rhino_adapter
from rhino_host import interactive_source


class ThreadPolicyTests(unittest.TestCase):
    def setUp(self):
        self.state = (1, 0, 0)
        self.calls = []
        self.kernel = Mock()
        self.kernel.GetCurrentThread.return_value = 123
        self.kernel.GetThreadInformation.side_effect = self.read
        self.kernel.SetThreadInformation.side_effect = self.write
        self.env = {"run_request": self.operation, "_ml_qos_warning": None}
        exec(interactive_source(""), self.env)
        self.invoke = self.env["run_request"]
        self.enterContext(patch.object(sys, "platform", "win32"))
        self.enterContext(patch("ctypes.WinDLL", create=True, return_value=self.kernel))

    def read(self, thread, kind, pointer, size):
        self.calls.append(("read", thread, kind, size))
        pointer._obj[:] = self.state
        return 1

    def write(self, thread, kind, pointer, size):
        self.state = tuple(pointer._obj)
        self.calls.append(("write", thread, kind, size, self.state))
        return 1

    def operation(self, request):
        if request == "error":
            raise ValueError("operation failed")
        return self.state

    def test_restore_on_success_and_exception(self):
        self.assertEqual(self.invoke({}), (1, 1, 0))
        self.assertEqual(self.calls, [("read", 123, 3, 12), ("write", 123, 3, 12, (1, 1, 0)),
                                      ("write", 123, 3, 12, (1, 0, 0))])
        with self.assertRaisesRegex(ValueError, "operation failed"):
            self.invoke("error")
        self.assertEqual(self.state, (1, 0, 0))
        self.assertIsNone(self.env["_ml_qos_warning"])

    def test_explicit_or_unknown_policy_is_preserved(self):
        for state in [(1, 1, 1), (1, 1, 0), (1, 2, 0), (2, 0, 0)]:
            self.state = state
            self.assertEqual(self.invoke({}), state)
        self.kernel.SetThreadInformation.assert_not_called()

    def test_unavailable_query_or_set_does_not_cancel_work(self):
        self.kernel.GetThreadInformation.side_effect = OSError("unsupported")
        self.assertEqual(self.invoke({}), (1, 0, 0))
        self.kernel.SetThreadInformation.assert_not_called()
        self.assertIn("unsupported", self.env["_ml_qos_warning"])
        self.kernel.GetThreadInformation.side_effect = self.read
        self.kernel.SetThreadInformation.side_effect = OSError("denied")
        self.assertEqual(self.invoke({}), (1, 0, 0))
        self.assertIn("denied", self.env["_ml_qos_warning"])

    def test_restore_warning_does_not_mask_the_operation(self):
        self.kernel.SetThreadInformation.side_effect = [1, OSError("restore denied")]
        with patch("builtins.print"), self.assertRaisesRegex(ValueError, "operation failed"):
            self.invoke("error")
        self.assertIn("restore failed", self.env["_ml_qos_warning"])

    def test_non_windows_skips_win32(self):
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(self.invoke({}), (1, 0, 0))
        self.assertFalse(self.calls)

    def test_only_interactive_comparisons_opt_in(self):
        adapter = rhino_adapter.RhinoAdapter()
        with patch.object(rhino_adapter, "run") as send:
            for action, interactive in (("health", True), ("cache", True), ("layer_index", True),
                                        ("open", False), ("diff", False), ("layers", False)):
                adapter.workbench(action, interactive=interactive)
                self.assertEqual(send.call_args.args[1], adapter.workbench_source)
            for action in ("layers", "diff"):
                adapter.workbench(action, interactive=True)
                self.assertEqual(send.call_args.args[1], interactive_source(adapter.workbench_source))


if __name__ == "__main__":
    unittest.main()
