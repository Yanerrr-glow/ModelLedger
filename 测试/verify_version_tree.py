"""Offline project integration checks for version history."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
from uuid import uuid4

from test_temp import managed_temp_dir
from verify_agent import AgentWorkspace, LocalFixtureAdapter, write_json
from ledger_core import LedgerBlocked, LedgerConflict
from modelledger_ui import SaveWatcher, Workbench


class HistoryTests(TestCase):
    def setUp(self):
        self.root = self.enterContext(managed_temp_dir("tree"))
        self.store = AgentWorkspace(self.root, 19999)
        self.store.init_workspace("fixture")
        self.mid = "m_" + uuid4().hex
        self.rel = "模型/fixture.3dm"
        self.path = self.root / self.rel
        self.path.write_bytes(b"initial")
        self.ledger = self.store._ledger(self.mid, LocalFixtureAdapter())
        self.ledger.storage_mode = "local"
        self.ledger.init(self.path, "owner", "start")
        (self.ledger.root / "staged").mkdir()
        with self.store._locked() as project:
            project["models"][self.mid] = dict(model_id=self.mid, rel_path=self.rel)
            self.store._save(project)

    def action(self, action, **fields):
        return self.store.model_history(self.rel, dict(action=action, **fields))

    def scan(self):
        watcher = SaveWatcher()
        with patch("modelledger_ui.monotonic", side_effect=[1, 3]):
            watcher.scan(self.store)
            watcher.scan(self.store)

    def test_restart(self):
        self.path.write_bytes(b"save")
        self.scan()
        self.assertEqual(self.ledger.status()["head"], "v1.1")
        self.scan()
        self.assertEqual(len(self.ledger.status()["versions"]), 2)
        self.action("settings", enabled=False)
        self.path.write_bytes(b"changed offline")
        self.scan()
        self.action("settings", enabled=True, days=2)
        self.scan()
        self.assertEqual(self.ledger.status()["head"], "v1.1")
        self.assertEqual(self.ledger.status()["retention_days"], 2)
        self.path.write_bytes(b"changed again")
        self.scan()
        self.assertEqual(self.ledger.status()["head"], "v1.2")

    def test_references(self):
        self.path.write_bytes(b"before")
        app = Workbench(19999, self.root / "recent.json", None)
        data = dict(ws=str(self.root), model_id=self.mid, owner="tester", request_id="A",
                    message="backup", session="demo", draft="draft")
        reply = app.workspace_post("/api/ws/model/checkpoint", data)
        self.assertEqual(reply["version"]["version_id"], "v1.1")
        self.assertEqual(self.ledger.status()["draft"], "draft")
        self.assertTrue(app.workspace_post("/api/ws/model/checkpoint", data)["replayed"])
        self.store.issue_create("review", "review", "tester")
        self.store.issue_reference("0001", self.mid, "v1", "v1.1", None)
        for n in range(2, 5):
            self.path.write_bytes(bytes([n]))
            self.store.checkpoint(self.mid, "test", str(n), "backup")
        self.ledger.record(self.path, "tester", "submit", "published")
        with self.ledger._locked():
            state = self.ledger._read()
            for row in state["versions"].values():
                if row["kind"] == "checkpoint":
                    row["absorbed_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
            self.ledger._save(state)
        write_json(self.ledger.root / "staged" / ("rst_" + uuid4().hex + ".json"),
                   dict(source_version="v1.2", target_version="working"))
        self.action("edit", version="v1.3", pinned=True)
        self.assertEqual(self.action("clean")["cleaned"], ["v1.4"])
        self.assertEqual(self.ledger.status()["draft"], "")
        self.assertEqual(self.ledger.status()["checkpoint_bytes"], 8)
        self.assertRaises(LedgerBlocked, self.action, "switch", version="v1.4")

    def test_branch(self):
        self.path.write_bytes(b"edit")
        self.scan()
        self.path.write_bytes(b"later")
        self.action("settings", enabled=False)
        with patch.object(self.store, "_online", return_value={"online": True}):
            self.action("switch", version="v1")
            self.assertEqual(self.path.read_bytes(), b"initial")
            self.assertEqual(self.ledger.status()["versions"][-1]["source"], "switch-backup")
            self.path.write_bytes(b"another")
            self.store.checkpoint(self.mid, "tester", "more", "another")
            self.assertEqual(self.ledger.status()["versions"][-1]["parent_id"], "v1")
            self.ledger.promote("v1.2", "tester", "other branch")
            self.assertEqual(self.ledger.status()["head"], "v1.3")
            self.assertEqual(self.path.read_bytes(), b"another")

    def agent_point(self, content, request):
        capture = self.root / (request + ".3dm")
        capture.write_bytes(content)
        return self.ledger.checkpoint(capture, "agent", request, "Rhino MCP", source="agent", session="s")

    def test_unsaved_agent_edit(self):
        self.agent_point(b"in rhino memory", "a1")
        online = patch.object(self.store, "_online", return_value={"online": True})
        with online, patch.object(self.store, "_ledger", return_value=self.ledger):
            self.assertRaises(LedgerBlocked, self.store.record_model, self.rel, "u", "stale")
            self.assertRaises(LedgerBlocked, self.store.checkpoint, self.mid, "u", "b1", "stale backup")
            self.assertEqual(self.ledger.status()["head"], "v1.1")
            # Promoting keeps the warning until the working file is really saved.
            self.ledger.promote("v1.1", "u", "from checkpoint")
            self.assertRaises(LedgerBlocked, self.store.record_model, self.rel, "u", "stale")
            self.path.write_bytes(b"saved from rhino")
            result = self.store.record_model(self.rel, "u", "saved")
        self.assertEqual(Path(result["version"]["snapshot"]).read_bytes(), b"saved from rhino")

    def test_unsaved_rhino_document(self):
        self.path.write_bytes(b"older save")
        health = {"online": True, "modified": True, "active_document": str(self.path)}
        with patch.object(self.store, "_online", return_value=health):
            self.assertRaises(LedgerConflict, self.store.record_model, self.rel, "u", "stale")
        with patch("workspace_archives.probe_rhino", return_value=health):
            self.assertRaises(LedgerConflict, self.store.create_milestone, "stage", "", ["模型"], True, "u")
        self.assertEqual(self.ledger.status()["head"], "v1")

    def test_recovery_archive_expiry(self):
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        for n in range(1, 5):
            self.path.write_bytes(bytes([n]))
            self.store.checkpoint(self.mid, "t", str(n), "copy")
        with self.ledger._locked():
            state = self.ledger._read()
            state["head"] = "v1"
            for row in state["versions"].values():
                if row["kind"] == "checkpoint":
                    row.update(source="migrated", parent_id="v1", created_at=old)
            state["versions"]["v1.3"]["created_at"] = datetime.now(timezone.utc).isoformat()
            self.ledger._save(state)
        self.action("edit", version="v1.2", pinned=True)
        self.action("edit", version="v1.4", parent_id="v1.1")
        # v1.1 has a child, v1.2 is pinned, v1.3 is recent.
        self.assertEqual(self.action("clean")["cleaned"], ["v1.4"])

    def test_watch_failure(self):
        self.path.write_bytes(b"save")
        watcher = SaveWatcher()
        clock = patch("modelledger_ui.monotonic", side_effect=[1, 3, 3, 10, 40, 40])
        blocked = patch.object(self.store, "_finish_pending_edit", side_effect=[LedgerBlocked("核对中断编辑"), None])
        with clock, blocked as finish, self.assertLogs(level="ERROR") as logs:
            watcher.scan(self.store)
            watcher.scan(self.store)
            detail = watcher.annotate(self.store.root, self.store.model_detail(self.rel))
            self.assertEqual(detail["save_watch_error"], "核对中断编辑")
            watcher.scan(self.store)  # still backing off
            self.assertEqual(finish.call_count, 1)
            watcher.scan(self.store)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.ledger.status()["head"], "v1.1")
        self.assertFalse(watcher.errors)


if __name__ == "__main__":
    main()
