"""Display checkpoint folding at the workspace / ledger boundary."""
from hashlib import sha256
from unittest import TestCase, main
from unittest.mock import patch
from uuid import uuid4

import verify_version_tree as tree
from ledger_core import LedgerConflict
from modelledger_ui import SaveWatcher
from rhino_recovery import display_only


def proof(port, action, *, snapshot):
    text = snapshot.read_text()
    model, view, document = ("A", "0", "D") if text == "initial" else text.split()
    return {k: sha256(v.encode()).hexdigest()
            for k, v in dict(model=model, view=view, document=document).items()}


class DisplayTests(TestCase):
    setUp = tree.HistoryTests.setUp

    def save(self, view, model="A", document="D", *, classify=True):
        self.path.write_text(f"{model} {view} {document}")
        row = self.ledger.checkpoint(self.path, "tester", uuid4().hex, "save", source="manual-save")["version"]
        key = row["version_id"]
        if classify:
            self.classify(key)
        return key

    def classify(self, key):
        with patch("modelledger_ui.run_workbench", proof):
            SaveWatcher.classify(self.store, self.mid, key)

    def rows(self):
        return self.ledger._read()["versions"]

    def test_burst_and_return(self):
        keys = [self.save(i, classify=False) for i in range(1, 6)]
        old = self.rows()[keys[0]]
        for key in keys:
            self.classify(key)
        self.assertEqual(list(self.rows()), ["v1", keys[-1]])
        self.assertEqual(self.ledger.display_summary("v1")["display_saves"], 5)
        self.assertFalse(self.ledger.display_summary(keys[2])["review_required"])
        self.assertFalse((self.ledger.root / old["snapshot"]).exists())
        with self.assertRaises(LedgerConflict):
            self.ledger.checkpoint(self.path, "tester", old["request_id"], "save", source="manual-save")
        self.save(0)
        self.assertEqual(list(self.rows()), ["v1"])
        self.assertEqual(self.save(1), "v1.7")

    def test_mixed(self):
        first = self.save(1)
        mixed = self.save(2, "B")
        self.save(3, "B")
        self.assertNotIn("review_required", self.ledger.display_summary(first))
        self.assertFalse(self.ledger.display_summary(mixed)["review_required"])
        self.save(4, "B", "X")
        self.assertNotIn("review_required", self.ledger.display_summary(mixed))
        self.assertEqual(len(self.rows()), 5)

    def test_pinned_and_edited(self):
        for change in ({"pinned": True}, {"message": "keep"}, {"branch_label": "design"}):
            key = self.save(uuid4().hex)
            self.ledger.edit_node(key, "owner", change)
            self.save(uuid4().hex)
            self.assertIn(key, self.rows())

    def test_reference(self):
        key = self.save(1)
        with patch.object(self.store, "_history_references", return_value={key}):
            self.save(2)
            self.save(3)
        self.assertIn(key, self.rows())
        self.assertEqual(len(self.rows()), 3)

    def test_branch(self):
        first = self.save(1)
        other = self.save(2, "B")
        with self.ledger._locked():
            state = self.ledger._read()
            state["head"] = first
            self.ledger._save(state)
        tip = self.save(3)
        self.assertEqual(self.rows()[other]["parent_id"], first)
        self.assertEqual(self.rows()[tip]["parent_id"], first)
        self.ledger.edit_node(tip, "tester", {"parent_id": other})
        self.assertNotIn("review_required", self.ledger.display_summary(other))

    def test_failed_publication_keeps_snapshots(self):
        self.save(1)
        key = self.save(2, classify=False)
        with patch.object(type(self.ledger), "_save", side_effect=OSError), self.assertRaises(OSError):
            self.classify(key)
        self.assertEqual(len(self.rows()), 3)
        for row in self.rows().values():
            self.ledger._version_path(row)

    def test_incomplete_proof(self):
        key = self.save(1, classify=False)
        with patch("modelledger_ui.run_workbench", return_value={}):
            SaveWatcher.classify(self.store, self.mid, key)
        self.save(2)
        self.assertEqual(len(self.rows()), 3)
        self.assertNotIn("review_required", self.ledger.display_summary("v1"))
        a = dict(model="M", view="1", document="D")
        for b in ({}, dict(a, view="2", document=None), dict(a, view="2", model="B")):
            self.assertFalse(display_only({"display": a}, {"display": b}))


if __name__ == "__main__":
    main()
