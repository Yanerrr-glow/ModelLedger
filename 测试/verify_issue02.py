"""Verify issue 0002 against a live Rhino 8.36 bridge and the local Workbench API."""

import argparse
import json
from pathlib import Path
import shutil
import sys
import traceback

from test_temp import managed_temp_dir
from verify_exp01 import ROOT, require, run, sha256
from ledger_core import Ledger, LedgerBlocked, LedgerConflict
from rhino_adapter import LAYER_STRUCTURE_ID, RhinoAdapter
from verify_exp03 import SESSION, dump, record_hashes, require_commit
from verify_workspace import serve


SAMPLES = ROOT / "数据/public/exp03_interleaved_checkin"
PARENT = "旧立面"
CURTAIN = "旧立面::幕墙"
LOUVERS = "旧立面::百叶"
KEEP = "保留立面"
DELETED_LAYERS = (CURTAIN, LOUVERS, PARENT)
HTTP_MODEL = "模型/议题0002.3dm"

# Run inside the real Rhino process. Existing fixture helpers supply box(),
# add_box(), write() and widen_entry(). Use headless RhinoDoc instances to keep
# the host's active document and its save state out of the experiment.
RHINO_SESSION = SESSION + """

def issue02_add_layer(doc, name, parent=None):
    layer = Layer()
    layer.Name = name
    if parent is not None:
        layer.ParentLayerId = doc.Layers[parent].Id
    index = doc.Layers.Add(layer)
    require(index >= 0, f"创建图层失败 {name}")
    return index


def issue02_create(path):
    doc = Rhino.RhinoDoc.CreateHeadless(None)
    try:
        doc.ModelUnitSystem = Rhino.UnitSystem.Millimeters
        parent = issue02_add_layer(doc, '旧立面')
        curtain = issue02_add_layer(doc, '幕墙', parent)
        louvers = issue02_add_layer(doc, '百叶', parent)
        keep = issue02_add_layer(doc, '保留立面')
        entry = issue02_add_layer(doc, '入口')
        for n, (index, name) in enumerate(((parent, '旧立面构件'), (curtain, '幕墙构件'),
                                          (louvers, '百叶构件'), (keep, '原保留构件'))):
            add_box(doc, index, name, box(600*n, 600*n+200, 0, 150, 3500, 4000))
        add_box(doc, entry, 'Entry_Left_Jamb', box(-200, 0, -200, 0, 0, 3000))
        add_box(doc, entry, 'Entry_Right_Jamb', box(2400, 2600, -200, 0, 0, 3000))
        write(doc, path)
    finally:
        doc.Dispose()


def issue02_layers(doc):
    return {layer.FullPath: layer for layer in doc.Layers if not layer.IsDeleted}


def issue02_measure(doc):
    def coords(point):
        return [point.X, point.Y, point.Z]

    layers = {path: {'id': str(layer.Id), 'parent_id': str(layer.ParentLayerId)}
              for path, layer in issue02_layers(doc).items()}
    objects = {}
    for obj in doc.Objects:
        if obj.IsInstanceDefinitionGeometry:
            continue
        geo = obj.Geometry
        key = str(obj.Id)
        require(key == str(obj.Attributes.ObjectId), f'对象 ID 与属性 ID 不一致 {key}')
        bbox = geo.GetBoundingBox(True)
        fingerprint = ({'definition_id': str(geo.ParentIdefId), 'transform': list(geo.Xform.ToDoubleArray(True))}
                       if isinstance(geo, InstanceReferenceGeometry) else {'geometry_crc32': geo.DataCRC(0)})
        layer = doc.Layers[obj.Attributes.LayerIndex]
        objects[key] = {'name': obj.Attributes.Name, 'layer': layer.FullPath,
                        'layer_id': str(layer.Id), 'geometry_type': geo.GetType().Name,
                        'bbox_min': coords(bbox.Min), 'bbox_max': coords(bbox.Max), **fingerprint}
    return {'serial': doc.RuntimeSerialNumber, 'units': str(doc.ModelUnitSystem),
            'layers': layers, 'objects': objects}


def issue02_move(doc, obj, index):
    attrs = obj.Attributes.Duplicate()
    attrs.LayerIndex = index
    require(doc.Objects.ModifyAttributes(obj.Id, attrs, True), f'移动对象失败 {obj.Id}')


def run_request(request):
    version = str(Rhino.RhinoApp.Version)
    require(version.startswith('8.36.'), f'需要 Rhino 8.36，当前 {version}')
    action = request['action']
    path = request['path']
    if action == 'create':
        issue02_create(Path(path))
    doc = Rhino.RhinoDoc.OpenHeadless(path)
    require(doc is not None, f'Rhino 重开失败 {path}')
    try:
        if action in ('create', 'read'):
            return {'rhino': version, 'path': path, **issue02_measure(doc)}
        if action == 'entry':
            widen_entry(doc)
        elif action in ('split', 'outside'):
            name = 'Facade_Panel_B' if action == 'split' else 'Entry_Right_Jamb'
            index = issue02_add_layer(doc, '玻璃' if action == 'split' else '越界玻璃')
            issue02_move(doc, named_objects(doc)[name], index)
        elif action in ('delete', 'merge'):
            layers = issue02_layers(doc)
            indices = [layers[name].Index for name in request['deleted_layers']]
            keep = layers['保留立面'].Index
            if action == 'merge':
                for obj in list(doc.Objects):
                    if obj.Attributes.LayerIndex in indices:
                        issue02_move(doc, obj, keep)
            for index in indices:
                deleted = doc.Layers.Purge(index, True) if action == 'delete' else doc.Layers.Delete(index, True)
                require(deleted, f'删除图层失败 {index}')
        else:
            raise ValueError(action)
        write(doc, Path(request['target']))
        return {'rhino': version, 'path': request['target']}
    finally:
        doc.Dispose()
"""


class Verification:
    def __init__(self, port, output):
        self.port = port
        self.output = output
        self.adapter = RhinoAdapter(port)
        self.rhino_version = None

    def session(self, label, action, path, **args):
        print(f"[Rhino] {label}", flush=True)
        result = run(self.port, RHINO_SESSION, {"action": action, "path": str(path), **args})
        self.rhino_version = result["rhino"]
        dump(self.output / f"{label}.json", result)
        return result

    def edit(self, label, row, action):
        work = Path(row["work_copy"])
        edited = self.output / f"{label}.3dm"
        self.session(label, action, work, target=str(edited), deleted_layers=DELETED_LAYERS)
        shutil.copyfile(edited, work)
        require(sha256(work) == sha256(edited), f"工作副本与 Rhino 保存的编辑结果不同 {work}")

    def init(self, label, source):
        ledger = Ledger(self.output / label, self.adapter)
        version = ledger.init(source, "Fixture", "初始化 v1")
        require(version["version_id"] == "v1" and version["sha256"] == sha256(source), version)
        return ledger, version


def layer_objects(model, path):
    return {key: row for key, row in model["objects"].items() if row["layer"] == path}


def moved_to(row, model, path):
    return {**row, "layer": path, "layer_id": model["layers"][path]["id"]}


def expect_scope(row, model, *paths, structure=False):
    items = []
    for path in paths:
        if path in (LAYER_STRUCTURE_ID, "图层结构"):
            items.append({"id": LAYER_STRUCTURE_ID, "path": "图层结构", "name": "图层结构", "kind": "structure"})
        else:
            items.append({"id": model["layers"][path]["id"], "path": path,
                          "name": path.rsplit("::", 1)[-1], "kind": "container"})
    if structure and not any(item["id"] == LAYER_STRUCTURE_ID for item in items):
        items.append({"id": LAYER_STRUCTURE_ID, "path": "图层结构", "name": "图层结构", "kind": "structure"})
    fields = {item["id"]: item["path"] for item in items}
    require(row["scope"] == list(fields) and row["scope_items"] == items and row["scope_paths"] == fields
            and row["includes_structure"] is structure and row["container_id"] == items[0]["id"]
            and row["container_path"] == "、".join(fields.values()) and row["created_at"], row)


def expect_same_checkout(before, after):
    keys = ("checkout_id", "baseline", "work_copy", "owner", "created_at")
    require(all(before[key] == after[key] for key in keys), f"扩展改写了签出身份或基线 {after}")


def checkout_args(row):
    return {"owner": row["owner"], "checkout_id": row["checkout_id"]}


def commit(ledger, row, request, version, parent):
    result = ledger.checkin(**checkout_args(row), request_id=request, message=request)
    require_commit(result, version, parent, row["owner"])
    return result["version"]


def fingerprints(ledger):
    status = ledger.status()
    return {"head": status["head"], "state_sha256": sha256(ledger.state_path),
            "version_sha256": record_hashes(status),
            "snapshots": sorted(path.name for path in (ledger.root / "snapshots").iterdir()),
            "work_sha256": {path.name: sha256(path) for path in (ledger.root / "work").iterdir()},
            "staged": sorted(path.name for path in ledger.root.glob("stage-*"))}


def reject(ledger, operation, error_type, *terms):
    before = fingerprints(ledger)
    try:
        operation()
    except error_type as exc:
        message = str(exc)
    else:
        raise RuntimeError(f"操作应抛出 {error_type.__name__}")
    require(all(term in message for term in terms), message)
    require(fingerprints(ledger) == before, "拒绝后仓库、快照或工作副本发生变化")
    return {"type": error_type.__name__, "error": message, "unchanged": before}


def check_entry_change(before, after):
    old, new = (layer_objects(model, "入口") for model in (before, after))
    right, = (key for key, row in old.items() if row["name"] == "Entry_Right_Jamb")
    require(old.keys() == new.keys() and old[right]["bbox_min"][0] == 2400
            and new[right]["bbox_min"] == [4000, -200, 0] and new[right]["bbox_max"] == [4200, 0, 3000]
            and new[right]["layer_id"] == old[right]["layer_id"]
            and all(new[key] == old[key] for key in old if key != right), "入口修改未命中指定构件或影响其他对象")
    return new


def verify_split(exp, source, sample):
    ledger, v1 = exp.init("split", source)
    alice = ledger.checkout("Alice", "立面")
    alice_hash = sha256(Path(alice["work_copy"]))
    expanded = ledger.expand_checkout(**checkout_args(alice), selectors=[], include_structure=True)
    expect_same_checkout(alice, expanded)
    expect_scope(expanded, sample, "立面", structure=True)
    require(sha256(Path(expanded["work_copy"])) == alice_hash == v1["sha256"], "追加结构权限改写了底图")
    bob = ledger.checkout("Bob", "入口")
    require(bob["baseline"] == "v1" and bob["work_copy"] != expanded["work_copy"], bob)
    exp.edit("split-alice-edit", expanded, "split")
    exp.edit("split-bob-edit", bob, "entry")
    alice_model = exp.session("split-alice-read", "read", expanded["work_copy"])
    bob_model = exp.session("split-bob-read", "read", bob["work_copy"])
    bob_entry = check_entry_change(sample, bob_model)
    original = layer_objects(sample, "立面")
    moved = layer_objects(alice_model, "玻璃")
    require(len(original) == 2 * len(moved) and len(moved) > 0 and moved.keys() <= original.keys(),
            "Alice 未按原 ObjectId 迁移恰好一半立面构件")
    expected_moved = {key: moved_to(original[key], alice_model, "玻璃") for key in moved}
    require(moved == expected_moved, "移动后对象几何或归属不符")

    v2 = commit(ledger, bob, "Bob 先签入入口", "v2", "v1")
    require(ledger.status()["checkouts"] == [expanded], "Bob 签入影响了 Alice 的签出")
    v3 = commit(ledger, expanded, "Alice 后签入玻璃拆层", "v3", "v2")
    final = exp.session("split-v3-reopen", "read", v3["snapshot"])
    require(final["layers"] == {**sample["layers"], "玻璃": alice_model["layers"]["玻璃"]}
            and final["objects"] == {**sample["objects"], **bob_entry, **expected_moved}
            and final["serial"] != alice_model["serial"], "v3 图层、迁移构件、剩余立面或 Bob 的入口不符")
    require(ledger.status()["checkouts"] == [], "v3 签入后签出未释放")

    guard, _ = exp.init("split-guard", source)
    outside = guard.checkout("Alice", "立面", include_structure=True)
    exp.edit("split-outside-edit", outside, "outside")
    wrong = exp.session("split-outside-read", "read", outside["work_copy"])
    key, = layer_objects(wrong, "越界玻璃")
    require(key in layer_objects(sample, "入口"), "越界对照没有移动原入口对象")
    blocked = reject(guard, lambda: guard.checkin(**checkout_args(outside), request_id="outside", message="越界"),
                     LedgerBlocked, "未签出的容器", "入口", "越界玻璃", key)
    return {"expanded": expanded, "versions": [v1, v2, v3], "reopened": final,
            "moved_ids": sorted(moved), "retained_facade_ids": sorted(original.keys() - moved.keys()),
            "entry_ids": sorted(bob_entry), "outside_move": blocked}


def verify_delete(exp, source, model):
    ledger, v1 = exp.init("delete", source)
    parent_id = model["layers"][PARENT]["id"]
    require(all(model["layers"][path]["parent_id"] == parent_id for path in (CURTAIN, LOUVERS)),
            "测试样本缺少真实父子图层关系")
    bob = ledger.checkout("Bob", LOUVERS)
    alice = ledger.checkout("Alice", PARENT, include_structure=True)
    expected_work = sha256(Path(alice["work_copy"]))
    locked = reject(ledger, lambda: ledger.expand_checkout(**checkout_args(alice), selectors=[CURTAIN, LOUVERS]),
                    LedgerConflict, "Bob", LOUVERS, "基线 v1", bob["container_id"])
    exp.edit("delete-forced-edit", alice, "delete")
    forced = exp.session("delete-forced-read", "read", alice["work_copy"])
    require(all(path not in forced["layers"] for path in DELETED_LAYERS), "强删副本仍有旧父子层")
    blocked = reject(ledger, lambda: ledger.checkin(**checkout_args(alice), request_id="forced", message="强删"),
                     LedgerBlocked, "未签出的容器", CURTAIN, LOUVERS, bob["container_id"])
    require(ledger.release(**checkout_args(bob)) == bob, "Bob 的原签出未释放")
    # Keep the rejected edit as evidence and restart from Alice's original baseline in the same checkout.
    shutil.copyfile(v1["snapshot"], alice["work_copy"])
    expanded = ledger.expand_checkout(**checkout_args(alice), selectors=[CURTAIN, LOUVERS, KEEP])
    expect_same_checkout(alice, expanded)
    # Structure was already granted before appending the three content layers.
    expect_scope(expanded, model, PARENT, "图层结构", CURTAIN, LOUVERS, KEEP, structure=True)
    require(sha256(Path(expanded["work_copy"])) == expected_work, "合法扩展改写了 Alice 的原副本")
    exp.edit("delete-legal-edit", expanded, "merge")
    merged = commit(ledger, expanded, "迁移构件并删除旧立面", "v2", "v1")
    final = exp.session("delete-v2-reopen", "read", merged["snapshot"])
    expected_layers = {path: row for path, row in model["layers"].items() if path not in DELETED_LAYERS}
    migrated = {key: moved_to(row, model, KEEP) for key, row in model["objects"].items()
                if row["layer"] in DELETED_LAYERS}
    require(len(migrated) == 3 and final["layers"] == expected_layers
            and final["objects"] == {**model["objects"], **migrated}, "并层后对象、图层或入口不符")
    return {"lock_conflict": locked, "forced_delete": blocked, "expanded": expanded,
            "version": merged, "reopened": final, "migrated_ids": sorted(migrated)}


def verify_baseline(exp, source, sample):
    ledger, _ = exp.init("baseline", source)
    alice = ledger.checkout("Alice", "立面")
    bob = ledger.checkout("Bob", "入口")
    exp.edit("baseline-bob-edit", bob, "entry")
    v2 = commit(ledger, bob, "入口推进到 v2", "v2", "v1")
    require(ledger.status()["checkouts"] == [alice] and alice["baseline"] == "v1", "签出基线或 Bob 锁异常")
    stale = reject(ledger, lambda: ledger.expand_checkout(**checkout_args(alice), selectors=["入口"]),
                   LedgerConflict, "HEAD v2", "工作副本基线 v1", "入口", "已更新")
    third, = sample["layers"].keys() - {"立面", "入口"}
    work_hash = sha256(Path(alice["work_copy"]))
    expanded = ledger.expand_checkout(**checkout_args(alice), selectors=[third])
    expect_same_checkout(alice, expanded)
    expect_scope(expanded, sample, "立面", third)
    require(sha256(Path(expanded["work_copy"])) == work_hash and ledger.status()["checkouts"] == [expanded],
            "扩展未变层后工作副本或持久化签出异常")
    return {"version": v2, "stale_conflict": stale, "unchanged_layer": third, "expanded": expanded}


def legacy_row(ledger, row):
    state = json.loads(ledger.state_path.read_text(encoding="utf-8"))
    raw = state["checkouts"][row["checkout_id"]]
    for key in ("scope", "scope_paths", "scope_items", "includes_structure"):
        del raw[key]
    dump(ledger.state_path, state)
    digest = sha256(ledger.state_path)
    require(ledger.status()["checkouts"] == [row] and sha256(ledger.state_path) == digest,
            "status 未正确归一化旧记录或改写了旧 state.json")
    return raw


def verify_legacy(exp, source):
    ledger, _ = exp.init("legacy", source)
    bob = ledger.checkout("Bob", "入口")
    old_checkin = legacy_row(ledger, bob)
    exp.edit("legacy-bob-edit", bob, "entry")
    v2 = commit(ledger, bob, "旧记录正常签入", "v2", "v1")
    alice = ledger.checkout("Alice", "立面")
    old_release = legacy_row(ledger, alice)
    work = Path(alice["work_copy"])
    digest = sha256(work)
    require(ledger.release(**checkout_args(alice)) == alice and sha256(work) == digest
            and ledger.status()["head"] == "v2" and ledger.status()["checkouts"] == [], "旧记录撤销异常")
    return {"raw_checkin": old_checkin, "raw_release": old_release,
            "normalized_checkin": bob, "normalized_release": alice, "version": v2}


def http_checkout(result, model, owner, head, *paths, structure=False):
    row, detail = result["checkout"], result["detail"]
    status = detail["status"]
    require(result["ok"] and detail["tracked"] and detail["rel_path"] == HTTP_MODEL
            and status["head"] == head and row in status["checkouts"] and row["owner"] == owner
            and row["checkout_id"] and Path(row["work_copy"]).is_file(), result)
    expect_scope(row, model, *paths, structure=structure)
    return row


def http_conflict(client, ledger, args, *terms):
    before = fingerprints(ledger)
    error = client.model("expand-checkout", HTTP_MODEL, expected=409, **args)
    require(error["ok"] is False and error["code"] == "CONFLICT"
            and all(term in error["error"] for term in terms), error)
    require(fingerprints(ledger) == before, "HTTP 409 后仓库、快照或工作副本变化")
    return {"status": 409, "body": error, "unchanged": before}


def verify_http(exp, source, model):
    root = exp.output / "workbench"
    working = root / HTTP_MODEL
    working.parent.mkdir(parents=True)
    shutil.copyfile(source, working)
    with serve(exp.output, "workbench", exp.port, root) as client:
        health = client.get("/api/health")
        require(health["rhino_online"] and health["rhino_version"].startswith("8.36.")
                and health["rhino_port"] == exp.port, "工作台未连接指定的 Rhino 8.36 端口")
        client.mutate("init", name="议题 0002 验收")
        tracked = client.model("track", HTTP_MODEL, owner="Fixture", message="初始化 v1")
        ledger = Ledger(Path(tracked["detail"]["status"]["repo"]), exp.adapter)
        checkout = client.model("checkout", HTTP_MODEL, owner="Alice", containers=[PARENT, KEEP], include_structure=True)
        alice = http_checkout(checkout, model, "Alice", "v1", PARENT, KEEP, structure=True)
        require(alice["baseline"] == "v1", alice)
        bob_result = client.model("checkout", HTTP_MODEL, owner="Bob", containers=["入口"], include_structure=False)
        bob = http_checkout(bob_result, model, "Bob", "v1", "入口")
        alice_args = checkout_args(alice)
        entry_args = {**alice_args, "containers": ["入口"], "include_structure": False}
        locked = http_conflict(client, ledger, entry_args, "已由 Bob", "入口", "基线 v1")
        work_hash = sha256(Path(alice["work_copy"]))
        response = client.model("expand-checkout", HTTP_MODEL, **alice_args,
                                containers=[CURTAIN], include_structure=False)
        expanded = http_checkout(response, model, "Alice", "v1", PARENT, KEEP, "图层结构", CURTAIN, structure=True)
        expect_same_checkout(alice, expanded)
        require(sha256(Path(expanded["work_copy"])) == work_hash, "HTTP 扩展改写了工作副本")
        exp.edit("http-bob-edit", bob, "entry")
        checked = client.model("checkin", HTTP_MODEL, **checkout_args(bob), message="入口更新", request_id="http-bob")
        require_commit(checked, "v2", "v1", "Bob")
        require(checked["detail"]["status"]["checkouts"] == [expanded], "HTTP 签入后 Bob 未释放或 Alice 签出改变")
        stale = http_conflict(client, ledger, entry_args, "HEAD v2", "工作副本基线 v1", "入口", "已更新")
    return {"checkout": checkout, "expanded": response, "lock_conflict": locked,
            "stale_conflict": stale, "bob_version": checked["version"]}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10500, help="Rhino 8.36 本机桥接端口（默认 10500）")
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    with managed_temp_dir("verify_issue02", keep=args.keep_temp) as output:
        return verify(args.port, output)


def verify(port, output):
    evidence = output / "verification.json"
    print(f"验收证据目录 {output}", flush=True)
    exp = Verification(port, output)
    source = output / "exp03-v1.3dm"
    hierarchy = output / "hierarchy-v1.3dm"
    originals = {name: SAMPLES / name for name in ("V1.3dm", "V1.sha256")}
    before = {}
    report = {"rhino_port": port, "output": str(output), "scenarios": {}}
    step = "准备 Rhino 测试样本"
    try:
        before = {name: sha256(path) for name, path in originals.items()}
        expected = originals["V1.sha256"].read_text(encoding="utf-8").split()[0]
        require(before["V1.3dm"] == expected, "exp03 源样本 SHA-256 不符")
        shutil.copyfile(originals["V1.3dm"], source)
        sample = exp.session("sample-v1-read", "read", source)
        for step, name, verify in (
            ("场景 1 并发拆层与越界阻断", "split", lambda: verify_split(exp, source, sample)),
            ("场景 2 删层冲突与合法并层", "delete", lambda: verify_delete(exp, hierarchy, model)),
            ("场景 3 动态扩展基线保护", "baseline", lambda: verify_baseline(exp, source, sample)),
            ("场景 4 旧签出兼容与 HTTP 工作台", "compatibility_http",
             lambda: {"legacy": verify_legacy(exp, source), "http": verify_http(exp, hierarchy, model)}),
        ):
            if name == "delete":
                model = exp.session("hierarchy-v1-create", "create", hierarchy)
            report["scenarios"][name] = verify()
            print(f"[PASS] {step}", flush=True)
    except Exception:
        report["failure"] = {"step": step, "traceback": traceback.format_exc()}

    report["rhino"] = exp.rhino_version
    report["source_sha256_before"] = before
    after = {name: sha256(path) if path.is_file() else None for name, path in originals.items()}
    report["source_sha256_after"] = after
    if before != after:
        report["source_error"] = "源样本 SHA-256 前后不一致，或无法读取初始哈希"
    report["ok"] = len(report["scenarios"]) == 4 and "failure" not in report and before == after
    dump(evidence, report)
    if not report["ok"]:
        if "failure" in report:
            print(report["failure"]["traceback"], file=sys.stderr)
        print(f"[FAIL] {report.get('source_error') or step} · {evidence}", file=sys.stderr)
        raise SystemExit(1)
    print(f"[PASS] 议题 0002 四项验收 · Rhino {exp.rhino_version} · {evidence}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
