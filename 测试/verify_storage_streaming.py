"""Exercise streaming snapshot I/O and reject changes between validation and publication."""

import errno
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_temp import managed_temp_dir

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from contract_suite import MappingAdapter, mapping_scenario, repository_files
from ledger_core import Ledger, LedgerError, sha256
from storage_backend import GitSnapshotStore, STORAGE_GIT, StorageBackendError, _clean_git_env


def stage(store, path, version_id="v1", parent_commit=None, **kwargs):
    return store.stage_commit(
        path, version_id=version_id, owner="Test", message="Snapshot",
        timestamp_iso="2026-01-01T00:00:00+00:00", parent_commit=parent_commit, **kwargs,
    )


def git_output(store, *args):
    proc = subprocess.run(
        ["git", "--git-dir", str(store.git_dir), *map(str, args)],
        env=_clean_git_env(), capture_output=True, check=True, timeout=15,
    )
    return proc.stdout


def rewrite_first_byte(path, open_file=Path.open):
    stamp = path.stat()
    with open_file(path, "r+b") as stream:
        stream.write(b"Z")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))


class StorageStreamingTests(unittest.TestCase):
    def test_process_exit_before_reference_update_allows_retry(self):
        with managed_temp_dir("storage-stream-interrupt") as root:
            scenario = mapping_scenario(root)
            ledger = Ledger(root / "repo", MappingAdapter(), storage=STORAGE_GIT)
            initial = ledger.init(scenario.source, "Test", "initial")
            scenario.edit_target(scenario.source)
            child = """
import os, sys
from pathlib import Path
from contract_suite import MappingAdapter
from ledger_core import Ledger
from storage_backend import GitSnapshotStore
original = GitSnapshotStore._run
def stop_before_refs(self, args, **kwargs):
    if args[0] == 'update-ref':
        os._exit(73)
    return original(self, args, **kwargs)
GitSnapshotStore._run = stop_before_refs
Ledger(Path(sys.argv[1]), MappingAdapter()).record(Path(sys.argv[2]), 'Test', 'retry', 'commit')
"""
            result = subprocess.run([sys.executable, "-B", "-c", child, str(ledger.root),
                                     str(scenario.source)], cwd=ROOT / "测试", timeout=90)
            self.assertEqual(result.returncode, 73)
            reopened = Ledger(ledger.root, MappingAdapter())
            self.assertEqual(reopened.status()["head"], "v1")
            self.assertEqual(sha256(Path(initial["snapshot"])), initial["sha256"])
            row = reopened.record(scenario.source, "Test", "retry", "commit")["version"]
            self.assertEqual(row["version_id"], "v2")
            self.assertEqual(row["sha256"], sha256(scenario.source))
            self.assertTrue(reopened.record(scenario.source, "Test", "retry", "commit")["replayed"])

    def test_failure_after_git_write_reverts_new_pack_and_refs(self):
        with managed_temp_dir("storage-stream-late-write") as root:
            source = root / "working.3dm"
            source.write_bytes(b"old")
            ledger = Ledger(root / "repo", MappingAdapter(), storage=STORAGE_GIT)
            original = GitSnapshotStore._stage_blob

            def rewrite_after_git(store, candidate, *args):
                original(store, candidate, *args)
                rewrite_first_byte(candidate)

            with patch.object(ledger.adapter, "containers", return_value=[]):
                ledger.init(source, "Test", "initial")
                before = repository_files(ledger.root)
                source.write_bytes(b"x" * (2 * 1024 * 1024))
                with patch.object(GitSnapshotStore, "_stage_blob", new=rewrite_after_git):
                    with self.assertRaisesRegex(LedgerError, "候选快照内容发生变化"):
                        ledger.record(source, "Test", "retry", "large")
                self.assertEqual(repository_files(ledger.root), before)
                row = ledger.record(source, "Test", "retry", "large")["version"]
                self.assertEqual(sha256(Path(row["snapshot"])), sha256(source))

    def test_restore_disk_full_preserves_last_good_copy(self):
        with managed_temp_dir("storage-stream-flush") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "new.3dm"
            source.write_bytes(b"new")
            saved = stage(store, source)
            target = root / "old.3dm"
            target.write_bytes(b"still good")
            before = repository_files(root)
            with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError) as error:
                    store.restore_blob(saved.blob_oid, target, sha256(source))
            self.assertEqual(error.exception.errno, errno.ENOSPC)
            self.assertEqual(repository_files(root), before)

    def test_stale_watch_digest_does_not_publish_or_advance_baseline(self):
        with managed_temp_dir("storage-stream-watch") as root:
            scenario = mapping_scenario(root)
            ledger = Ledger(root / "repo", MappingAdapter(), storage="local")
            ledger.init(scenario.source, "Test", "initial")
            scenario.edit_target(scenario.source)
            digest = sha256(scenario.source)
            before = repository_files(ledger.root)
            rewrite_first_byte(scenario.source)
            with self.assertRaises(LedgerError):
                ledger.checkpoint(scenario.source, "Test", "watch", "manual",
                                  source="manual-save", expected_digest=digest)
            self.assertEqual(repository_files(ledger.root), before)

    def test_stage_and_restore_stream_binary_model(self):
        with managed_temp_dir("storage-stream-binary") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "模型 快照.3dm"
            source.write_bytes((b"\r\n" + bytes(range(256))) * 24577)
            target = root / "restored.3dm"
            target.write_bytes(b"old content")
            expected_blob = git_output(store, "hash-object", "--no-filters", source).decode().strip()
            expected_sha = sha256(source)
            real_run = subprocess.run
            blob_writes = []

            def observe_git(cmd, **kwargs):
                if "cat-file" in cmd and "blob" in cmd:
                    self.assertTrue(hasattr(kwargs.get("stdout"), "fileno"),
                                    "Git blob output must go to a file")
                if "hash-object" in cmd and "--stdin" not in cmd:
                    self.assertIn(str(source), cmd)
                    self.assertIn("--no-filters", cmd)
                    self.assertIsNone(kwargs.get("input"))
                    if "-w" in cmd:
                        blob_writes.append(cmd)
                return real_run(cmd, **kwargs)

            with patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read_bytes")), \
                    patch.object(subprocess, "run", side_effect=observe_git):
                saved = stage(store, source, expected_blob=expected_blob)
                before_retry = repository_files(store.git_dir)
                repeated = stage(store, source, "v2", saved.commit_oid, expected_blob=expected_blob)
                self.assertEqual(repeated.blob_oid, saved.blob_oid)
                store.rollback(repeated)
                self.assertEqual(repository_files(store.git_dir), before_retry)
                store.restore_blob(saved.blob_oid, target, expected_sha)

            self.assertEqual(len(blob_writes), 2)
            self.assertEqual(saved.blob_oid, expected_blob)
            self.assertEqual(sha256(target), expected_sha)
            self.assertEqual(target.stat().st_size, source.stat().st_size)

    def test_restore_preserves_target_on_digest_mismatch(self):
        with managed_temp_dir("storage-stream-restore-mismatch") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            source.write_bytes(b"unexpected content")
            saved = stage(store, source)
            output = root / "output"
            output.mkdir()
            target = output / "target.3dm"
            target.write_bytes(b"old content")
            before = repository_files(output)

            with self.assertRaisesRegex(StorageBackendError, "SHA-256"):
                store.restore_blob(saved.blob_oid, target, sha256(target))

            self.assertEqual(repository_files(output), before)

    def test_restore_preserves_target_on_partial_git_failure(self):
        with managed_temp_dir("storage-stream-restore-partial") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            source.write_bytes(b"complete blob")
            saved = stage(store, source)
            output = root / "output"
            output.mkdir()
            target = output / "target.3dm"
            target.write_bytes(b"old content")
            before = repository_files(output)
            real_run = subprocess.run

            def break_cat_file(cmd, **kwargs):
                if "cat-file" not in cmd or "blob" not in cmd:
                    return real_run(cmd, **kwargs)
                sink = kwargs.get("stdout")
                self.assertTrue(hasattr(sink, "write"), "Git blob output must go to a file")
                sink.write(b"complete")
                sink.flush()
                self.assertEqual(repository_files(output)[target.name], before[target.name])
                error = b"test failure after partial stdout"
                if kwargs.get("check"):
                    raise subprocess.CalledProcessError(1, cmd, stderr=error)
                return subprocess.CompletedProcess(cmd, 1, stderr=error)

            with patch.object(subprocess, "run", side_effect=break_cat_file):
                with self.assertRaises(StorageBackendError):
                    store.restore_blob(saved.blob_oid, target, sha256(source))

            self.assertEqual(repository_files(output), before)

    def test_wrong_expected_blob_leaves_existing_history_intact(self):
        with managed_temp_dir("storage-stream-wrong-oid") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            source.write_bytes(b"first bytes")
            first = stage(store, source)
            before = repository_files(store.git_dir)
            rewrite_first_byte(source)

            with self.assertRaises(StorageBackendError):
                stage(store, source, "v2", first.commit_oid, expected_blob=first.blob_oid)

            self.assertEqual(repository_files(store.git_dir), before)

    def test_changed_file_during_git_write_does_not_advance_refs(self):
        with managed_temp_dir("storage-stream-git-write-race") as root:
            store = GitSnapshotStore(root)
            store.init_store()
            source = root / "source.3dm"
            source.write_bytes(b"first bytes")
            first = stage(store, source)
            source.write_bytes(b"second bytes")
            expected_blob = git_output(store, "hash-object", "--no-filters", source).decode().strip()
            before = repository_files(store.git_dir)
            stamp = Ledger.file_stamp(source)
            real_run = subprocess.run
            mutated = False

            def change_before_write(cmd, **kwargs):
                nonlocal mutated
                if "hash-object" in cmd and "-w" in cmd and str(source) in cmd:
                    rewrite_first_byte(source)
                    mutated = True
                return real_run(cmd, **kwargs)

            with patch.object(subprocess, "run", side_effect=change_before_write):
                with self.assertRaises(StorageBackendError):
                    stage(store, source, "v2", first.commit_oid, expected_blob=expected_blob)

            self.assertTrue(mutated, "did not change the input to Git's blob write")
            self.assertEqual(Ledger.file_stamp(source), stamp)
            self.assertEqual(repository_files(store.git_dir), before)

    def test_freeze_detects_same_size_and_mtime_source_change(self):
        with managed_temp_dir("storage-stream-freeze-race") as root:
            source = root / "source.3dm"
            original = b"0123456789" * 4096
            source.write_bytes(original)
            stamp = Ledger.file_stamp(source)
            digest = sha256(source)
            candidate = root / "candidate.3dm"
            real_open = Path.open
            mutated = False

            def change_after_copy(path, mode="r", *args, **kwargs):
                nonlocal mutated
                if (not mutated and mode == "rb" and path in (source, candidate)
                        and candidate.is_file() and candidate.stat().st_size == len(original)):
                    rewrite_first_byte(source, real_open)
                    mutated = True
                return real_open(path, mode, *args, **kwargs)

            with patch.object(Path, "open", new=change_after_copy):
                with self.assertRaises(LedgerError):
                    Ledger._freeze(source, candidate)

            self.assertTrue(mutated, "did not change the source after it was copied")
            self.assertEqual(Ledger.file_stamp(source), stamp)
            self.assertNotEqual(sha256(source), digest)

    def test_promotion_rejects_host_rewrite_of_frozen_candidate(self):
        with managed_temp_dir("storage-stream-host-mutation") as root:
            scenario = mapping_scenario(root)
            adapter = MappingAdapter()
            ledger = Ledger(root / "repo", adapter, storage=STORAGE_GIT)
            ledger.init(scenario.source, "Test", "Initial version")
            scenario.edit_target(scenario.source)
            point = ledger.checkpoint(scenario.source, "Test", "checkpoint", "Checkpoint")["version"]
            before = repository_files(ledger.root)
            containers = adapter.containers

            def rewrite_candidate(candidate):
                self.assertEqual(sha256(candidate), point["sha256"])
                stamp = Ledger.file_stamp(candidate)
                rows = containers(candidate)
                scenario.edit_alternative(candidate)
                os.utime(candidate, ns=(candidate.stat().st_atime_ns, stamp[1]))
                self.assertEqual(Ledger.file_stamp(candidate), stamp)
                self.assertNotEqual(sha256(candidate), point["sha256"])
                return rows

            with patch.object(adapter, "containers", side_effect=rewrite_candidate) as host:
                with self.assertRaises(LedgerError):
                    ledger.promote(point["version_id"], "Test", "Promote checkpoint")

            host.assert_called_once()
            self.assertEqual(repository_files(ledger.root), before)
            promoted = ledger.promote(point["version_id"], "Test", "Retry promotion")
            self.assertEqual(promoted["sha256"], point["sha256"])


if __name__ == "__main__":
    sys.stderr.reconfigure(encoding="utf-8")
    unittest.main(verbosity=2)
