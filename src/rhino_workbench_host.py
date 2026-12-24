"""Workbench operations executed inside Rhino, after rhino_file3dm.py."""

import math
import json
import time
from pathlib import Path

from System.Drawing import Bitmap
from System.Drawing.Imaging import ImageFormat


def packed_bounds(bounds):
    if bounds.IsValid:
        values = coordinates(bounds.Min) + coordinates(bounds.Max)
        if all(math.isfinite(value) for value in values):
            return values
    return None


def preview_bounds(snapshot, geometry):
    bounds = model_bounds(snapshot, geometry)
    if packed_bounds(bounds) is not None or not is_instance(geometry):
        return bounds

    def union_members(instance, transform, lineage):
        key = str(instance.ParentIdefId)
        if key in lineage or key not in snapshot.definitions:
            return
        transform = transform * instance.Xform
        for member in snapshot.definitions[key]["members"]:
            obj = snapshot.objects.get(member)
            if obj is None:
                continue
            child = obj.Geometry
            if is_instance(child):
                union_members(child, transform, lineage | {key})
            else:
                bounds.Union(child.GetBoundingBox(transform))

    union_members(geometry, Rhino.Geometry.Transform.Identity, set())
    return bounds


def hex_color(color):
    return "#{:02x}{:02x}{:02x}".format(color.R, color.G, color.B)


def dense_mesh(snapshot, limit):
    # Include definition members once, just as layer_fingerprints does.
    if not limit:
        return False
    count = 0
    for obj in snapshot.objects.values():
        geometry = obj.Geometry
        if isinstance(geometry, Rhino.Geometry.Mesh):
            count += geometry.Vertices.Count
            if count >= limit:
                return True
    return False


def capture_version_cache(path, png_path, mesh_vertex_limit=0):
    with read_model(path) as model:
        snapshot = Snapshot(model)
        total = BoundingBox.Empty
        objects = []
        layer_colors = {str(layer.Id): layer.Color for layer in model.AllLayers}
        for key, layer in snapshot.top_level.items():
            obj = snapshot.objects[key]
            attrs = obj.Attributes
            color = layer_colors[layer]
            if attrs.ColorSource == ObjectColorSource.ColorFromObject:
                color = attrs.ObjectColor
            elif attrs.ColorSource == ObjectColorSource.ColorFromMaterial:
                if attrs.MaterialSource == ObjectMaterialSource.MaterialFromLayer:
                    index = model.AllLayers.FindIndex(attrs.LayerIndex).RenderMaterialIndex
                else:
                    index = attrs.MaterialIndex
                material = model.AllMaterials.FindIndex(index) if index >= 0 else None
                if material is not None:
                    color = material.DiffuseColor
            bounds = preview_bounds(snapshot, obj.Geometry)
            values = packed_bounds(bounds)
            if values is not None:
                total.Union(bounds)
            objects.append({"id": key, "layer_id": layer, "bbox_min": values[:3] if values else None,
                            "bbox_max": values[3:] if values else None, "color": hex_color(color)})
        layers = list(snapshot.layers.values())
        summary = {"units": snapshot.units, "layers": layers, "layer_count": len(layers),
                   "object_count": len(objects), "file_object_count": len(snapshot.objects),
                   "block_definition_count": len(snapshot.definitions), "objects": objects,
                   "bounds": packed_bounds(total)}
        # Some meshes serialize cached bounds. Compute the same preview data
        # before deferred fingerprinting as during an ordinary version capture.
        if png_path is None:
            return layer_fingerprints(model)
        index = None
        try:
            if dense_mesh(snapshot, mesh_vertex_limit):
                summary["layer_index_deferred"] = True
            else:
                index = layer_fingerprints(model)
        except Exception as exc:
            summary["layer_index_error"] = f"{type(exc).__name__}: {exc}"
    try:
        image = File3dm.ReadPreviewImage(path)
        if image is not None:
            try:
                scale = min(1, 720 / max(image.Width, image.Height))
                thumbnail = Bitmap(image, max(1, round(image.Width * scale)), max(1, round(image.Height * scale)))
                try:
                    thumbnail.Save(png_path, ImageFormat.Png)
                finally:
                    thumbnail.Dispose()
            finally:
                image.Dispose()
    except Exception:
        # A bad embedded bitmap must still allow the geometry preview.
        Path(png_path).unlink(missing_ok=True)
    return {"summary": summary, "index": index}


def workbench_layers(old, new):
    layers = compare_layers(old, new)
    counts = Counter()
    for key in old.top_level.keys() | new.top_level.keys():
        if (compare_object(old, new, key)[0] != "unchanged"
                or (key in old.top_level) != (key in new.top_level)):
            for layer in {old.top_level.get(key), new.top_level.get(key)} - {None}:
                counts[layer] += 1
    affected = {}
    for key in old.definitions.keys() | new.definitions.keys():
        if not compare_definition_content(old, new, key)[0]:
            continue
        for snapshot in (old, new):
            for object_id in snapshot.references.get(key, {}):
                affected.setdefault(snapshot.top_level[object_id], set()).add(object_id)
    for row in layers:
        row["changed_count"] = counts[row["id"]]
        row["affected_count"] = len(affected.get(row["id"], ()))
    return layers


def workbench_diff(old, new, selector, *, report_invalid_layer=False):
    try:
        key = resolve_layer(selector, old, new)
    except ValueError as exc:
        if report_invalid_layer:
            return {"invalid_layer": str(exc)}
        raise
    objects = build_diff(old, new, key)
    dependencies = block_dependencies(old, new, key)
    for row in dependencies:
        affected = {}
        if row["content_changed"]:
            for side in ("old", "new"):
                for ref in row["other_layer_instances"][side]:
                    affected[ref["object_id"]] = ref
                for member in (row[side] or {}).get("members", []):
                    if member.get("layer_id", key) != key:
                        affected[member["object_id"]] = member
        row["affected_components"] = list(affected.values())
    layer = next(row for row in compare_layers(old, new) if row["id"] == key)
    return {"layer": layer, "objects": objects, "block_dependencies": dependencies,
            "counts": dict(Counter(row["status"] for row in objects))}


def run_request(request):
    action = request["action"]
    if action == "display_proof":
        with read_model(request["snapshot"]) as model:
            proof = layer_fingerprints(model, display=True)["display"]
            # Unknown plug-in archives must never authorize removal of a snapshot.
            proof["document"] = fingerprint_digest(document_state(model))
            return proof
    if action == "health":
        doc = Rhino.RhinoDoc.ActiveDoc
        return {"version": str(Rhino.RhinoApp.Version), "active_document": (doc.Path or None) if doc else None,
                "modified": bool(doc and doc.Modified)}
    if action == "cache":
        return capture_version_cache(request["snapshot"], request["png"], int(request.get("mesh_vertex_limit", 0)))
    if action == "preview_layer_index":
        return capture_version_cache(request["snapshot"], None)
    if action == "layer_index":
        with read_model(request["snapshot"]) as model:
            return layer_fingerprints(model)
    if action == "restore":
        try:
            with read_model(request["old"]) as source, read_model(request["new"]) as target:
                plugin_archives(source)
                before = document_state(target)
                # write_restore checks groups by id, because restoring may add back a deleted group.
                before.pop("组表")
        except ValueError as exc:
            result = file3dm_request({**request, "stage": None})
            result["blockers"].append(str(exc))
            result["can_execute"] = False
            return result
        result = file3dm_request(request)
        if request.get("stage") and result["can_execute"]:
            with read_model(request["stage"]) as candidate:
                after = document_state(candidate)
                after.pop("组表")
                if after != before:
                    raise RuntimeError("恢复校验失败，目标模型的文档设置或共享资源表发生变化")
        return result
    if action == "open":
        def open_document(sender, event):
            Rhino.RhinoApp.Idle -= open_document
            if time.time() > float(request["deadline"]):
                return
            result = {}
            try:
                current = Rhino.RhinoDoc.ActiveDoc
                if current is not None and current.Modified:
                    result["error"] = "Rhino 当前文档有未保存修改，请先保存后再打开其他版本"
                    return
                path = Path(request["path"])
                if not path.is_file():
                    result["error"] = "要打开的模型文件已不存在"
                    return
                opened, _ = Rhino.RhinoDoc.Open(str(path))
                active = Rhino.RhinoDoc.ActiveDoc
                if opened is None or active is None or not active.Path or Path(active.Path).resolve() != path:
                    result["error"] = "Rhino 未能打开这份模型，请查看 Rhino 窗口"
                    return
                result["path"] = active.Path
            except Exception as exc:
                result["error"] = f"Rhino 打开模型失败，{exc}"
            finally:
                reply = Path(request["reply"])
                if reply.parent.is_dir():
                    draft = reply.with_suffix(".pending")
                    draft.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                    draft.rename(reply)

        Rhino.RhinoApp.Idle += open_document
        return {"scheduled": True}

    with read_model(request["old"]) as before, read_model(request["new"]) as after:
        old, new = Snapshot(before), Snapshot(after)
        units = {"source_units": old.units, "target_units": new.units}
        if action == "layers":
            return {**units, "layers": workbench_layers(old, new)}
        if action == "diff":
            return {**units, **workbench_diff(old, new, request["layer"],
                                             report_invalid_layer=request.get("report_invalid_layer", False))}
    raise ValueError("未知的工作台操作")
