"""Exercise deletion of saved versions with local and Git stores, no Rhino session."""
from pathlib import Path
import sys
from unittest import TestCase, main
from unittest.mock import patch

from test_temp import managed_temp_dir

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import history_delete
from ledger_core import Ledger, LedgerError
from workspace_common import read_json


class Adapter:
    def containers(self, path):
        return []


class DeleteTests(TestCase):
    def run_case(self, backend):
        with managed_temp_dir("history-delete") as tmp:
            path, root = tmp / "work.3dm", tmp / "repo"
            ledger = Ledger(root, Adapter(), storage=backend)
            path.write_bytes(b"v1")
            ledger.init(path, "tester", "first")
            for n in range(2, 6):
                path.write_bytes(b"v%d" % n)
                ledger.record(path, "tester", f"r{n}", f"note {n}")
                if n == 3:
                    path.write_bytes(b"side")
                    ledger.checkpoint(path, "tester", "side", "saved", source="manual-save")
                    with ledger._locked():
                        state = ledger._read()
                        state["head"] = "v3"
                        ledger._save(state)
            before = read_json(ledger.state_path)
            old = before["versions"]
            for bad in (["v1"], ["v3.1"], ["v5"], ["v9"], []):
                with self.assertRaises(LedgerError):
                    history_delete.delete(root, bad)
            report = history_delete.delete(root, ["v2", "v3"])
            self.assertEqual(read_json(ledger.state_path), before)
            self.assertEqual(report["moved"], {"v3.1": "v1", "v4": "v1"})
            with self.assertRaises(LedgerError):
                history_delete.delete(root, ["v2"], confirm=report["confirm"])
            with patch.object(Ledger, "_save", side_effect=OSError("test")), self.assertRaises(OSError):
                history_delete.delete(root, ["v2", "v3"], confirm=report["confirm"])
            self.assertEqual(read_json(ledger.state_path), before)
            self.assertTrue(all((root / r["snapshot"]).is_file() for r in old.values()))
            if backend == "git":
                self.assertEqual(ledger._git_store()._run(["rev-list", "--count", "main"]).stdout.strip(), b"5")

            result = history_delete.delete(root, ["v2", "v3"], confirm=report["confirm"])
            self.assertEqual((result["applied"], result["not_removed"]), (True, []))
            rows = ledger._read()["versions"]
            self.assertEqual(list(rows), ["v1", "v3.1", "v4", "v5"])
            for key, row in rows.items():
                self.assertEqual(row["sha256"], old[key]["sha256"])
                self.assertTrue(ledger._version_path(row).is_file())
            self.assertFalse(any((root / old[k]["snapshot"]).exists() for k in ("v2", "v3")))
            self.assertFalse(list(root.glob("rebuild-*")))
            if backend == "git":
                git = ledger._git_store()
                self.assertEqual(git._run(["rev-list", "--count", "main"]).stdout.strip(), b"3")
                self.assertEqual(git._run(["rev-parse", "main"]).stdout.decode().strip(), rows["v5"]["git_commit"])
                self.assertEqual(git._run(["log", "-1", "--format=%s", "main"]).stdout.strip(), b"v5: note 5")
                self.assertFalse(git.verify_objects(rows["v5"]["git_commit"], old["v2"]["git_blob"]))
                snapshot = root / rows["v4"]["snapshot"]
                snapshot.unlink()
                self.assertEqual(ledger._version_path(rows["v4"]).read_bytes(), b"v4")
            # Later work continues on the rewritten history, and old request ids stay spent.
            path.write_bytes(b"next")
            self.assertEqual(ledger.record(path, "tester", "r6", "next")["version"]["version_id"], "v6")
            with self.assertRaises(LedgerError):
                ledger.record(path, "tester", "r2", "note 2")
            self.assertFalse(ledger.display_summary("v3").get("display_only"))

    def test_local(self):
        self.run_case("local")

    def test_git(self):
        self.run_case("git")


if __name__ == "__main__":
    main()
