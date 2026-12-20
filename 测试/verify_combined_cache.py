"""Offline publication checks for the combined Rhino version capture."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
from runpy import run_path
import sys
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_temp import managed_temp_dir

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ledger_core import Container, Ledger, LedgerBlocked, LedgerConflict, LedgerError
from workspace_store import WorkspaceStore
from rhino_adapter import RhinoAdapter
from rhino_layer_fingerprint import LAYER_INDEX_ALGORITHM, SHARED_CATEGORIES
from rhino_preview import read_layer_index, read_version_cache


LAYER = {"id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "name": "Walls",
         "full_path": "Building::Walls", "parent_layer_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
         "object_count": 0}


def capture_fixture(_snapshot, _png):
    """Return the host payload with no embedded PNG, exercising the SVG fallback."""
    summary = {"units": "Millimeters", "layers": [dict(LAYER)], "layer_count": 1,
               "objects": [], "object_count": 0, "file_object_count": 0,
               "block_definition_count": 0, "bounds": None}
    layer = {key: value for key, value in LAYER.items() if key != "id"}
    layer.update(attributes="attributes", properties="properties", content="content")
    index = {"algorithm": LAYER_INDEX_ALGORITHM, "layers": {LAYER["id"]: layer},
             "shared": dict.fromkeys(SHARED_CATEGORIES, "shared")}
    return {"summary": summary, "index": index}


class CombinedCacheTests(unittest.TestCase):
    def test_mesh_limit_counts_definition_members_once_and_is_opt_in(self):
        class Mesh:
            def __init__(self, count):
                self.Vertices = SimpleNamespace(Count=count)
        source = Path(__file__).resolve().parents[1] / "src" / "rhino_workbench_host.py"
        modules = {"System.Drawing": SimpleNamespace(Bitmap=object),
                   "System.Drawing.Imaging": SimpleNamespace(ImageFormat=object)}
        with patch.dict(sys.modules, modules):
            dense = run_path(str(source), init_globals={
                "Rhino": SimpleNamespace(Geometry=SimpleNamespace(Mesh=Mesh))})["dense_mesh"]
        objects = {"a": SimpleNamespace(Geometry=Mesh(99999)), "b": SimpleNamespace(Geometry=object())}
        snapshot = SimpleNamespace(objects=objects)
        self.assertFalse(dense(snapshot, 100000))
        objects["member"] = SimpleNamespace(Geometry=Mesh(1))
        self.assertTrue(dense(snapshot, 100000))
        self.assertFalse(dense(snapshot, 0))

    def setUp(self):
        self.root = self.enterContext(managed_temp_dir("combined-cache"))
        self.source = self.root / "fixture.3dm"
        self.source.write_bytes(b"initial synthetic model")
        self.adapter = RhinoAdapter()
        self.enterContext(patch("rhino_adapter.run", side_effect=AssertionError("Unexpected Rhino call")))
        self.containers = self.enterContext(patch.object(
            self.adapter, "containers", return_value=[Container(LAYER["id"], LAYER["name"], LAYER["full_path"])]))
        self.capture = self.enterContext(patch.object(self.adapter, "capture_version_cache", side_effect=capture_fixture))
        self.ledger = Ledger(self.root / "repo", self.adapter, storage="local", version_cache=self.adapter.version_cache)

    def init(self):
        return self.ledger.init(self.source, "tester", "Initial version", request_id="initial")

    def record(self):
        return self.ledger.record(self.source, "tester", "record", "Edited version")

    def assert_cached(self, version):
        content = Path(version["snapshot"]).read_bytes()
        self.assertEqual(content, self.source.read_bytes())
        self.assertEqual(version["sha256"], sha256(content).hexdigest())
        summary = read_version_cache(self.ledger.root, version)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["layers"], [LAYER])
        self.assertEqual(summary["preview_kind"], "svg")
        preview = self.ledger.root / "previews" / summary["preview_file"]
        self.assertTrue(preview.read_text(encoding="utf-8").startswith("<svg"))
        index = read_layer_index(self.ledger.root, version)
        self.assertIsNotNone(index)
        self.assertEqual(set(index["layers"]), {LAYER["id"]})
        wrong_sha = dict(version, sha256="0" * 64)
        self.assertIsNone(read_version_cache(self.ledger.root, wrong_sha))
        self.assertIsNone(read_layer_index(self.ledger.root, wrong_sha))

    def published_files(self):
        return {path.relative_to(self.ledger.root): path.read_bytes()
                for pattern in ("state.json", "snapshots/*", "meta/*", "previews/*")
                for path in self.ledger.root.glob(pattern) if path.is_file()}

    def assert_staging_clean(self):
        for pattern in ("cache-*", "stage-*", "state-*.pending"):
            self.assertEqual(list(self.ledger.root.glob(pattern)), [])

    def test_init_record_and_promote_capture_once_with_replay(self):
        initial = self.init()
        self.assertEqual(initial, self.init())
        self.capture.assert_called_once()
        self.assert_cached(initial)

        self.source.write_bytes(b"edited synthetic model")
        recorded = self.record()["version"]
        replay = self.record()
        self.assertTrue(replay["replayed"])
        self.assertEqual(recorded, replay["version"])
        self.assertEqual(self.capture.call_count, 2)
        self.containers.assert_not_called()
        self.assert_cached(recorded)

        self.source.write_bytes(b"checkpoint synthetic model")
        point = self.ledger.checkpoint(self.source, "tester", "point", "Checkpoint")["version"]
        self.assertEqual(self.capture.call_count, 2)
        self.containers.reset_mock()
        promoted = self.ledger.promote(point["version_id"], "tester", "Promoted checkpoint")
        self.assertEqual(self.capture.call_count, 3)
        self.containers.assert_not_called()
        self.assertEqual(promoted["parent_id"], point["version_id"])
        self.assert_cached(promoted)
        self.assert_staging_clean()

    def test_invalid_layer_ids_cannot_publish_initial_version(self):
        for layers in ([LAYER, dict(LAYER)], [dict(LAYER, id=" ")]):
            with self.subTest(layers=layers):
                captured = capture_fixture(None, None)
                captured["summary"].update(layers=layers, layer_count=len(layers))
                self.capture.side_effect = None
                self.capture.return_value = captured
                self.capture.reset_mock()
                with self.assertRaisesRegex((LedgerError, ValueError), "空|重复"):
                    self.init()
                self.capture.assert_called_once()
                self.containers.assert_not_called()
                self.assertEqual(self.published_files(), {})
                self.assert_staging_clean()

        self.capture.side_effect = capture_fixture
        self.assert_cached(self.init())
        self.assertEqual(self.capture.call_count, 2)

    def test_host_rewrite_cannot_publish_or_consume_record_request(self):
        self.init()
        before = self.published_files()
        self.source.write_bytes(b"edited synthetic model")

        def rewrite(candidate, png):
            self.assertNotEqual(candidate, self.source)
            candidate.write_bytes(b"rewritten candidate")
            return capture_fixture(candidate, png)

        self.capture.side_effect = rewrite
        with self.assertRaisesRegex((LedgerError, ValueError), "变化|SHA-256"):
            self.record()
        self.assertEqual(self.capture.call_count, 2)
        self.containers.assert_not_called()
        self.assertEqual(self.published_files(), before)
        self.assertEqual(self.source.read_bytes(), b"edited synthetic model")
        self.assert_staging_clean()

        self.capture.side_effect = capture_fixture
        retry = self.record()
        self.assertFalse(retry["replayed"])
        self.assertEqual(retry["version"]["version_id"], "v2")
        self.assert_cached(retry["version"])
        self.assertEqual(self.capture.call_count, 3)

    def test_failed_state_write_rolls_back_capture_files(self):
        self.init()
        before = self.published_files()
        self.source.write_bytes(b"edited synthetic model")
        def fail_after_cache(state):
            self.assertIsNotNone(read_version_cache(self.ledger.root, state["versions"]["v2"]))
            self.assertIsNotNone(read_layer_index(self.ledger.root, state["versions"]["v2"]))
            raise OSError("state write failed")

        with patch.object(self.ledger, "_save", side_effect=fail_after_cache):
            with self.assertRaisesRegex(OSError, "state write failed"):
                self.record()
        self.assertEqual(self.capture.call_count, 2)
        self.containers.assert_not_called()
        self.assertEqual(self.published_files(), before)
        self.assert_staging_clean()

        self.assert_cached(self.record()["version"])
        self.assertEqual(self.capture.call_count, 3)

    def test_no_cache_and_custom_callbacks_keep_container_validation(self):
        calls = []

        @contextmanager
        def custom_cache(root, candidate, record):
            calls.append(record["version_id"])
            with self.adapter.version_cache(root, candidate, record):
                yield

        for cache in (None, custom_cache):
            with self.subTest(cache=cache):
                label = "none" if cache is None else "custom"
                self.ledger = Ledger(self.root / label, self.adapter, storage="local", version_cache=cache)
                good = self.containers.return_value
                self.containers.return_value = good * 2
                with self.assertRaisesRegex(LedgerError, "空或重复"):
                    self.init()
                self.assertEqual(self.published_files(), {})
                self.assertEqual(calls, [])
                self.capture.assert_not_called()
                self.containers.return_value = good
                self.containers.reset_mock()
                version = self.init()
                self.containers.assert_called_once()
                if cache is None:
                    self.assertIsNone(read_version_cache(self.ledger.root, version))
                    self.capture.assert_not_called()
                else:
                    self.assertEqual(calls, ["v1"])
                    self.capture.assert_called_once()
                    self.assert_cached(version)


class WorkspaceCaptureTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(managed_temp_dir("record-race"))
        self.enterContext(patch.dict(os.environ, {"MODELLEDGER_STORAGE": "local"}))
        self.store = WorkspaceStore(root / "project")
        self.store.init_workspace("test")
        self.online = self.enterContext(patch.object(self.store, "_online", return_value={"online": True}))
        self.rel = "模型/test.3dm"
        self.path = self.store.root / self.rel
        self.path.write_bytes(b"base")
        self.capture = self.enterContext(patch.object(RhinoAdapter, "capture_version_cache",
                                                       side_effect=capture_fixture))
        row = self.store.track_model(self.rel, "tester", "initial")
        self.ledger = self.store._ledger(row["model_id"], RhinoAdapter())
        self.path.write_bytes(b"edit")

    def record(self):
        return self.store.record_model(self.rel, "tester", "commit", "request")

    def assert_no_v2(self):
        self.assertNotIn("request", self.ledger._read().get("requests", {}))
        self.assertFalse(list(self.ledger.root.glob("*/v2*")))
        self.assertFalse(list(self.ledger.root.glob("stage-*")))

    def test_readers_and_identical_save_during_capture(self):
        started, resume = Event(), Event()

        def pause(path, png):
            started.set()
            self.assertTrue(resume.wait(10))
            return capture_fixture(path, png)

        self.capture.side_effect = pause
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(self.record)
            try:
                self.assertTrue(started.wait(5))
                detail = pool.submit(self.store.model_detail, self.rel).result(timeout=4)
                self.assertEqual(detail["status"]["head"], "v1")
                self.ledger.checkpoint(self.path, "tester", "watch", "save", source="manual-save")
            finally:
                resume.set()
            result = pending.result(timeout=5)
        self.assertEqual(result["version"]["parent_id"], "v1.1")
        self.assertTrue(self.record()["replayed"])
        self.assertEqual(self.capture.call_count, 2)

    def test_unrelated_checkpoint_is_not_absorbed(self):
        def advance(path, png):
            other = self.path.with_name("other.3dm")
            other.write_bytes(b"other")
            self.ledger.checkpoint(other, "tester", "other", "other", source="switch-backup")
            return capture_fixture(path, png)
        self.capture.side_effect = advance
        with self.assertRaises(LedgerConflict):
            self.record()
        self.assertEqual(self.ledger.status()["head"], "v1.1")
        self.assert_no_v2()

    def test_same_size_same_timestamp_new_source_refused(self):
        def change(path, png):
            stamp = self.path.stat()
            self.path.write_bytes(b"late")
            os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return capture_fixture(path, png)
        self.capture.side_effect = change
        with self.assertRaises(LedgerError):
            self.record()
        self.assert_no_v2()
        self.assertEqual(self.path.read_bytes(), b"late")

    def test_later_save_during_publication_is_not_marked_recorded(self):
        stamp = self.ledger.file_stamp(self.path)
        publish = Ledger._stash

        def new_save(ledger, *args, **kwargs):
            self.path.write_bytes(b"another save")
            return publish(ledger, *args, **kwargs)

        with patch.object(Ledger, "_stash", new=new_save):
            result = self.record()
        self.assertEqual(Path(result["version"]["snapshot"]).read_bytes(), b"edit")
        self.assertEqual(self.ledger._read()["watch_baseline"], stamp)
        self.assertTrue(result["detail"]["status"]["working_file_dirty"])
        self.assertEqual(self.path.read_bytes(), b"another save")

    def test_new_checkout_is_preserved(self):
        def checkout(path, png):
            with patch.object(self.ledger.adapter, "containers",
                              return_value=[Container(LAYER["id"], "Walls", "Building::Walls")]):
                self.ledger.checkout("other", LAYER["id"])
            return capture_fixture(path, png)
        self.capture.side_effect = checkout
        with self.assertRaises(LedgerBlocked):
            self.record()
        self.assertEqual(len(self.ledger.status()["checkouts"]), 1)
        self.assert_no_v2()

    def test_unsaved_edits_after_capture_block_commit(self):
        self.online.side_effect = [{"online": True},
                                   {"online": True, "active_document": str(self.path), "modified": True}]
        with self.assertRaises(LedgerConflict):
            self.record()
        self.assert_no_v2()

    def defer_index(self):
        def capture(path, png):
            data = capture_fixture(path, png)
            data["summary"]["layer_index_deferred"] = True
            data["index"] = None
            png.write_bytes(b"synthetic thumbnail")
            return data

        self.capture.side_effect = capture
        row = self.record()["detail"]["status"]["versions"][-1]
        self.assertTrue(row["layer_index_deferred"])
        self.assertFalse(row["has_layer_index"])
        self.assertTrue(row["has_preview"])
        self.assertEqual(row["preview_kind"], "png")
        changes = self.store.model_layer_changes(self.ledger.root.name, "v1", "v2")
        self.assertEqual(changes["source"], "cache")
        self.assertIn("unverified", changes["layers"][0]["states"])
        return row

    def test_deferred_rebuild_only_publishes_once(self):
        row = self.defer_index()
        mid = self.ledger.root.name
        with patch.object(RhinoAdapter, "workbench", return_value=capture_fixture(None, None)["index"]) as host:
            self.assertFalse(self.store.model_rebuild_layer_index(mid, "v2")["already_indexed"])
            self.assertTrue(self.store.model_rebuild_layer_index(mid, "v2")["already_indexed"])
            host.assert_called_once_with("preview_layer_index", snapshot=Path(row["snapshot"]))
        view = self.store.model_detail(self.rel)["status"]["versions"][-1]
        self.assertNotIn("layer_index_deferred", view)
        self.assertTrue(view["has_layer_index"])
        self.assertEqual(self.store.model_layer_changes(mid, "v1", "v2")["source"], "index")

    def test_rebuild_rejects_changed_snapshot(self):
        row = self.defer_index()

        def tamper(action, snapshot):
            snapshot.write_bytes(b"oops")
            return capture_fixture(None, None)["index"]

        with patch.object(RhinoAdapter, "workbench", side_effect=tamper):
            with self.assertRaisesRegex(ValueError, "快照内容发生变化"):
                self.store.model_rebuild_layer_index(self.ledger.root.name, "v2")
        self.assertIsNone(read_layer_index(self.ledger.root, row))

    def test_rebuild_cannot_overwrite_concurrent_winner(self):
        row = self.defer_index()
        mid = self.ledger.root.name
        entered, resume = Event(), Event()
        winner = capture_fixture(None, None)["index"]

        def capture(action, snapshot):
            if not entered.is_set():
                entered.set()
                self.assertTrue(resume.wait(10))
                return {**winner, "algorithm": -1}
            return winner

        with patch.object(RhinoAdapter, "workbench", side_effect=capture), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.store.model_rebuild_layer_index, mid, "v2")
            try:
                self.assertTrue(entered.wait(4))
                other = pool.submit(self.store.model_rebuild_layer_index, mid, "v2")
                self.assertFalse(other.result(timeout=4)["already_indexed"])
            finally:
                resume.set()
            self.assertTrue(pending.result(timeout=4)["already_indexed"])
        self.assertEqual(read_layer_index(self.ledger.root, row)["layers"], winner["layers"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
