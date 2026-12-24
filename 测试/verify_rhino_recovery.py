"""Host-free integration checks with real project locks, journal and Ledger."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from runpy import run_path
import subprocess
import sys
from time import sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_temp import managed_temp_dir

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ledger_core import Container, Ledger, LedgerBlocked, LedgerConflict
from rhino_recovery import Recovery, edit_message, recovery_enabled, set_recovery_enabled
from rhino_layer_fingerprint import LAYER_INDEX_ALGORITHM, SHARED_CATEGORIES
from rhino_mcp import NOTE, Server
from rhino_preview import read_layer_index
from rhino_router import Router, check_script, project_for
import json
from workspace_store import WorkspaceStore


class Fixture:
    def containers(self, snapshot):
        return [Container("layer", "A", "A")]


class TestRecovery(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(managed_temp_dir("recovery"))
        self.enterContext(patch.dict(os.environ, MODELLEDGER_STATE_DIR=str(self.root / "settings")))
        self.assertFalse(recovery_enabled())
        set_recovery_enabled(True)
        store = WorkspaceStore(self.root)
        store.init_workspace("fixture")
        self.path = self.root / "模型" / "fixture.3dm"
        self.path.write_text("disk")
        self.doc = [1, 2, str(self.path)]
        self.live = "unsaved"
        model = "m_" + uuid4().hex
        self.ledger = Ledger(store._internal("models", model), Fixture(), storage="local")
        self.ledger.init(self.path, "test", "init")
        with store._locked() as project:
            project["models"][model] = dict(model_id=model, rel_path="模型/fixture.3dm")
            store._save(project)
        self.a, self.b = self.client("A"), self.client("B")

    def client(self, owner):
        client = Recovery(self.root, 1, owner, owner)
        client._host = self.host
        client._ledger = lambda model: self.ledger
        return client

    def host(self, request):
        if request:
            self.assertEqual(self.doc, request["doc"])
            Path(request["path"]).write_text(self.live)
            return dict(layers={"A": self.live}, shared="")
        return self.doc.copy()

    def snapshot(self, version):
        return Path(next(row["snapshot"] for row in self.ledger.status()["versions"]
                         if row["version_id"] == version))

    def test_checkpoint_reuse_and_indexes(self):
        self.a._host, *_ = self.fingerprint_host(fail_on=None)
        self.a.idle = 0
        _, first = self.a.edit("run_python", "first", self.add)
        _, second = self.a.edit("run_python", "second", self.add)
        self.assertEqual(first["version"], second["recovery"])
        self.assertEqual(second["version"], "v1.3")
        self.live += "manual"
        _, third = self.a.edit("run_python", "third", self.add)
        self.assertEqual(third["recovery"], "v1.4")
        self.assertEqual(self.snapshot("v1.4").read_text(), "unsaved++manual")
        self.assertFalse(list(self.a.folder.glob("*.3dm")))
        rows = self.ledger.status()["versions"][1:]
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertEqual((row["kind"], row["session"], row["source"]), ("checkpoint", "A", "agent"))
            self.assertNotIn("git_commit", row)
            self.assertIsNotNone(read_layer_index(self.ledger.root, row))

    def test_changing_file_headers_and_noop(self):
        def snapshot(request):
            data = self.host(request)
            if request:
                Path(request["path"]).write_text(f"{uuid4().hex}:{self.live}")
            return data

        self.a.idle = 0
        self.a._host = snapshot
        _, first = self.a.edit("run_python", "first", self.add)
        _, noop = self.a.edit("run_python", "noop", lambda: {"result": {}})
        _, last = self.a.edit("run_python", "last", self.add)
        self.assertEqual(noop["status"], "unchanged")
        self.assertEqual(noop["checkpoint"], first["checkpoint"])
        self.assertEqual(last["recovery"], first["checkpoint"])
        self.assertEqual(len(self.ledger.status()["versions"]), 4)
        self.assertFalse(list(self.a.folder.glob("*.3dm")))

    def test_legacy_file_group_keeps_original_for_migration(self):
        before = self.a._snapshot(self.doc)
        self.add()
        after = self.a._snapshot(self.doc)
        for capture in (before, after):
            legacy = uuid4().hex + ".3dm"
            (self.a.folder / capture["file"]).rename(self.a.folder / legacy)
            capture["file"] = legacy
        group = dict(id=uuid4().hex, doc=self.doc, model=self.ledger.root.name,
                     head="v1", owner="A", session="A", before=before, after=after, status="pending",
                     edits=[dict(tool="run_python", before=before, after=after["file"], layers=["A"],
                                 shared=False, result="ok")])
        self.a._save(group)
        self.assertEqual(self.a.finish()["version"], "v1.1")
        self.assertTrue((self.a.folder / after["file"]).exists())

    def test_checkpoint_retry_after_lost_ack(self):
        self.a.idle = 0
        original = self.ledger.checkpoint

        def fail_after_commit(*args, **kwargs):
            result = original(*args, **kwargs)
            if result["version"]["version_id"] == "v1.2":
                raise OSError("ack lost")
            return result

        with patch.object(self.ledger, "checkpoint", side_effect=fail_after_commit):
            _, report = self.a.edit("run_python", "first", self.add)
        self.assertEqual(report["status"], "archive_failed")
        self.assertEqual(self.a.finish()["version"], "v1.2")
        self.assertFalse(list(self.a.folder.glob("*.3dm")))
        self.assertEqual(len(self.ledger.status()["versions"]), 3)

    def add(self):
        old = self.live
        sleep(.01)
        self.live = old + "+"
        return {"result": {}}

    def test_router_policy(self):
        for script in ("layer.IsVisible = false; doc.Objects.AddMesh(m);",
                       "rs.LayerVisible('道_v02',False)", "rs.HideObjects(ids); rs.AddLayer('新')",
                       "_-Layer _Off backup"):
            with self.assertRaises(ValueError):
                check_script("run_python", {"script":script})
        check_script("run_csharp", {"script":"layer.IsVisible = false;"})
        check_script("run_python", {"script":"doc.Objects.AddMesh(m)"})
        with self.assertRaises(ValueError):
            project_for(self.a.folder / "internal.3dm")
        with self.assertRaises(LedgerBlocked):
            self.a.edit("run_python", "id", self.add, expected_doc=[1, 100, str(self.path)])

    def test_router_slots_and_record(self):
        slots = [dict(slotId="first", pid=1, port=1), dict(slotId="second", pid=2, port=2)]
        def upstream(msg):
            params = msg["params"]
            if params["name"] == "list_slots":
                return {"result":{"content":[{"text":json.dumps({"payload":slots})}]}}
            self.assertEqual(params["arguments"]["slot"], "first")
            self.assertNotIn(NOTE, params["arguments"])
            return self.add()
        router = Router(upstream, "shared")
        self.a.idle = 0
        def request(i, **args):
            return router.handle(dict(id=i,method="tools/call",params=dict(name="run_python",arguments=args)))
        with patch("rhino_router.run",return_value=self.doc), patch("rhino_router.Recovery",return_value=self.a):
            with self.assertRaises(ValueError):
                request(1)
            with self.assertRaises(ValueError):
                request(2,slot="second")
            with self.assertRaises(ValueError):
                request(3,slot="first",script="rs.LayerVisible('backup',False)")
            # The note is for people: it skips the script check and becomes the message.
            report = json.loads(request(4,slot="first",script="rs.HideObject(a)",
                                        **{NOTE: " P09 酒店：撤下旧版屋顶，\n改为两级退台 "})["result"]["content"][-1]["text"])["modelledger"]
            self.assertEqual((report["version"], report["status"]), ("v1.2", "recorded"))
            self.assertEqual([v["message"] for v in self.ledger.status()["versions"]],
                             ["init", "编辑前自动存档", "P09 酒店：撤下旧版屋顶， 改为两级退台"])
            with self.assertRaises(ValueError):
                request(4,slot="first")
            self.assertEqual(self.live, "unsaved+")
            self.assertEqual(self.path.read_text(), "disk")

    def test_note_parameter(self):
        tools = [dict(name=n, inputSchema=dict(type="object", properties={"script": {}}, required=["script"]))
                 for n in ("run_python", "list_objects", "list_slots", "g1_start", "save_doc")]
        router = Router(lambda msg: {"result": {"tools": json.loads(json.dumps(tools))}}, "A")
        listed = router.handle(dict(id=1, method="tools/list"))["result"]["tools"]
        tools = [t for t in tools if t["name"] != "list_slots"]  # only the official router has slots
        with patch("rhino_mcp.call", return_value={"result": {"tools": tools}}):
            direct = Server(self.a).list_tools()
        for rows in (listed, direct):
            wants = {t["name"] for t in rows if NOTE in t["inputSchema"].get("required", [])}
            self.assertEqual(wants, {"run_python"})
        self.assertEqual(tools[0]["inputSchema"]["required"], ["script"])
        server = Server(self.a)
        seen = []
        def call(port, message):
            seen.append(message)
            return {"result": {"tools": tools}} if message["method"] == "tools/list" else self.add()
        with patch("rhino_mcp.call", side_effect=call):
            server.handle(dict(id=2, method="tools/call", params=dict(name="run_python",
                               arguments={"script": "x", NOTE: "入口：加宽台阶"})))
        self.assertEqual(seen[-1]["params"]["arguments"], {"script": "x"})
        self.assertEqual(self.ledger.status()["versions"][-1]["message"], "入口：加宽台阶")

    def test_message_without_note(self):
        def text(layers, shared=False, result="ok", **extra):
            return edit_message(dict(layers=layers, shared=shared, result=result, **extra))
        self.assertEqual(text(["体块::P09::墙", "体块::P09::玻璃", "地形"]), "未填说明：P09等 2 处，3 个图层")
        self.assertEqual(text(["体块::P09::墙", "体块::P09::玻璃"]), "未填说明：P09，2 个图层")
        self.assertEqual(text(["景观::绿地"], True), "未填说明：绿地")
        self.assertEqual(text([], True), "未填说明：材质、图块等共享资源")
        self.assertEqual(text([], result="error", note="入口：加宽台阶"), "入口：加宽台阶（执行报错）")
        _, report = self.a.edit("run_python", "1", self.add, note="长" * 200)
        self.assertEqual(len(self.ledger.status()["versions"][-1]["message"]), 80)
        self.a.edit("run_python", "2", self.add, note={"bad": 1})
        self.assertEqual(self.ledger.status()["versions"][-1]["message"], "未填说明：A")

    def test_hidden_growth_report(self):
        def snapshot(request):
            data = self.host(request)
            if request:
                data["hidden"] = {"旧方案": 1 if self.live.endswith("+") else 0}
            return data
        self.a._host = snapshot
        self.a.idle = 0
        report = self.a.edit("run_python", "a", self.add)[1]
        self.assertEqual(report["more_hidden"], ["旧方案"])
        self.assertEqual(report["version"], "v1.2")
        report = self.a.edit("run_python", "b", lambda: {"result": {}})[1]
        self.assertNotIn("more_hidden", report)

    def test_legacy_pending_group_settles_before_new_fingerprint_group(self):
        first = self.a.edit("run_python", "old", self.add)[1]
        self.assertNotIn("algorithm", self.a.status()["before"])
        client = self.client("A")

        def indexed_host(request):
            data = self.host(request)
            if not request or request["legacy"]:
                return data
            path = "旧方案" if self.live == "unsaved+" else "已改名"
            row = dict(full_path=path, name=path, parent_layer_id="", attributes=path, properties="same",
                       content=self.live, object_count=1)
            return dict(algorithm=LAYER_INDEX_ALGORITHM, layers={"stable-id": row},
                        shared=dict.fromkeys(SHARED_CATEGORIES, "same"), hidden={"stable-id": 1})

        client._host = indexed_host
        client.idle = 0
        second = client.edit("run_python", "new", self.add)[1]
        self.assertEqual(client.status(first["id"])["version"], "v1.2")
        self.assertEqual(second["version"], "v1.3")
        self.assertEqual(second["layers"], ["已改名"])
        self.assertNotIn("more_hidden", second)

    def test_host_fallback_sticks_to_one_algorithm_and_snapshot_per_capture(self):
        self.a._host, writes, algorithms, reads = self.fingerprint_host(fail_on="unsaved")
        _, first = self.a.edit("run_python", "first", self.add)
        self.assertEqual(first["status"], "pending")
        _, second = self.a.edit("run_python", "second", self.add)
        self.assertEqual(second["id"], first["id"])
        group = self.a.finish()
        self.assertEqual(group["version"], "v1.3")
        self.assertNotIn("algorithm", group["before"])
        self.assertNotIn("algorithm", group["after"])
        self.assertIn("unsupported fingerprint", group["layer_index_error"])
        self.assertEqual(algorithms, [False, True, True, True, True])
        self.assertEqual(len(set(writes)), 4)
        self.assertEqual(reads, writes)

    def test_post_edit_fallback_reuses_baseline_after_finish_confirmation(self):
        self.a._host, writes, algorithms, reads = self.fingerprint_host(fail_on="unsaved++")
        self.a.edit("run_python", "first", self.add)

        def interrupted():
            self.add()
            raise TimeoutError("simulated lost acknowledgment")

        _, report = self.a.edit("run_python", "second", interrupted)
        self.assertEqual(report["status"], "interrupted")
        group = self.a.finish(confirm=report["id"])
        self.assertEqual(group["version"], "v1.3")
        self.assertIn("unsupported fingerprint", group["layer_index_error"])
        for record in (group["before"], group["after"], *(edit["before"] for edit in group["edits"])):
            self.assertNotIn("algorithm", record)
        self.assertEqual(algorithms, [False, False, False, False, True, True, True])
        self.assertEqual(len(writes), 4)
        self.assertEqual(len(reads), 6)

    def fingerprint_host(self, fail_on):
        writes, algorithms, reads = [], [], []

        def write_snapshot(path, _):
            writes.append(path)
            Path(path).write_text(self.live)
            return True

        def read_snapshot(path):
            reads.append(path)
            return SimpleNamespace(content=Path(path).read_text(), Dispose=lambda: None)

        def fingerprints(model, legacy=False, *, display=False):
            algorithms.append(legacy)
            if legacy:
                return {"layers": {"A": model.content}, "shared": ""}
            if model.content == fail_on:
                raise ValueError("unsupported fingerprint")
            row = dict(full_path="A", name="A", parent_layer_id="", attributes="a", properties="p",
                       content=model.content, object_count=1)
            return dict(algorithm=LAYER_INDEX_ALGORITHM, layers={"A": row},
                        shared=dict.fromkeys(SHARED_CATEGORIES, "same"))

        doc = SimpleNamespace(RuntimeSerialNumber=self.doc[1], Path=self.doc[2], Modified=True,
                              Write3dmFile=write_snapshot)
        rhino = SimpleNamespace(RhinoDoc=SimpleNamespace(ActiveDoc=doc),
                                FileIO=SimpleNamespace(FileWriteOptions=SimpleNamespace,
                                                       File3dm=SimpleNamespace(Read=read_snapshot)))
        host = Path(__file__).resolve().parents[1] / "src/rhino_recovery_host.py"
        run = run_path(str(host), init_globals={"__rhino_doc__": doc, "layer_fingerprints": fingerprints})["run_request"]

        def call(request):
            with patch.dict(sys.modules, Rhino=rhino):
                return run(request)

        return call, writes, algorithms, reads

    def test_group_switch_and_idle(self):
        a = self.a
        _, report = a.edit("run_python", "1", self.add)
        a.edit("run_csharp", "2", self.add)
        self.assertEqual(self.snapshot(report["recovery"]).read_text(), "unsaved")
        self.assertEqual(a.finish(idle=True), {})
        self.b.edit("run_command", "3", self.add)
        self.assertEqual(a.status(report["id"])["version"], "v1.3")
        with patch("rhino_recovery.time", return_value=1e12):
            self.assertEqual(self.b.finish(idle=True)["version"], "v1.4")
        self.assertEqual([v["committer"] for v in self.ledger.status()["versions"]], ["test", "A", "A", "A", "B"])
        self.assertEqual(self.path.read_text(), "disk")

    def test_global_switch(self):
        set_recovery_enabled(False)
        with patch.object(self.a, "_snapshot", side_effect=AssertionError):
            self.assertEqual(self.a.edit("run_python", "1", self.add)[1]["status"], "disabled")
        self.assertFalse(self.a.status())
        set_recovery_enabled(True)
        def disable_during_edit():
            set_recovery_enabled(False)
            return self.add()
        group = self.a.edit("run_python", "2", disable_during_edit)[1]
        self.assertEqual(group["status"], "pending")
        self.assertEqual(self.b.edit("run_python", "3", self.add)[1]["status"], "disabled")
        self.assertEqual(self.a.status(group["id"])["version"], "v1.2")
        self.assertEqual(self.snapshot(group["recovery"]).read_text(), "unsaved+")
        self.assertEqual(self.live, "unsaved+++")
        self.ledger.checkout("other", "layer")
        self.assertRaises(LedgerBlocked, self.b.edit, "run_python", "4", self.add)

    def test_workbench_process_switch(self):
        for enabled in (False, True):
            script = (
                "from modelledger_ui import Workbench; from pathlib import Path; "
                "app = Workbench(1, Path('recent.json'), None); "
                f"assert app.post('/api/config/rhino-auto-record', {{'enabled': {enabled}}})"
                f" == {{'enabled': {enabled}}}"
            )
            subprocess.run([sys.executable, "-B", "-c", script], check=True,
                           cwd=Path(__file__).resolve().parents[1] / "src", timeout=20)
            for client in (self.a, self.b):
                report = client.edit("run_python", str(enabled), lambda: {"result": {}})[1]
                self.assertEqual(report["status"], "pending" if enabled else "disabled")

    def test_block_and_unmanaged(self):
        with patch.object(self.a, "_snapshot", side_effect=OSError):
            self.assertRaises(OSError, self.a.edit, "run_python", "1", self.add)
        self.ledger.checkout("other", "layer")
        self.assertRaises(LedgerBlocked, self.a.edit, "run_python", "2", self.add)
        self.assertEqual(self.live, "unsaved")
        self.doc[2] = str(self.path.with_name("other.3dm"))
        self.assertEqual(self.a.edit("run_python", "3", self.add)[1]["status"], "unmanaged")
        self.assertEqual(self.live, "unsaved+")

    def test_interrupted_retry(self):
        def timeout():
            self.add()
            raise TimeoutError()
        report = self.a.edit("run_python", "1", timeout)[1]
        self.assertEqual(report["status"], "interrupted")
        self.assertRaises(LedgerBlocked, self.b.edit, "run_python", "2", self.add)
        self.assertEqual(self.a.finish(confirm=report["id"])["version"], "v1.2")
        self.assertEqual(self.live, "unsaved+")

    def test_record_replay_after_lost_ack(self):
        self.a.edit("run_python", "1", self.add)
        with patch.object(self.a, "_save", side_effect=OSError):
            self.assertRaises(OSError, self.a.finish)
        self.assertEqual(self.client("A").finish()["version"], "v1.2")
        self.assertEqual(len(self.ledger.status()["versions"]), 3)

    def test_snapshot_failure_after_edit(self):
        def fail_after(doc, **options):
            if self.live.endswith("+"):
                raise OSError("disk full")
            return snapshot(doc, **options)
        snapshot = self.a._snapshot
        with patch.object(self.a, "_snapshot", side_effect=fail_after):
            response, report = self.a.edit("run_python", "1", self.add)
        self.assertEqual(response, {"result": {}})
        self.assertEqual((report["edit"], report["status"]), ("ok", "interrupted"))
        self.assertEqual(self.client("A").finish(confirm=report["id"])["version"], "v1.2")

    def test_changed_recovery_file(self):
        self.a.edit("run_python", "1", self.add)
        self.snapshot(self.a.status()["after"]["checkpoint"]).write_text("changed")
        self.assertRaises(LedgerBlocked, self.a.finish)
        self.assertEqual(self.a.status()["status"], "archive_failed")
        self.assertEqual(self.ledger.status()["head"], "v1.2")

    def test_changed_head(self):
        self.a.edit("run_python", "1", self.add)
        self.path.write_text("other")
        self.ledger.record(self.path, "other", "other", "other")
        self.assertRaises(LedgerConflict, self.a.finish)
        group = self.a.status()
        self.assertEqual(group["status"], "archive_failed")
        self.assertEqual(self.a.finish(park=group["id"])["status"], "parked")
        self.assertTrue(self.snapshot(group["after"]["checkpoint"]).is_file())

    def test_duplicate_and_boundary(self):
        server = Server(self.a)
        server.tools = {"run_python": {}}
        message = dict(method="tools/call", id=11, params=dict(name="run_python"))
        with patch("rhino_mcp.call", side_effect=lambda *_: self.add()):
            server.handle(message)
            self.assertRaises(ValueError, server.handle, message)
        self.assertEqual(self.live, "unsaved+")
        report = self.a.edit("close_doc", "12", lambda: {"result": {}})[1]
        self.assertEqual(report["status"], "boundary")
        self.assertEqual(self.ledger.status()["head"], "v1.2")

    def test_parallel(self):
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(c.edit, "run_python", "1", self.add) for c in (self.a, self.b)]
            for job in jobs:
                job.result()
        self.a.finish()
        self.assertEqual(self.live, "unsaved++")
        self.assertEqual(self.ledger.status()["head"], "v1.3")

    def test_noop_read_document_and_error(self):
        server = Server(self.a)
        server.tools = {"get_viewport_image": {}}
        with patch("rhino_mcp.call", return_value={"result": {}}):
            server.handle(dict(method="tools/call", id=1, params=dict(name="get_viewport_image")))
        self.assertFalse(self.a.status())
        self.a.edit("run_python", "2", lambda: {"result": {}})
        self.assertEqual(self.a.finish()["status"], "unchanged")
        self.a.edit("run_python", "3", self.add)
        self.doc[1] += 1
        def partial():
            self.add()
            return {"result": {"isError": True}}
        report = self.a.edit("run_python", "4", partial)[1]
        self.assertEqual((report["edit"], report["version"]), ("error", "v1.3"))


if __name__ == "__main__":
    unittest.main()
