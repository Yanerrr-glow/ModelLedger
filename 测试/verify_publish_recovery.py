"""Fault injection against disposable Git ledgers only."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from contract_suite import MappingAdapter
from ledger_core import Ledger, LedgerError
from storage_backend import GitSnapshotStore
from test_temp import managed_temp_dir


class Adapter(MappingAdapter):
    def containers(self, path):
        return []


def interrupt(root, phase, operation):
    ledger = Ledger(root / "repo", Adapter(), storage="git")
    source = root / "w.3dm"
    original = ledger._save

    def crash(state):
        if phase == "after":
            original(state)
        os._exit(73)

    if phase == "blob":
        run = GitSnapshotStore._run

        def stop_in_quarantine(store, args, **kwargs):
            result = run(store, args, **kwargs)
            if "hash-object" in args and "--no-filters" in args:
                os._exit(73)
            return result

        GitSnapshotStore._run = stop_in_quarantine
    ledger._save = crash
    if operation == "init":
        ledger.init(source, "t", "initial", request_id="init")
    elif operation == "promote":
        ledger.promote("v1.1", "t", "branch")
    else:
        ledger.record(source, "t", "same", "second")


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = managed_temp_dir("publish-recovery")
        self.root = temp.__enter__()
        self.addCleanup(temp.__exit__, None, None, None)
        self.source = self.root / "w.3dm"
        self.source.write_bytes(b"original")
        self.ledger = Ledger(self.root / "repo", Adapter(), storage="git")

    def git(self, *args):
        return self.ledger._git_store()._run(list(args)).stdout.decode().strip()

    def kill(self, phase="before", operation="record"):
        result = subprocess.run([sys.executable, "-B", __file__, self.root, phase, operation], timeout=90)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(bool(self.git("for-each-ref", "refs/modelledger/pending/")), phase != "blob")
        self.ledger = Ledger(self.root / "repo", Adapter(), storage="git")

    def start(self):
        self.first = self.ledger.init(self.source, "t", "initial")
        self.source.write_bytes(os.urandom(2 << 20))

    def pending_ref(self):
        return self.git("for-each-ref", "--format=%(refname)", "refs/modelledger/pending/")

    def use_legacy_marker(self):
        # Recreate the marker written by old releases from the exact persisted bytes.
        current = self.pending_ref()
        commit = self.git("rev-parse", current)
        state_hash = hashlib.sha256(self.ledger.state_path.read_bytes()).hexdigest()
        token = hashlib.sha256(f'v2:{self.first["git_commit"]}:{commit}:{state_hash}'.encode("ascii")).hexdigest()
        legacy = f"refs/modelledger/pending/v2-{token}"
        if current != legacy:
            self.git("update-ref", legacy, commit)
            self.git("update-ref", "-d", current, commit)

    def assert_recovery_warning(self, ledger, head):
        status = ledger.status()
        self.assertEqual(status["head"], head)
        warning = status.get("recovery_warning")
        self.assertIsInstance(warning, str)
        self.assertTrue(warning.strip())
        return status

    def assert_record_blocked(self, ledger):
        state = ledger.state_path.read_bytes()
        with self.assertRaisesRegex(LedgerError, "Git 中断恢复失败"):
            ledger.record(self.source, "t", "same", "second")
        self.assertEqual(ledger.state_path.read_bytes(), state)

    def check_integrity(self, row):
        self.assertFalse(self.git("for-each-ref", "refs/modelledger/pending/"))
        self.assertEqual(self.git("rev-parse", "main"), row["git_commit"])
        restored = self.root / "restored.3dm"
        self.ledger._git_store().restore_blob(row["git_blob"], restored, row["sha256"])
        self.assertEqual(restored.read_bytes(), self.source.read_bytes())
        self.git("fsck", "--full", "--strict")

    def test_killed_before_pack_install(self):
        self.start()
        self.kill("blob")
        repo = self.ledger.root
        objects = repo / "gitstore.git/objects"
        self.assertTrue(list(objects.glob(".blob-*/pack/*.pack")))
        self.assertTrue(list(repo.glob("stage-*")))
        row = self.ledger.record(self.source, "t", "same", "second")["version"]
        self.assertFalse(list(objects.glob(".blob-*")))
        self.assertFalse(list(repo.glob("stage-*")))
        self.check_integrity(row)

    def test_gap_retry_packed(self):
        self.start()
        self.kill()
        self.git("pack-refs", "--all", "--prune")
        self.assertEqual(self.ledger.status()["head"], "v1")
        self.assertEqual(self.git("rev-parse", "main"), self.first["git_commit"])
        row = self.ledger.record(self.source, "t", "same", "second")["version"]
        self.assertTrue(self.ledger.record(self.source, "t", "same", "second")["replayed"])
        self.check_integrity(row)

    def test_success_before_exit(self):
        self.start()
        self.kill("after")
        result = self.ledger.record(self.source, "t", "same", "second")
        self.assertTrue(result["replayed"])
        self.check_integrity(result["version"])

    def test_init_retry(self):
        self.kill(operation="init")
        row = self.ledger.init(self.source, "t", "initial", request_id="init")
        self.check_integrity(row)

    def test_branch_reverts_to_publication_order(self):
        self.start()
        self.ledger.checkpoint(self.source, "t", "cp", "saved")
        self.source.write_bytes(b"next")
        second = self.ledger.record(self.source, "t", "other", "next")["version"]
        self.kill(operation="promote")
        self.assertEqual(self.git("rev-parse", "main^"), self.first["git_commit"])
        self.assertEqual(self.ledger.status()["head"], "v2")
        self.check_integrity(second)

    def test_external_change_preserved(self):
        self.start()
        self.kill()
        self.git("update-ref", "refs/heads/main", self.first["git_commit"])
        refs = self.git("show-ref")
        self.assert_recovery_warning(self.ledger, "v1")
        self.ledger.checkpoint(self.source, "t", "cp", "saved")
        self.assert_recovery_warning(self.ledger, "v1.1")
        self.assert_record_blocked(self.ledger)
        state = self.ledger.state_path.read_bytes()
        with self.assertRaisesRegex(LedgerError, "Git 中断恢复失败"):
            self.ledger.edit_node("v1", "t", {"message": "edited"})
        self.assertEqual(self.ledger.state_path.read_bytes(), state)
        with self.assertRaisesRegex(LedgerError, "Git 中断恢复失败"):
            self.ledger.clean_checkpoints(set())
        self.assertEqual(self.ledger.state_path.read_bytes(), state)
        self.assertEqual(self.git("show-ref"), refs)

    def test_git_unavailable_allows_checkpoint_then_recovers(self):
        self.start()
        self.kill()
        self.git("pack-refs", "--all", "--prune")
        refs = self.git("show-ref")
        offline = Ledger(self.ledger.root, Adapter(), storage="git", git_bin=self.root / "missing-git.exe")
        self.assert_recovery_warning(offline, "v1")
        saved = offline.checkpoint(self.source, "t", "cp", "saved", draft="next draft")["version"]
        self.assertEqual(saved["version_id"], "v1.1")
        self.assertEqual(Path(saved["snapshot"]).read_bytes(), self.source.read_bytes())
        status = self.assert_recovery_warning(offline, "v1.1")
        self.assertEqual(status["draft"], "next draft")
        self.assert_record_blocked(offline)
        with self.assertRaisesRegex(LedgerError, "Git 中断恢复失败"):
            offline.promote("v1.1", "t", "promote")
        self.assertEqual(self.git("show-ref"), refs)

        status = self.ledger.status()
        self.assertEqual(status["head"], "v1.1")
        self.assertEqual(status["draft"], "next draft")
        self.assertFalse(status.get("recovery_warning"))
        self.assertFalse(self.pending_ref())
        self.assertEqual(self.git("rev-parse", "main"), self.first["git_commit"])
        row = self.ledger.record(self.source, "t", "same", "second")["version"]
        self.assertEqual((row["version_id"], row["parent_id"]), ("v2", "v1.1"))
        self.assertTrue(self.ledger.record(self.source, "t", "same", "second")["replayed"])
        self.check_integrity(row)

    def test_checkpoint_from_old_writer_allows_recovery(self):
        self.start()
        self.kill()
        refs = self.git("show-ref")
        # A process predating pending markers can append a checkpoint without recovering first.
        with patch.object(self.ledger, "_pending_publish", return_value=False):
            saved = self.ledger.checkpoint(self.source, "t", "old", "saved")["version"]
        self.assertEqual(saved["version_id"], "v1.1")
        self.assertEqual(self.git("show-ref"), refs)
        status = self.ledger.status()
        self.assertEqual(status["head"], "v1.1")
        self.assertFalse(status.get("recovery_warning"))
        self.assertFalse(self.pending_ref())
        self.assertEqual(self.git("rev-parse", "main"), self.first["git_commit"])

    def test_changed_formal_history_preserved(self):
        self.start()
        self.ledger.record(self.source, "t", "preexisting", "v2")
        self.source.write_bytes(b"third")
        self.kill()
        state = json.loads(self.ledger.state_path.read_bytes())
        state["versions"]["v1"]["sha256"] = "0" * 64
        self.ledger.state_path.write_text(json.dumps(state), encoding="utf-8")
        refs = self.git("show-ref")
        self.assert_recovery_warning(self.ledger, "v2")
        self.assert_record_blocked(self.ledger)
        self.assertEqual(self.git("show-ref"), refs)

    def test_legacy_marker_recovers_with_original_state_bytes(self):
        self.start()
        self.kill()
        self.use_legacy_marker()
        status = self.ledger.status()
        self.assertEqual(status["head"], "v1")
        self.assertFalse(status.get("recovery_warning"))
        self.assertFalse(self.pending_ref())
        self.assertEqual(self.git("rev-parse", "main"), self.first["git_commit"])

    def test_legacy_marker_preserves_refs_when_state_bytes_changed(self):
        self.start()
        self.kill()
        self.use_legacy_marker()
        with self.ledger.state_path.open("ab") as stream:
            stream.write(b" ")
        refs = self.git("show-ref")
        self.assert_recovery_warning(self.ledger, "v1")
        self.assert_record_blocked(self.ledger)
        self.assertEqual(self.git("show-ref"), refs)

    def test_legacy_gap_not_guessed(self):
        self.start()
        self.kill()
        self.git("update-ref", "-d", self.pending_ref())
        refs = self.git("show-ref")
        with self.assertRaises(LedgerError):
            self.ledger.record(self.source, "t", "other", "new")
        self.assertEqual(self.git("show-ref"), refs)
        self.git("fsck", "--full")


if __name__ == "__main__":
    if len(sys.argv) == 4:
        interrupt(Path(sys.argv[1]), *sys.argv[2:])
    else:
        unittest.main(verbosity=2)
