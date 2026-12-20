"""Offline fingerprint, persistence, and Workbench contract tests for #0010."""

from contextlib import contextmanager
import json
from pathlib import Path
from runpy import run_path
from threading import Thread
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from urllib.request import urlopen

from test_temp import managed_temp_dir

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ledger_core import Container, Ledger
from modelledger_ui import Handler, ThreadingHTTPServer, Workbench
from rhino_layer_changes import compare_layer_caches, compare_layer_indexes
from rhino_layer_fingerprint import LAYER_INDEX_ALGORITHM, SHARED_CATEGORIES, layer_fingerprints
from rhino_preview import publish_version_cache, read_layer_index
from rhino_recovery import changes
from workspace_common import WorkspaceError
from workspace_store import WorkspaceStore


EMPTY = "00000000-0000-0000-0000-000000000000"


NO_USER_DATA = SimpleNamespace(Count=0)


class Layer:
    UserData = NO_USER_DATA

    def __init__(self, ident, index, name, parent=EMPTY, color="gray", visible=True):
        self.Id, self.Index, self.Name, self.ParentLayerId = ident, index, name, parent
        self.color, self.IsVisible = color, visible
        self.RenderMaterialIndex = self.LinetypeIndex = -1

    @property
    def FullPath(self):
        return self.Name if self.ParentLayerId == EMPTY else f"Parent::{self.Name}"

    def ToJSON(self, _):
        return json.dumps([self.Id, self.Index, self.Name, self.ParentLayerId, self.color, self.IsVisible])

    def Dispose(self):
        pass


class Archive:
    UserData = NO_USER_DATA

    def __init__(self, value):
        self.value = value

    def ToJSON(self, _):
        return json.dumps(self.value)

    def GetObjectIds(self):
        return self.value["members"]


class Attributes(Archive):
    """Object attributes whose layer, material and group are table positions."""
    def __init__(self, value, layer=0, visible=True, material=-1, groups=()):
        super().__init__(value)
        self.ObjectId, self.Visible = value["id"], visible
        self.LayerIndex, self.MaterialIndex, self.LinetypeIndex = layer, material, -1
        self.groups = list(groups)

    def Duplicate(self):
        return Attributes(self.value, self.LayerIndex, self.Visible, self.MaterialIndex, self.groups)

    def GetGroupList(self):
        return self.groups or None

    def RemoveFromAllGroups(self):
        self.groups = []

    def ToJSON(self, _):
        return json.dumps([self.value, self.LayerIndex, self.MaterialIndex, self.groups])


class Geometry(Archive):
    """Archive whose bounding box cache and display mesh are optional, as in Rhino files."""
    Surfaces = ()

    def __init__(self, value, cached=True, mesh=None):
        super().__init__(value)
        self.cached, self.mesh = cached, mesh

    def GetType(self):
        return SimpleNamespace(Name="Brep")

    def GetBoundingBox(self, accurate):
        assert accurate is False
        self.cached = True

    def ToJSON(self, options):
        mesh = self.mesh if getattr(options, "WriteRenderMeshes", True) else None
        return json.dumps([self.value, self.cached, mesh])


def model_object(ident, shape, layer=0, visible=True, **links):
    attrs = Attributes({"id": ident, "visible": visible}, layer, visible, **links)
    return SimpleNamespace(Attributes=attrs, Geometry=Geometry(shape))


def sample(layers, objects, definitions=()):
    settings = SimpleNamespace(ModelUnitSystem="Millimeters", ModelAbsoluteTolerance=0.01,
                               ModelAngleToleranceRadians=0.01, ModelRelativeTolerance=0.01,
                               PageUnitSystem="Millimeters", PageAbsoluteTolerance=0.01,
                               PageAngleToleranceRadians=0.01, PageRelativeTolerance=0.01)
    return SimpleNamespace(AllLayers=layers, Objects=objects, Settings=settings, Strings=SimpleNamespace(Count=0),
                           AllMaterials=[], AllInstanceDefinitions=definitions, AllGroups=[],
                           AllLinetypes=[], AllHatchPatterns=[], AllDimStyles=[])


def states(result):
    return {row["id"]: row["states"] for row in result["layers"]}


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        common = SimpleNamespace(FromJSON=lambda value: Layer(*json.loads(value)))
        rhino = SimpleNamespace(FileIO=SimpleNamespace(SerializationOptions=SimpleNamespace),
                                Runtime=SimpleNamespace(CommonObject=common))
        system = SimpleNamespace(Guid=SimpleNamespace(Empty=EMPTY))
        self.enterContext(patch.dict(sys.modules, Rhino=rhino, System=system))
        self.layer = Layer("A", 0, "Original")
        self.a = model_object("1", {"bbox": [0, 4], "vertices": [0, 1, 4]})
        self.b = model_object("2", {"bbox": [0, 4], "vertices": [0, 2, 4]})

    def test_order_replacement_and_shape_with_equal_bounds(self):
        model = sample([self.layer], [self.a, self.b])
        before = layer_fingerprints(model)
        model.Objects.reverse()
        self.assertEqual(layer_fingerprints(model), before)
        model.Objects = [self.a, model_object("3", self.b.Geometry.value)]
        self.assertEqual(states(compare_layer_indexes(before, layer_fingerprints(model))), {"A": ["content_modified"]})
        model.Objects = [self.a, model_object("2", {"bbox": [0, 4], "vertices": [0, 3, 4]})]
        self.assertEqual(states(compare_layer_indexes(before, layer_fingerprints(model))), {"A": ["content_modified"]})

    def test_saved_caches_do_not_count_as_changes(self):
        before = layer_fingerprints(sample([self.layer], [self.a]))
        resaved = model_object("1", self.a.Geometry.value)
        resaved.Geometry = Geometry(self.a.Geometry.value, cached=False, mesh=[1, 2])
        inner = resaved.Geometry.Surfaces = (Geometry("revolved", cached=False),)
        self.assertEqual(layer_fingerprints(sample([self.layer], [resaved])), before)
        self.assertTrue(inner[0].cached)

    def test_shifted_table_positions_do_not_count_as_changes(self):
        def table(*ids):
            return [SimpleNamespace(Index=index, Id=ident, ToJSON=lambda _, ident=ident: ident)
                    for index, ident in enumerate(ids)]

        def index(position, *ids):
            layer = Layer("A", position, "Original")
            layer.RenderMaterialIndex = position
            obj = model_object("1", {"bbox": [0, 4]}, position, material=position, groups=[position])
            model = sample([layer], [obj])
            model.AllMaterials, model.AllGroups = table(*ids), table(*ids)
            return layer_fingerprints(model)

        before = index(1, "gone", "kept")
        self.assertEqual(states(compare_layer_indexes(before, index(0, "kept"))), {"A": ["unchanged"]})
        self.assertEqual(states(compare_layer_indexes(before, index(0, "other"))),
                         {"A": ["content_modified", "attributes_modified"]})

    def test_layer_identity_and_properties(self):
        before = layer_fingerprints(sample([self.layer, Layer("B", 1, "Old")], [self.a]))
        after = layer_fingerprints(sample([Layer("A", 0, "Renamed", "C"), Layer("C", 2, "Parent")], [self.a]))
        self.assertEqual(states(compare_layer_indexes(before, after)),
                         {"A": ["renamed", "moved"], "B": ["deleted"], "C": ["added"]})
        other = layer_fingerprints(sample([Layer("A", 0, "Renamed", "C", "red")], [self.a]))
        self.assertEqual(states(compare_layer_indexes(before, other))["A"],
                         ["renamed", "moved", "attributes_modified"])
        self.assertEqual(changes(before, after), (["Old", "Parent", "Parent::Renamed"], False))

    def test_definition_member_content_counts_as_shared(self):
        definitions = [Archive({"members": ["1"]})]
        before = layer_fingerprints(sample([self.layer], [self.a], definitions))
        after = layer_fingerprints(sample([self.layer], [model_object("1", {"bbox": [0, 5]})], definitions))
        result = compare_layer_indexes(before, after)
        self.assertEqual([name for name, status in result["shared"].items() if status == "changed"],
                         ["block_definitions"])

    def test_legacy_snapshot_and_hidden_compatibility(self):
        model = sample([Layer("A", 0, "Original", visible=False)], [self.a])
        before = layer_fingerprints(model, legacy=True)
        after = layer_fingerprints(model)
        self.assertEqual(before["hidden"], {"Original": 1})
        self.assertEqual(after["hidden"], {"A": 1})
        self.assertEqual(changes(before, before), ([], False))
        with self.assertRaises(ValueError):
            changes(before, after)

    def test_legacy_cache_only_claims_available_evidence(self):
        layer = {"id": "A", "name": "Original", "full_path": "Original", "object_count": 1}
        obj = {"id": "1", "layer_id": "A", "bbox_min": [0, 0, 0], "color": "#111111"}
        before = {"layers": [layer], "objects": [obj]}
        same = compare_layer_caches(before, before)
        self.assertEqual(states(same), {"A": ["unverified"]})
        self.assertEqual(set(same["shared"].values()), {"unverified"})
        for replacement in (dict(obj, id="2"), dict(obj, bbox_min=[0, 0, 1]), dict(obj, color="#ffffff")):
            after = {"layers": [layer], "objects": [replacement]}
            self.assertEqual(states(compare_layer_caches(before, after)), {"A": ["content_modified", "unverified"]})
        self.assertEqual(states(compare_layer_caches(before, None)), {"A": ["unverified"]})


class Adapter:
    def containers(self, _):
        return [Container("A", "Original", "Original")]


def sample_index(content):
    return {"algorithm": LAYER_INDEX_ALGORITHM, "shared": dict.fromkeys(SHARED_CATEGORIES, "same"),
            "layers": {"A": {"full_path": "Original", "name": "Original", "parent_layer_id": EMPTY,
                             "attributes": "a", "properties": "p", "content": content, "object_count": 1}}}


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(managed_temp_dir("layer-changes"))
        self.model = "m_" + "1" * 32
        self.relative = "模型/fixture.3dm"
        self.store = WorkspaceStore(self.root)
        self.store.init_workspace("fixture")
        self.ledger = Ledger(self.store._internal("models", self.model), Adapter(), storage="local")
        self.work = self.root / self.relative
        self.work.write_bytes(b"first test snapshot")
        self.ledger.init(self.work, "test", "init")
        self.work.write_bytes(b"second test snapshot")
        self.ledger.record(self.work, "test", "v2", "record")
        with self.store._locked() as project:
            project["models"][self.model] = {"model_id": self.model, "rel_path": self.relative}
            self.store._save(project)
        self.before, self.after = self.ledger.status()["versions"]

    def test_working_comparison_does_not_mark_unchanged_objects_unverified(self):
        script = Path(__file__).resolve().parents[1] / "src/ui/js/model-compare.js"
        states = script.read_text(encoding="utf-8").split("function workingLayerStates(", 1)[1]
        states = states.split("async function runCompareLayers", 1)[0]
        self.assertNotIn('"unverified"', states)

    @contextmanager
    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.workbench = Workbench(1, self.root / "recent.json", None)
        serving = Thread(target=server.serve_forever)
        serving.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            server.server_close()
            serving.join()

    def cache(self, record, content):
        index = sample_index(content)
        summary = {"layers": [{"id": key, **row} for key, row in index["layers"].items()],
                   "layer_count": 1, "units": "Millimeters", "object_count": 1, "bounds": None, "objects": []}
        return publish_version_cache(self.ledger.root, Path(record["snapshot"]), record,
                                     lambda _path, _png: {"index": index, "summary": summary})

    def test_http_index_hits_call_neither_host_nor_snapshot(self):
        for record, name in ((self.before, "original"), (self.after, "different")):
            with self.cache(record, name):
                pass
        query = urlencode({"ws": self.root, "model_id": self.model, "old": "v1", "new": "v2"})
        original_open = Path.open
        snapshot_reads = []

        def track_open(path, *args, **options):
            if path.suffix.lower() == ".3dm":
                snapshot_reads.append(path)
            return original_open(path, *args, **options)

        with self.serve() as uri, patch("rhino_host._lock_for_port") as calls, \
                patch.object(Path, "open", track_open), patch("workspace_models.probe_rhino") as probe, \
                patch.object(Ledger, "_version_path") as snapshots, patch("ledger_core.sha256") as hashes, \
                patch("workspace_models.sha256") as work_hashes, patch("workspace_models.read_version_cache") as old_cache, \
                patch.object(WorkspaceStore, "_recover") as recovery:
            with urlopen(f"{uri}/api/ws/model/layer-changes?{query}") as response:
                result = json.load(response)
            self.assertEqual((result["source"], states(result)), ("index", {"A": ["content_modified"]}))
            counted = (calls, probe, snapshots, hashes, work_hashes, old_cache, recovery)
            self.assertEqual([item.call_count for item in counted], [0] * len(counted))
            self.assertEqual(snapshot_reads, [])
        print("indexed HTTP requests: Rhino=0, probes=0, snapshot opens=0, SHA-256=0, legacy cache=0, recovery=0")

    def test_detail_and_backfill_only_writes_the_index(self):
        with self.cache(self.before, "first"), self.cache(self.after, "second"):
            pass
        root = self.ledger.root
        meta = root / "meta/v1.json"
        original = meta.read_bytes()
        path = root / "meta/v1.index.json"
        payload = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(payload, sha256=self.after["sha256"])), encoding="utf-8")
        self.assertIsNone(read_layer_index(root, self.before))
        path.write_text(json.dumps(dict(payload, algorithm=-1)), encoding="utf-8")
        self.assertIsNone(read_layer_index(root, self.before))
        self.assertEqual(self.store.model_layer_index_plan(self.model)["versions"], ["v1"])
        detail = self.store.model_detail(self.relative)
        for row in detail["status"]["versions"]:
            self.assertFalse({"layers", "objects"} & row["meta"].keys())
        self.assertEqual(self.store.model_version_layers(self.model, "v1")["layers"][0]["id"], "A")
        self.assertEqual(self.store.model_layer_changes(self.model, "v1", "v2")["source"], "cache")
        with patch.object(self.store, "_online", side_effect=WorkspaceError(503, "offline")):
            with self.assertRaises(WorkspaceError):
                self.store.model_rebuild_layer_index(self.model, "v1")
        invalid = {**sample_index("first"), "algorithm": -1}
        with patch.object(self.store, "_online"), \
                patch("rhino_adapter.RhinoAdapter.workbench", return_value=invalid):
            with self.assertRaisesRegex(ValueError, "无效的图层索引"):
                self.store.model_rebuild_layer_index(self.model, "v1")
        self.assertIsNone(read_layer_index(root, self.before))
        with patch.object(self.store, "_online"), \
                patch("rhino_adapter.RhinoAdapter.workbench", return_value=sample_index("first")) as capture:
            self.store.model_rebuild_layer_index(self.model, "v1")
            capture.assert_called_once_with("layer_index", snapshot=Path(self.before["snapshot"]))
        self.assertEqual(original, meta.read_bytes())
        with patch("workspace_models.probe_rhino") as probe:
            fresh = WorkspaceStore(self.root, 1)
            self.assertEqual(fresh.model_layer_changes(self.model, "v1", "v2")["source"], "index")
            self.assertTrue(fresh.model_rebuild_layer_index(self.model, "v1")["already_indexed"])
            probe.assert_not_called()
        with self.assertRaises(WorkspaceError):
            self.store.model_layer_changes(self.model, "working", "v2")

    def test_publish_rollback_cleans_all_three_staged_files(self):
        record = dict(self.after, version_id="v3")
        with self.assertRaises(RuntimeError):
            with self.cache(record, "not committed"):
                raise RuntimeError("simulate ledger failure")
        self.assertEqual(list(self.ledger.root.glob("cache-*")), [])
        self.assertEqual(list(self.ledger.root.glob("meta/v3*")), [])
        self.assertEqual(list(self.ledger.root.glob("previews/v3*")), [])

    def test_commit_survives_host_fingerprint_and_index_validation_errors(self):
        no_bounds = SimpleNamespace(IsValid=False)
        snapshot = SimpleNamespace(top_level={}, objects={}, layers={}, units="Millimeters", definitions={})
        assembly = SimpleNamespace(Bitmap=None)
        image = SimpleNamespace(ImageFormat=None)
        source = Path(__file__).resolve().parents[1] / "src/rhino_workbench_host.py"

        @contextmanager
        def read_model(_):
            yield SimpleNamespace(AllLayers=[])

        failed = Mock(side_effect=ValueError("unsupported fingerprint"))
        globals_ = {"read_model": read_model, "Snapshot": lambda _: snapshot,
                    "BoundingBox": SimpleNamespace(Empty=no_bounds),
                    "File3dm": SimpleNamespace(ReadPreviewImage=lambda _: None),
                    "layer_fingerprints": failed}
        with patch.dict(sys.modules, {"System.Drawing": assembly, "System.Drawing.Imaging": image}):
            capture = run_path(str(source), init_globals=globals_)["capture_version_cache"]
        for version, error in [("v3", "unsupported fingerprint"), ("v4", "无效的图层索引")]:
            if version == "v4":
                failed.side_effect = None
                failed.return_value = {**sample_index("new"), "algorithm": -1}
            self.ledger.version_cache = lambda root, path, record: publish_version_cache(root, path, record, capture)
            self.work.write_bytes(version.encode())
            with self.assertLogs("rhino_preview", level="WARNING") as logs:
                recorded = self.ledger.record(self.work, "test", version, version)
            self.assertEqual(recorded["version"]["version_id"], version)
            self.assertIn(error, logs.output[0])
            meta = self.ledger.root / "meta" / f"{version}.json"
            self.assertIn(error, json.loads(meta.read_bytes())["layer_index_error"])
            self.assertFalse(meta.with_suffix(".index.json").exists())
            row = self.store.model_detail(self.relative)["status"]["versions"][-1]
            self.assertTrue(row["has_preview"])
            self.assertFalse(row["has_layer_index"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
