"""Verify workbench reads with two disposable models and one failed publish recovery."""

import json
import unittest

from contract_suite import MappingAdapter
from ledger_core import Ledger, LedgerError
from test_temp import managed_temp_dir
from verify_workspace import serve
from workspace_store import WorkspaceStore


class WorkspaceWarning(unittest.TestCase):
    def test_two_models(self):
        with managed_temp_dir("workspace-warning") as output:
            store = WorkspaceStore(output / "project")
            store.init_workspace("发布恢复测试")
            adapter = MappingAdapter()
            ledgers = {}
            fixture = {"containers": {"entry": {"name": "入口", "path": "入口", "value": 1}}, "shared": {}}
            with store._locked() as project:
                for key in "ab":
                    model_id = "m_" + key * 32
                    relative = f"模型/{key}.3dm"
                    source = store.root / relative
                    adapter.write(source, fixture)
                    ledger = Ledger(store._ledger(model_id).root, adapter, storage="git")
                    ledger.init(source, "tester", "初始版本")
                    project["models"][model_id] = {"model_id": model_id, "rel_path": relative}
                    ledgers[key] = ledger
                store._save(project)

            warned, healthy = ledgers["a"], ledgers["b"]
            warned_path, healthy_path = (store.root / f"模型/{key}.3dm" for key in "ab")
            fixture["containers"]["entry"]["value"] = 2
            adapter.write(warned_path, fixture)
            adapter.write(healthy_path, fixture)
            healthy.checkpoint(healthy_path, "tester", "normal-cp", "正常模型检查点")
            checkout = healthy.checkout("other", "entry")
            self.assertEqual(store.workspace_summary()["model_warnings"], [])
            archive = store.create_milestone("文本归档", "", ["文本"], False, "tester")
            self.assertEqual(archive["workspace"]["active_checkouts"][0]["checkout_id"], checkout["checkout_id"])

            git = warned._git_store()
            commit = git._run(["rev-parse", "main"]).stdout.decode().strip()
            marker = "refs/modelledger/pending/v2-" + "0" * 64
            git._run(["update-ref", marker, commit])
            with serve(output, "offline", 19999, store.root) as client:
                summary = client.mutate("open")["workspace"]
                self.assertEqual(summary["tracked_model_count"], 2)
                self.assertEqual(summary["active_checkout_count"], 1)
                self.assertEqual(summary["active_checkouts"][0]["checkout_id"], checkout["checkout_id"])
                warning, = summary["model_warnings"]
                self.assertEqual(warning["rel_path"], "模型/a.3dm")
                self.assertTrue(warning["recovery_warning"])

                rows = self.model_rows(client)
                self.assertEqual(rows["a.3dm"]["recovery_warning"], warning["recovery_warning"])
                self.assertNotIn("recovery_warning", rows["b.3dm"])
                normal = client.detail("模型/b.3dm")["status"]
                self.assertEqual(normal["head"], "v1.1")
                self.assertEqual(normal["checkouts"][0]["checkout_id"], checkout["checkout_id"])
                self.assertNotIn("recovery_warning", normal)

                checkpoint = warned.checkpoint(warned_path, "tester", "warned-cp", "异常模型检查点")["version"]
                detail = client.detail("模型/a.3dm")["status"]
                self.assertEqual(detail["head"], checkpoint["version_id"])
                self.assertEqual(detail["recovery_warning"], warning["recovery_warning"])
                with self.assertRaisesRegex(LedgerError, "Git 中断恢复失败"):
                    warned.record(warned_path, "tester", "blocked", "待核对时提交")
                self.assertEqual(git._run(["rev-parse", marker]).stdout.decode().strip(), commit)

                git._run(["update-ref", "-d", marker])
                self.assertEqual(client.read("tree", path="")["workspace"]["model_warnings"], [])
                self.assertNotIn("recovery_warning", client.detail("模型/a.3dm")["status"])

                original = warned.state_path.read_bytes()
                without_head = json.loads(original)
                without_head["head"] = "v99"
                without_owner = json.loads(original)
                without_owner["checkouts"] = json.loads(healthy.state_path.read_bytes())["checkouts"]
                del without_owner["checkouts"][checkout["checkout_id"]]["owner"]
                for broken in (b"{", json.dumps(without_head).encode("utf-8"),
                               json.dumps(without_owner).encode("utf-8")):
                    with self.subTest(broken=broken[:1], size=len(broken)):
                        warned.state_path.write_bytes(broken)
                        summary = client.read("tree", path="")["workspace"]
                        problem, = summary["model_warnings"]
                        self.assertEqual(problem["rel_path"], "模型/a.3dm")
                        self.assertTrue(problem["status_error"])
                        self.assertEqual(summary["active_checkout_count"], 1)
                        rows = self.model_rows(client)
                        self.assertTrue(rows["a.3dm"]["tracked"])
                        self.assertIn("status_error", rows["a.3dm"])
                        for field in ("dirty", "head", "checkouts"):
                            self.assertNotIn(field, rows["a.3dm"])
                        unreadable = client.detail("模型/a.3dm")
                        self.assertIn("status_error", unreadable)
                        self.assertNotIn("status", unreadable)
                        self.assertEqual(client.detail("模型/b.3dm")["status"], normal)
                        self.assertEqual(warned.state_path.read_bytes(), broken)
                        with self.assertRaises((ValueError, KeyError, StopIteration)):
                            store.create_milestone("未完成归档", "", ["模型"], True, "tester")
                        self.assertFalse((store.root / "未完成归档").exists())

                renamed = warned_path.with_name("renamed.3dm")
                warned_path.rename(renamed)
                tree = client.read("tree", path="模型")
                self.assertEqual(tree["missing_models"], [])
                self.assertEqual(client.detail("模型/renamed.3dm")["rename_candidates"], [])
                self.assertEqual(tree["workspace"]["model_warnings"][0]["rel_path"], "模型/a.3dm")

    @staticmethod
    def model_rows(client):
        return {entry["name"]: entry["model_info"] for entry in client.read("tree", path="模型")["entries"]}


if __name__ == "__main__":
    unittest.main(verbosity=2)
