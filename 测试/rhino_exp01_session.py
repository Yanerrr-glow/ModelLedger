"""Executed inside Rhino by verify_exp01.py."""

import json
from pathlib import Path
import traceback

import Rhino
import System
from Rhino.DocObjects import Layer, ObjectAttributes
from Rhino.FileIO import File3dm, FileWriteOptions
from Rhino.Geometry import BoundingBox, Brep, Point3d, Transform
from System.Drawing import Color


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def box(x0, x1, y0, y1, z0, z1):
    return Brep.CreateFromBox(BoundingBox(Point3d(x0, y0, z0), Point3d(x1, y1, z1)))


def add_box(doc, index, name, geometry):
    attributes = ObjectAttributes()
    attributes.LayerIndex = index
    attributes.Name = name
    object_id = doc.Objects.AddBrep(geometry, attributes)
    require(object_id != System.Guid.Empty, f"添加失败 {name}")
    return object_id


def named_objects(doc):
    return {obj.Attributes.Name: obj for obj in doc.Objects}


def write(doc, path, update_active_path=False):
    require(not path.exists(), f"样本已存在 {path}")
    options = FileWriteOptions()
    options.SuppressDialogBoxes = True
    options.UpdateDocumentPath = update_active_path
    require(doc.WriteFile(str(path), options), f"保存失败 {path}")


def open_active(path):
    current = Rhino.RhinoDoc.ActiveDoc
    require(current is None or not current.Modified, "当前 Rhino 活动文档有未保存改动")
    opened, already_open = Rhino.RhinoDoc.Open(str(path))
    current = Rhino.RhinoDoc.ActiveDoc
    require(opened is not None and current is not None, f"打开失败 {path}")
    require(not already_open and opened.RuntimeSerialNumber == current.RuntimeSerialNumber
            and Path(current.Path).resolve() == path.resolve(), f"未实际重开 {path}")
    return current


def measure(doc):
    def point(p):
        return [p.X, p.Y, p.Z]

    objects = {}
    for name, obj in named_objects(doc).items():
        bbox = obj.Geometry.GetBoundingBox(True)
        objects[name] = {
            "id": str(obj.Id),
            "attributes_id": str(obj.Attributes.ObjectId),
            "type": obj.Geometry.GetType().Name,
            "layer_id": str(doc.Layers[obj.Attributes.LayerIndex].Id),
            "bbox_min": point(bbox.Min),
            "bbox_max": point(bbox.Max),
            "bbox_center": point(bbox.Center),
        }
    layers = [
        {"id": str(layer.Id), "index": layer.Index, "name": layer.Name}
        for layer in doc.Layers if not layer.IsDeleted
    ]
    return {
        "path": doc.Path,
        "document_serial": doc.RuntimeSerialNumber,
        "units": str(doc.ModelUnitSystem),
        "layers": layers,
        "objects": objects,
        "layer_count": doc.Layers.ActiveCount,
        "object_count": doc.Objects.Count,
        "entry_width_mm": (
            objects["Entry_Right_Jamb"]["bbox_min"][0] - objects["Entry_Left_Jamb"]["bbox_max"][0]
        ),
    }


def create_samples(directory):
    paths = [directory / (name + ".3dm") for name in ("V1", "V2", "V2_renamed")]
    require(not any(path.exists() for path in paths), "请用空样本目录")
    current = Rhino.RhinoDoc.ActiveDoc
    require(current is None or not current.Modified, "当前 Rhino 活动文档有未保存改动")
    doc = Rhino.RhinoDoc.CreateHeadless(None)
    try:
        doc.ModelUnitSystem = Rhino.UnitSystem.Millimeters
        doc.ModelAbsoluteTolerance = 0.001
        entry = doc.Layers.CurrentLayerIndex
        layer = Layer()
        layer.Name = "入口"
        layer.Color = Color.SteelBlue
        require(doc.Layers.Modify(layer, entry, True), "入口层改名失败")
        layer = Layer()
        layer.Name = "立面"
        layer.Color = Color.SandyBrown
        facade = doc.Layers.Add(layer)
        require(facade >= 0, "立面层创建失败")
        add_box(doc, entry, "Entry_Left_Jamb", box(-200, 0, -200, 0, 0, 3000))
        add_box(doc, entry, "Entry_Right_Jamb", box(2400, 2600, -200, 0, 0, 3000))
        for name, x in (("A", 0), ("B", 1800), ("C", 3600)):
            add_box(doc, facade, f"Facade_Panel_{name}", box(x, x + 1000, 0, 180, 3600, 4600))
        write(doc, paths[0])
    finally:
        doc.Dispose()

    doc = open_active(paths[0])
    before = measure(doc)
    objects = named_objects(doc)
    entry_id = objects["Entry_Right_Jamb"].Id
    panel_id = objects["Facade_Panel_B"].Id
    require(doc.Objects.Replace(entry_id, box(4000, 4200, -200, 0, 0, 3000)), "Replace 失败")
    moved = doc.Objects.Transform(panel_id, Transform.Translation(350, 0, 600), True)
    require(moved != System.Guid.Empty, "Transform(deleteOriginal=True) 失败")
    doc.Views.Redraw()
    edited = measure(doc)
    write(doc, paths[1], update_active_path=True)
    require(not doc.Modified and Path(doc.Path).resolve() == paths[1].resolve(), "另存 V2 失败")

    return {
        "rhino": str(Rhino.RhinoApp.Version),
        "v1_open": before,
        "v2_edited": edited,
        "replace_lookup_same_id": doc.Objects.FindId(entry_id) is not None,
        "transform_return_id": str(moved),
        "transform_input_id": str(panel_id),
        **rename_sample(directory),
    }


def rename_sample(directory):
    source = directory / "V2.3dm"
    target = directory / "V2_renamed.3dm"
    doc = Rhino.RhinoDoc.OpenHeadless(str(source))
    require(doc is not None, f"打开失败 {source}")
    try:
        v2_reopened = measure(doc)
        rename_facade(doc)
        write(doc, target)
        return {"v2_open_headless": v2_reopened, "renamed_at_save": measure(doc)}
    finally:
        doc.Dispose()


def rename_facade(doc):
    index = named_objects(doc)["Facade_Panel_B"].Attributes.LayerIndex
    layer = Layer()
    layer.CopyAttributesFrom(doc.Layers[index])
    layer.Name = "立面_改名测试"
    require(doc.Layers.Modify(layer, index, True), "立面层改名失败")


def make_controls(v2, directory):
    edited = directory / "V2_edits.3dm"
    reindexed = directory / "V2_reindexed.3dm"
    cross_layer = directory / "V2_cross_layer.3dm"
    doc = Rhino.RhinoDoc.OpenHeadless(str(v2))
    require(doc is not None, f"打开失败 {v2}")
    try:
        objects = named_objects(doc)
        a = objects["Facade_Panel_A"]
        a_id = a.Id
        a_attrs = a.Attributes.Duplicate()
        a_attrs.SetUserString("test", "属性改动")
        require(doc.Objects.ModifyAttributes(a_id, a_attrs, True), "属性对照修改失败")
        require(doc.Objects.Delete(objects["Facade_Panel_C"].Id, True), "删除对照失败")
        b_id = objects["Facade_Panel_B"].Id
        copy_id = doc.Objects.Transform(b_id, Transform.Identity, False)
        require(copy_id not in (b_id, System.Guid.Empty), "复制对照未生成新 GUID")
        write(doc, edited)

        a_attrs = doc.Objects.FindId(a_id).Attributes.Duplicate()
        entry_index = objects["Entry_Left_Jamb"].Attributes.LayerIndex
        a_attrs.LayerIndex = entry_index
        require(doc.Objects.ModifyAttributes(a_id, a_attrs, True), "跨层对照修改失败")
        require(doc.Objects.FindId(a_id).Attributes.LayerIndex == entry_index, "对象未跨层")
        write(doc, cross_layer)
    finally:
        doc.Dispose()

    # Rebuild only this temporary control's layer order from the same two IDs.
    original = File3dm.Read(str(edited))
    try:
        rebuilt = File3dm()
        try:
            rebuilt.Settings.ModelUnitSystem = original.Settings.ModelUnitSystem
            for layer in sorted(original.AllLayers, key=lambda item: item.Index, reverse=True):
                rebuilt.AllLayers.Add(layer)
            index_by_id = {layer.Id: layer.Index for layer in rebuilt.AllLayers}
            old_indices = {layer.Index: index_by_id[layer.Id] for layer in original.AllLayers}
            require(old_indices == {0: 1, 1: 0}, f"对照索引未互换 {old_indices}")
            for obj in original.Objects:
                attrs = obj.Attributes.Duplicate()
                attrs.LayerIndex = old_indices[attrs.LayerIndex]
                require(rebuilt.Objects.Add(obj.Geometry, attrs) == attrs.ObjectId, "对照对象 GUID 变化")
            require(rebuilt.Write(str(reindexed), 8), "写索引对照失败")
        finally:
            rebuilt.Dispose()
    finally:
        original.Dispose()
    return {"copy_of": str(b_id), "copy_id": str(copy_id), "moved_layer_id": str(a_id),
            "old_to_new_layer_indexes": old_indices}


def schedule(request):
    # Opening a new active document restarts RhinoAI's listener. The result must
    # survive that request even when the HTTP connection is dropped.
    result_path = Path(request["result_path"])

    def on_idle(sender, event):
        Rhino.RhinoApp.Idle -= on_idle
        try:
            if request["action"] == "create":
                result = create_samples(Path(request["directory"]))
            else:
                paths = [Path(item) for item in request["paths"]]
                active = Rhino.RhinoDoc.ActiveDoc
                if len(paths) > 1 and active and active.Path:
                    if Path(active.Path).resolve() == paths[0].resolve():
                        paths[0], paths[1] = paths[1], paths[0]
                result = {"rhino": str(Rhino.RhinoApp.Version), "models": {}}
                for path in paths:
                    result["models"][path.stem] = measure(open_active(path))
            payload = {"ok": True, "result": result}
        except Exception:
            payload = {"ok": False, "error": traceback.format_exc()}
        draft = result_path.with_suffix(".pending")
        draft.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        draft.rename(result_path)

    Rhino.RhinoApp.Idle += on_idle
    return {"scheduled": True}


def run_request(request):
    if request["action"] in ("create", "measure"):
        return schedule(request)
    if request["action"] == "rename":
        return rename_sample(Path(request["directory"]))
    if request["action"] == "controls":
        return make_controls(Path(request["v2"]), Path(request["directory"]))
    raise ValueError(request["action"])
