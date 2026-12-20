"""Verify size-based Git timeouts and preserve the last good snapshot on timeout."""

import hashlib
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_temp import managed_temp_dir

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from storage_backend import GitSnapshotStore, StorageBackendError, _blob_timeout_seconds


def stage(store, source):
    return store.stage_commit(
        source,
        version_id="v1",
        owner="Test",
        message="Snapshot",
        timestamp_iso="2026-01-01T00:00:00+00:00",
        parent_commit=None,
    )


class GitTimeoutTests(unittest.TestCase):
    def test_budget_includes_base_and_rounds_up_for_transfers(self):
        self.assertEqual(_blob_timeout_seconds(0), 60)
        self.assertEqual(_blob_timeout_seconds(8 * 1024**2), 61)
        self.assertEqual(_blob_timeout_seconds(8 * 1024**2 + 1), 62)
        self.assertEqual(_blob_timeout_seconds(5 * 1024**3), 700)

    def test_blob_transfers_use_size_budget_and_queries_stay_at_60_seconds(self):
        with managed_temp_dir("git-timeout-budget") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            model = b"x" * (8 * 1024**2 + 1)
            source.write_bytes(model)
            target = root / "restored.3dm"
            real_run = subprocess.run

            with patch.object(subprocess, "run", wraps=real_run) as run:
                saved = stage(store, source)
                store.restore_blob(saved.blob_oid, target, hashlib.sha256(model).hexdigest())
                self.assertTrue(store.verify_objects(saved.commit_oid, saved.blob_oid))

            self.assertEqual(target.read_bytes(), model)
            commands = [(call.args[0], call.kwargs["timeout"]) for call in run.call_args_list]
            self.assertEqual([budget for cmd, budget in commands if "hash-object" in cmd and "--" in cmd], [62])
            self.assertEqual([budget for cmd, budget in commands if "cat-file" in cmd and "blob" in cmd], [62])
            self.assertEqual([budget for cmd, budget in commands if "cat-file" in cmd and "-s" in cmd], [60])
            self.assertEqual([budget for cmd, budget in commands if "cat-file" in cmd and "-e" in cmd], [60, 60])
            self.assertEqual([budget for cmd, budget in commands if "rev-parse" in cmd], [60, 60])

    def test_write_timeout_retains_history_and_releases_quarantine(self):
        with managed_temp_dir("git-timeout-write") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            source.write_bytes(b"original")
            original = stage(store, source)
            source.write_bytes(b"next")
            real_run = subprocess.run

            def timed_out(cmd, **kwargs):
                if "hash-object" in cmd and "--no-filters" in cmd:
                    Path(kwargs["env"]["GIT_OBJECT_DIRECTORY"], "partial").write_bytes(b"partial")
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
                return real_run(cmd, **kwargs)

            with patch.object(subprocess, "run", side_effect=timed_out):
                with self.assertRaises(StorageBackendError) as error:
                    stage(store, source)
            self.assertIsInstance(error.exception.__cause__, subprocess.TimeoutExpired)
            self.assertFalse(list((store.git_dir / "objects").glob(".blob-*")))
            self.assertEqual(store._run(["rev-parse", "main"]).stdout.decode().strip(), original.commit_oid)
            store._run(["fsck", "--full"])

    def test_restore_timeout_preserves_existing_target(self):
        with managed_temp_dir("git-timeout-restore") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            source.write_bytes(b"new snapshot")
            saved = stage(store, source)
            target = root / "target.3dm"
            target.write_bytes(b"last good snapshot")
            real_run = subprocess.run

            def timeout_after_partial_blob(cmd, **kwargs):
                if "cat-file" in cmd and "blob" in cmd:
                    kwargs["stdout"].write(b"partial blob")
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
                return real_run(cmd, **kwargs)

            with patch.object(subprocess, "run", side_effect=timeout_after_partial_blob):
                with self.assertRaises(StorageBackendError) as error:
                    store.restore_blob(saved.blob_oid, target, hashlib.sha256(b"new snapshot").hexdigest())
            self.assertIsInstance(error.exception.__cause__, subprocess.TimeoutExpired)
            self.assertEqual(target.read_bytes(), b"last good snapshot")
            self.assertEqual(list(root.glob(".restore-*.tmp")), [])


if __name__ == "__main__":
    sys.stderr.reconfigure(encoding="utf-8")
    unittest.main(verbosity=2)
