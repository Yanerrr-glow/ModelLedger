"""Exercise history migration with local and Git stores, no Rhino session."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from unittest import TestCase, main
from unittest.mock import patch
from uuid import uuid4

from test_temp import managed_temp_dir

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import history_migration as migration
from ledger_core import Ledger, LedgerError, sha256
from workspace_common import read_json, write_json


class Adapter:
    def containers(self, path):
        return []


class MigrationTests(TestCase):
    def run_case(self, backend, action):
        with managed_temp_dir("history-migration") as tmp:
            path = tmp / "work.3dm"
            root = tmp / ".modelledger" / "models" / "test"
            recovery = root.parent.parent / "recovery"
            recovery.mkdir(parents=True)
            ledger = Ledger(root, Adapter(), storage=backend)
            path.write_bytes(b"one")
            ledger.init(path, "tester", "first")
            path.write_bytes(b"two")
            ledger.record(path, "tester", "b", "backup: test")
            path.write_bytes(b"three")
            ledger.record(path, "tester", "c", "third")
            path.write_bytes(b"four")
            ledger.checkpoint(path, "tester", "d", "saved", source="manual-save")
            before = recovery / (uuid4().hex + ".3dm")
            after = recovery / (uuid4().hex + ".3dm")
            before.write_bytes(b"other")
            after.write_bytes(b"two")
            group = recovery / (uuid4().hex + ".json")
            write_json(group, dict(model=root.name, status="recorded", owner="tester", head="v1",
                                   before=dict(file=before.name, sha256=sha256(before)),
                                   after=dict(file=after.name, sha256=sha256(after))))
            initial = read_json(ledger.state_path)
            original = read_json(group)
            report = migration.migrate(root, ["v2"])
            self.assertEqual(report["candidates"], ["v2"])
            self.assertEqual(read_json(ledger.state_path), initial)
            with self.assertRaises(LedgerError):
                migration.migrate(root, [], confirm=report["confirm"])
            with patch.object(Ledger, "_save", side_effect=OSError("test")), self.assertRaises(OSError):
                migration.migrate(root, ["v2"], confirm=report["confirm"])
            self.assertEqual(read_json(group), original)
            self.assertFalse((root / "legacy-backup").exists())
            result = migration.migrate(root, ["v2"], confirm=report["confirm"])
            self.assertEqual((result["versions"], result["checkpoints"]), (2, 3))
            state = ledger._read()
            rows = state["versions"]
            self.assertEqual(rows["v2"]["absorbed_by"], "v3")
            self.assertEqual(rows["v2"]["size"], 3)
            self.assertEqual(rows["v3.1"]["source"], "manual-save")
            self.assertEqual(rows["v1.1"]["sha256"], sha256(before))
            self.assertEqual(read_json(group)["after"]["checkpoint"], "v2")
            if backend == "git":
                self.assertEqual(ledger._git_store()._run(["rev-list", "--count", "main"]).stdout.strip(), b"2")
            token = migration.migrate(root, action=action)["confirm"]
            if action == "rollback":
                migration.migrate(root, action=action, confirm=token)
                self.assertEqual(read_json(group), original)
                self.assertEqual(read_json(ledger.state_path), initial)
                self.assertEqual(len(list((root / "snapshots").iterdir())), 4)
                self.assertEqual(ledger._git_store()._run(["rev-list", "--count", "main"]).stdout.strip(), b"3")
            else:
                with self.assertRaises(LedgerError):
                    migration.migrate(root, action=action, confirm=token)
                future = datetime.now(timezone.utc) + timedelta(days=8)
                with patch.object(migration, "timestamp", return_value=future.isoformat()):
                    migration.migrate(root, action=action, confirm=token)
                self.assertFalse(before.exists() or after.exists())
                self.assertTrue(ledger._version_path(rows["v1.1"]).is_file())

    def test_local_purge(self):
        self.run_case("local", "purge")

    def test_git_rollback(self):
        self.run_case("git", "rollback")


if __name__ == "__main__":
    main()
