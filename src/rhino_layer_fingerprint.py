"""Fingerprint a File3dm inside Rhino for version indexes and recovery points."""

import base64
import hashlib
import json
import re

ARCHIVE = re.compile(r"备份|旧版|历史版本|存档|保留旧|旧方案|\bbackup\b|"
                     r"(?:^|[\W_])(?:backup|archive|old|v\d+)(?:[\W_]|$)", re.I)


LAYER_INDEX_ALGORITHM = 2
SHARED_TABLES = (
    ("materials", "AllMaterials"),
    ("block_definitions", "AllInstanceDefinitions"),
    ("groups", "AllGroups"),
    ("linetypes", "AllLinetypes"),
    ("hatch_patterns", "AllHatchPatterns"),
    ("dimension_styles", "AllDimStyles"),
)
SHARED_CATEGORIES = ("units_and_tolerances", "document_strings") + tuple(
    name for name, table in SHARED_TABLES
)

_FINGERPRINT_ENCODER = json.JSONEncoder(sort_keys=True)
_JSON_CHUNK_CHARS = 64 * 1024
_JSON_BATCH_ITEMS = 1024


def _update_json_string(update, value):
    update(b'"')
    for start in range(0, len(value), _JSON_CHUNK_CHARS):
        chunk = value[start:start + _JSON_CHUNK_CHARS]
        # Default JSON escaping is local to each character. Keep only the outer quotes.
        update(_FINGERPRINT_ENCODER.encode(chunk)[1:-1].encode("utf-8"))
    update(b'"')


def _update_json_array(update, value):
    update(b"[")
    batch = []
    batch_chars = 0
    for index, item in enumerate(value):
        item_chars = len(item) if type(item) is str else 0
        if batch and (len(batch) == _JSON_BATCH_ITEMS or batch_chars + item_chars > _JSON_CHUNK_CHARS):
            update(_FINGERPRINT_ENCODER.encode(batch)[1:-1].encode("utf-8"))
            batch.clear()
            batch_chars = 0
        if not batch and index:
            update(b", ")
        if item_chars > _JSON_CHUNK_CHARS:
            _update_json_string(update, item)
        else:
            batch.append(item)
            batch_chars += item_chars
    if batch:
        update(_FINGERPRINT_ENCODER.encode(batch)[1:-1].encode("utf-8"))
    update(b"]")


def fingerprint_digest(value):
    value_type = type(value)
    if value_type is str and len(value) > _JSON_CHUNK_CHARS:
        digest = hashlib.sha256()
        _update_json_string(digest.update, value)
        return digest.hexdigest()
    if value_type is list or value_type is tuple:
        too_many_items = len(value) > _JSON_BATCH_ITEMS
        batch_chars = 0
        if not too_many_items:
            for item in value:
                if type(item) is str:
                    batch_chars += len(item)
                    if batch_chars > _JSON_CHUNK_CHARS:
                        break
        if too_many_items or batch_chars > _JSON_CHUNK_CHARS:
            digest = hashlib.sha256()
            _update_json_array(digest.update, value)
            return digest.hexdigest()
    return hashlib.sha256(_FINGERPRINT_ENCODER.encode(value).encode("utf-8")).hexdigest()


def archive_json(item, options):
    """Serialize item. Rhino reverses attached user data on every save, so sort those chunks."""
    text = item.ToJSON(options)
    if item.UserData.Count < 2:
        return text
    value = json.loads(text)
    data = base64.b64decode(value["data"])
    # OpenNURBS class chunk: code, 64-bit length, then child chunks. 0x00027FFD is one user data item.
    start, plain, user_data = 12, [], []
    end = 12 + int.from_bytes(data[4:12], "little")
    if data[:4] != b"\xfa\x7f\x02\x00" or end > len(data):
        return text
    while start + 12 <= end:
        stop = start + 12 + int.from_bytes(data[start + 4:start + 12], "little")
        code = data[start:start + 4]
        if code == b"\xff\x7f\x02\x80":
            break
        if stop > end:
            return text
        (user_data if code == b"\xfd\x7f\x02\x00" else plain).append(data[start:stop])
        start = stop
    if len(user_data) < 2:
        return text
    chunks = [data[:12], *plain, *sorted(user_data), data[start:]]
    value["data"] = base64.b64encode(b"".join(chunks)).decode("ascii")
    return json.dumps(value, sort_keys=True)


def geometry_archive(geometry, options):
    # Breps and revolved surfaces save lazily cached bounding boxes. Saving can write
    # an empty cache, so fill it before comparing. Options must leave out cached display meshes.
    geometry.GetBoundingBox(False)
    if geometry.GetType().Name == "Brep":
        for surface in geometry.Surfaces:
            surface.GetBoundingBox(False)
    return archive_json(geometry, options)


RESOURCE_TABLES = (("materials", "AllMaterials"), ("linetypes", "AllLinetypes"), ("groups", "AllGroups"))


def resource_ids(model):
    """Table positions shift when an earlier entry is deleted. Ids do not."""
    return {name: {item.Index: str(item.Id) for item in getattr(model, table)} for name, table in RESOURCE_TABLES}


def resource_id(ids, index):
    return index if index < 0 else ids.get(index, f"missing {index}")


def attributes_archive(attrs, ids, options):
    """Object attributes with shifting table positions replaced by ids. The layer is compared separately."""
    copy = attrs.Duplicate()
    links = [resource_id(ids["materials"], copy.MaterialIndex), resource_id(ids["linetypes"], copy.LinetypeIndex),
             sorted(str(resource_id(ids["groups"], index)) for index in copy.GetGroupList() or ())]
    copy.LayerIndex = 0
    copy.MaterialIndex = copy.LinetypeIndex = -1
    copy.RemoveFromAllGroups()
    return [archive_json(copy, options), links]


def layer_fingerprints(model, diagnostics=None, legacy=False, *, display=False):
    import Rhino
    import System

    options = Rhino.FileIO.SerializationOptions()
    geometry_options = Rhino.FileIO.SerializationOptions()
    geometry_options.WriteRenderMeshes = geometry_options.WriteAnalysisMeshes = False
    model_layers = list(model.AllLayers)
    keys = {layer.Index: (layer.FullPath if legacy else str(layer.Id)) for layer in model_layers}
    hidden = {keys[layer.Index]: 0 for layer in model_layers if not layer.IsVisible}
    off = set(hidden)
    groups = {key: [] for key in keys.values()}
    if not legacy and (len(groups) != len(model_layers) or str(System.Guid.Empty) in groups):
        raise ValueError("图层 GUID 或索引缺失或重复")
    ids = None if legacy else resource_ids(model)
    rows = {}
    normalized = {}
    presentation = []
    for layer in model_layers:
        key = keys[layer.Index]
        serialized = layer.ToJSON(options)
        if legacy:
            groups[key].append(fingerprint_digest(serialized))
            continue
        # Compare other layer properties even when a layer is also renamed or moved.
        detached = Rhino.Runtime.CommonObject.FromJSON(serialized)
        if detached is None:
            raise ValueError(f"无法从 JSON 还原图层 {layer.FullPath}")
        try:
            detached.Name = "Layer"
            detached.ParentLayerId = System.Guid.Empty
            links = [resource_id(ids["materials"], layer.RenderMaterialIndex),
                     resource_id(ids["linetypes"], layer.LinetypeIndex)]
            detached.Index = 0
            detached.RenderMaterialIndex = detached.LinetypeIndex = -1
            properties = fingerprint_digest([archive_json(detached, options), links])
            if display:
                # File3dm serializes the layer panel order as table order. Ignore
                # only global visibility on the detached copy, never object flags.
                presentation.append((key, bool(layer.IsVisible), bool(layer.GetPersistentVisibility())))
                if not ARCHIVE.search(layer.FullPath):
                    detached.IsVisible = True
                    detached.UnsetPersistentVisibility()
                normalized[key] = fingerprint_digest([archive_json(detached, options), links,
                                                       layer.Name, str(layer.ParentLayerId)])
        finally:
            detached.Dispose()
        rows[key] = {"name": layer.Name, "full_path": layer.FullPath,
                     "parent_layer_id": str(layer.ParentLayerId),
                     "attributes": fingerprint_digest([properties, layer.Name, str(layer.ParentLayerId)]),
                     "properties": properties}

    object_digests = {}
    for obj in model.Objects:
        attrs = obj.Attributes
        key = keys[attrs.LayerIndex]
        if key in off or not attrs.Visible:
            hidden[key] = hidden.get(key, 0) + 1
        geometry = obj.Geometry
        if legacy:
            parts = [attrs.ToJSON(options), geometry.ToJSON(options)]
        else:
            parts = [json.dumps(attributes_archive(attrs, ids, options)), geometry_archive(geometry, geometry_options)]
        object_id = str(attrs.ObjectId)
        digest = fingerprint_digest(parts if legacy else [object_id, *parts])
        groups[key].append(digest)
        if not legacy:
            if object_id in object_digests or attrs.ObjectId == System.Guid.Empty:
                raise ValueError("对象 GUID 缺失或重复")
            object_digests[object_id] = digest
        if diagnostics is not None:
            diagnostics[object_id] = {
                "type": geometry.GetType().Name, "layer": key,
                "attributes": fingerprint_digest(parts[0]), "geometry": fingerprint_digest(parts[1]),
            }
        del parts

    settings = model.Settings
    units = [str(settings.ModelUnitSystem), settings.ModelAbsoluteTolerance,
             settings.ModelAngleToleranceRadians, settings.ModelRelativeTolerance]
    strings = model.Strings
    strings = sorted((strings.GetKey(i), strings.GetValue(i)) for i in range(strings.Count))
    tables = {}
    for name, table in SHARED_TABLES:
        values = []
        for item in getattr(model, table):
            archive = item.ToJSON(options)
            if name == "block_definitions" and not legacy:
                members = sorted(str(key) for key in item.GetObjectIds())
                archive = [archive, [(key, object_digests.get(key)) for key in members]]
            values.append(fingerprint_digest(archive))
        tables[name] = values
    contents = {key: fingerprint_digest(sorted(values)) for key, values in groups.items()}
    if legacy:
        shared = units + [strings] + [tables[name] for name, _ in SHARED_TABLES]
        return {"layers": contents, "shared": fingerprint_digest(shared), "hidden": hidden}
    for key, row in rows.items():
        row.update(content=contents[key], object_count=len(groups[key]))
    units.extend((str(settings.PageUnitSystem), settings.PageAbsoluteTolerance,
                  settings.PageAngleToleranceRadians, settings.PageRelativeTolerance))
    shared = {"units_and_tolerances": fingerprint_digest(units),
              "document_strings": fingerprint_digest(strings)}
    shared.update({name: fingerprint_digest(values) for name, values in tables.items()})
    result = {"algorithm": LAYER_INDEX_ALGORITHM, "layers": rows, "shared": shared, "hidden": hidden}
    if display:
        result["display"] = dict(model=fingerprint_digest([normalized, contents, shared]),
                                 view=fingerprint_digest(presentation),
                                 order=fingerprint_digest([item[0] for item in presentation]))
    return result
