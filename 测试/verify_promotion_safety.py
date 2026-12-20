"""Exercise registration and checkpoint promotion with disposable model files."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_temp import managed_temp_dir
from verify_combined_cache import capture_fixture

from ledger_core import Ledger
from modelledger_ui import SaveWatcher
from rhino_adapter import RhinoAdapter
from rhino_preview import read_layer_index, read_version_cache, rebuild_layer_index
from workspace_store import WorkspaceStore


class PromotionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(managed_temp_dir("promotion-safety"))
        self.store = WorkspaceStore(self.root)
        self.store.init_workspace("Promotion fixture")
        self.model_id = f"m_{uuid4().hex}"
        self.working = self.root / "模型" / "fixture.3dm"
        self.working.write_bytes(b"initial snapshot")
        self.adapter = RhinoAdapter(defer_dense_index=True)
        self.capture = self.enterContext(patch.object(self.adapter, "workbench", side_effect=self.capture_fixture))
        self.ledger = self.store._ledger(self.model_id, self.adapter, cache=True)
        self.ledger.storage_mode = "local"
        self.enterContext(patch.object(self.store, "_ledger", return_value=self.ledger))
        self.enterContext(patch("rhino_adapter.run", side_effect=AssertionError("Unexpected Rhino call")))
        self.deferred = False

    def capture_fixture(self, action, *, snapshot, png, mesh_vertex_limit):
        self.assertEqual((action, mesh_vertex_limit), ("cache", 100000))
        captured = capture_fixture(snapshot, png)
        if self.deferred:
            captured["summary"]["layer_index_deferred"] = True
            captured["index"] = None
        return captured

    def register(self, source=None):
        result = self.ledger.init(source or self.working, "Tester", "Register", working_file=self.working)
        (self.ledger.root / "staged").mkdir()
        with self.store._locked() as project:
            project["models"][self.model_id] = {"model_id": self.model_id, "rel_path": "模型/fixture.3dm"}
            self.store._save(project)
        return result

    def scan_save(self, expected_version):
        watcher = SaveWatcher()
        with patch("modelledger_ui.monotonic", side_effect=[1, 3]):
            watcher.scan(self.store)
            watcher.scan(self.store)
        self.assertEqual(watcher.errors, {})
        status = self.ledger.status()
        self.assertEqual(status["head"], expected_version)
        point = next(row for row in status["versions"] if row["version_id"] == expected_version)
        self.assertEqual(point["source"], "manual-save")
        self.assertEqual(Path(point["snapshot"]).read_bytes(), self.working.read_bytes())

    def save_during_publication(self):
        stash = self.ledger._stash

        def save_then_publish(*args, **kwargs):
            self.working.write_bytes(b"later manual save at publication")
            return stash(*args, **kwargs)

        return patch.object(self.ledger, "_stash", side_effect=save_then_publish)

    def baseline(self):
        with self.ledger._locked():
            return self.ledger._read().get("watch_baseline")

    def new_point(self):
        self.working.write_bytes(b"checkpoint payload")
        return self.ledger.checkpoint(self.working, "Tester", "point", "Checkpoint", source="manual-save")["version"]

    def promote(self, point):
        return self.ledger.promote(point["version_id"], "Tester", "Promote")

    def rebuild_point(self, point):
        snapshot = Path(point["snapshot"])
        rebuild_layer_index(self.ledger.root, snapshot, point, lambda path: capture_fixture(path, None)["index"])
        return self.ledger.root / "meta" / f'{point["version_id"]}.index.json'

    def test_watcher_keeps_checkpoint_when_git_marker_conflicts(self):
        self.ledger.storage_mode = "git"
        first = self.register()
        git = self.ledger._git_store()
        marker = "refs/modelledger/pending/v2-" + "0" * 64
        git._run(["update-ref", marker, first["git_commit"]])
        refs = git._run(["show-ref"]).stdout
        self.working.write_bytes(b"new save while Git is blocked")
        with self.assertLogs(level="WARNING"):
            self.scan_save("v1.1")
        self.assertIn("recovery_warning", self.ledger.status())
        self.assertEqual(git._run(["show-ref"]).stdout, refs)
        from history_migration import migrate
        from ledger_core import LedgerBlocked
        with self.assertRaises(LedgerBlocked):
            migrate(self.ledger.root)
        self.assertEqual(git._run(["show-ref"]).stdout, refs)

    def test_initial_registration_tracks_save_during_publication(self):
        original_stamp = self.ledger.file_stamp(self.working)
        with self.save_during_publication():
            registered = self.register()
        self.assertEqual(Path(registered["snapshot"]).read_bytes(), b"initial snapshot")
        self.assertEqual(self.baseline(), original_stamp)
        self.scan_save("v1.1")

    def test_initial_registration_leaves_different_working_file_pending(self):
        source = self.root / "separate-source.3dm"
        source.write_bytes(b"separate initial contents")
        self.register(source)
        self.assertIsNone(self.baseline())
        self.scan_save("v1.1")

    def test_promotion_tracks_save_during_publication(self):
        self.register()
        point = self.new_point()
        stamp = self.ledger.file_stamp(self.working)
        with self.save_during_publication():
            promoted = self.promote(point)
        self.assertEqual(promoted["sha256"], point["sha256"])
        self.assertEqual(self.baseline(), stamp)
        self.scan_save("v2.1")

    def test_promotion_leaves_different_working_file_pending(self):
        self.register()
        point = self.new_point()
        baseline = self.baseline()
        self.working.write_bytes(b"different model on disk before promotion")
        self.promote(point)
        self.assertEqual(self.baseline(), baseline)
        self.scan_save("v2.1")

    def test_index_reuse_rolls_back_child_only_and_survives_retry(self):
        self.register()
        point = self.new_point()
        index_path = self.rebuild_point(point)
        parent_bytes = index_path.read_bytes()
        self.deferred = True

        def fail_state_write(state):
            child = state["versions"]["v2"]
            self.assertEqual(read_layer_index(self.ledger.root, child), json.loads(parent_bytes))
            raise OSError("state write failed")

        with patch.object(self.ledger, "_save", side_effect=fail_state_write):
            with self.assertRaisesRegex(OSError, "state write failed"):
                self.promote(point)
        self.assertEqual(self.ledger.status()["head"], point["version_id"])
        self.assertEqual(index_path.read_bytes(), parent_bytes)
        self.assertEqual(list(self.ledger.root.glob("meta/v2*")), [])
        self.assertEqual(list(self.ledger.root.glob("previews/v2*")), [])
        self.assertEqual(list(self.ledger.root.glob("snapshots/v2-*")), [])

        promoted = self.promote(point)
        self.assertEqual(read_layer_index(self.ledger.root, promoted), json.loads(parent_bytes))
        summary = read_version_cache(self.ledger.root, promoted)
        self.assertFalse(summary.get("layer_index_deferred"))
        self.assertFalse(summary.get("layer_index_error"))
        self.assertEqual(index_path.read_bytes(), parent_bytes)

    def test_invalid_parent_cache_uses_normal_capture_and_manual_rebuild(self):
        self.register()
        point = self.new_point()
        self.deferred = True
        missing = self.promote(point)
        self.assertIsNone(read_layer_index(self.ledger.root, missing))
        self.assertTrue(read_version_cache(self.ledger.root, missing)["layer_index_deferred"])
        self.rebuild_point(missing)
        self.assertIsNotNone(read_layer_index(self.ledger.root, missing))

        index_path = self.rebuild_point(point)
        valid = json.loads(index_path.read_bytes())
        wrong_counts = {layer_id: dict(row, object_count=row["object_count"] + 1)
                        for layer_id, row in valid["layers"].items()}
        invalid_indexes = (
            dict(valid, algorithm=valid["algorithm"] + 1), dict(valid, sha256="0" * 64),
            dict(valid, layers={}), dict(valid, layers=wrong_counts),
        )
        invalid_payloads = [b"{"] + [json.dumps(index).encode() for index in invalid_indexes]
        for contents in invalid_payloads:
            with self.subTest(contents=contents):
                index_path.write_bytes(contents)
                promoted = self.promote(point)
                self.assertIsNone(read_layer_index(self.ledger.root, promoted))
                self.assertTrue(read_version_cache(self.ledger.root, promoted)["layer_index_deferred"])
                self.assertEqual(index_path.read_bytes(), contents)

        self.deferred = False
        promoted = self.promote(point)
        self.assertEqual(read_layer_index(self.ledger.root, promoted), valid)
        self.assertEqual(index_path.read_bytes(), invalid_payloads[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
