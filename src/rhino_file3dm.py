"""File3dm side of the ModelLedger experiment. Runs inside Rhino 8."""

import base64
from collections import Counter
from contextlib import contextmanager
import json

import Rhino
from Rhino.DocObjects import ObjectAttributes, ObjectColorSource, ObjectMaterialSource
from Rhino.FileIO import File3dm, SerializationOptions
from Rhino.Runtime import CommonObject
from Rhino.Geometry import BoundingBox, GeometryBase, InstanceReferenceGeometry
from System import Guid
from System.Runtime.Serialization import SerializationException


ORDINARY_TYPES = {"Brep", "Extrusion", "Mesh", "NurbsSurface", "Point", "PointCloud",
                  "LineCurve", "ArcCurve", "PolylineCurve", "NurbsCurve", "PolyCurve"}
SERIALIZATION = SerializationOptions()
WITHOUT_USER_DATA = SerializationOptions()
WITHOUT_USER_DATA.WriteUserData = False
GEOMETRY_ONLY = SerializationOptions()
GEOMETRY_ONLY.WriteRenderMeshes = GEOMETRY_ONLY.WriteAnalysisMeshes = False
EMPTY_ID = str(Guid.Empty)

# Archive helpers here and below repeat rhino_layer_fingerprint.py, which is injected separately.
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


@contextmanager
def read_model(path):
    model = File3dm.Read(path)
    if model is None:
        raise ValueError(f"无法读取 3dm {path}")
    try:
        yield model
    finally:
        model.Dispose()


class Snapshot:
    def __init__(self, model):
        self.units = str(model.Settings.ModelUnitSystem)
        self.layers = {}
        self.layer_resources = {}
        self.layer_links = {}
        self.resources = resource_ids(model)
        self.resource_items = {name: {str(item.Id): item for item in getattr(model, table)}
                               for name, table in RESOURCE_TABLES}
        indexes = {}
        for layer in model.AllLayers:
            key = str(layer.Id)
            if layer.Id == Guid.Empty or key in self.layers or layer.Index in indexes:
                raise ValueError("图层 GUID 或索引缺失或重复")
            self.layers[key] = {
                "id": key, "index": layer.Index, "name": layer.Name,
                "full_path": layer.FullPath, "parent_layer_id": str(layer.ParentLayerId),
                "object_count": 0,
            }
            indexes[layer.Index] = key
            self.layer_links[key] = {"materials": layer.RenderMaterialIndex, "linetypes": layer.LinetypeIndex}
            if layer.IsReference or layer.HasUserData:
                self.layer_resources[key] = layer.FullPath
        self.layer_archives = {str(layer.Id): archive_json(layer, SERIALIZATION) for layer in model.AllLayers}
        self.objects = {}
        self.object_layers = {}
        self.group_layers = {}
        for obj in model.Objects:
            attrs = obj.Attributes
            key = str(attrs.ObjectId)
            if attrs.ObjectId == Guid.Empty or key in self.objects:
                raise ValueError("对象 GUID 缺失或重复")
            layer_id = indexes.get(attrs.LayerIndex)
            if layer_id is None:
                raise ValueError(f"对象 {key} 的图层索引不存在 {attrs.LayerIndex}")
            self.objects[key] = obj
            self.object_layers[key] = layer_id
            for group in self.group_ids(attrs):
                self.group_layers.setdefault(group, set()).add(layer_id)

        self.definitions = {}
        self.definition_members = set()
        for definition in model.AllInstanceDefinitions:
            key = str(definition.Id)
            if key == EMPTY_ID or key in self.definitions:
                raise ValueError("块定义 GUID 缺失或重复")
            members = tuple(str(member_id) for member_id in definition.GetObjectIds())
            self.definition_members.update(members)
            self.definitions[key] = {
                "native": definition, "members": members,
                "children": {str(self.objects[item].Geometry.ParentIdefId) for item in members
                             if item in self.objects and is_instance(self.objects[item].Geometry)},
            }
        self.top_level = {}
        self.references = {}
        self.unowned_members = []
        for key, obj in self.objects.items():
            if key in self.definition_members:
                continue
            if obj.Attributes.IsInstanceDefinitionObject:
                self.unowned_members.append(key)
                continue
            layer_id = self.object_layers[key]
            self.top_level[key] = layer_id
            self.layers[layer_id]["object_count"] += 1
            if is_instance(obj.Geometry):
                self.record_reference(key, str(obj.Geometry.ParentIdefId))

    def group_ids(self, attrs):
        return [resource_id(self.resources["groups"], index) for index in attrs.GetGroupList() or ()]

    def record_reference(self, object_id, root_id):
        pending = [root_id]
        visited = set()
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            self.references.setdefault(key, {})[object_id] = root_id
            if key in self.definitions:
                pending.extend(self.definitions[key]["children"])

    def layer_lineage(self, layer_id):
        lineage = []
        while layer_id != EMPTY_ID:
            if layer_id in lineage or layer_id not in self.layers:
                raise ValueError(f"图层层级无效 {layer_id}")
            lineage.append(layer_id)
            layer_id = self.layers[layer_id]["parent_layer_id"]
        return lineage


def resolve_layer(selector, old, new):
    parsed, guid = Guid.TryParse(selector)
    if parsed:
        key = str(guid)
        if key in old.layers or key in new.layers:
            return key
        raise ValueError(f"两份文件均无图层 GUID {selector}")
    for field in ("full_path", "name"):
        matches = {key for model in (old, new) for key, layer in model.layers.items()
                   if layer[field].casefold() == selector.casefold()}
        if len(matches) == 1:
            return matches.pop()
        if matches:
            raise ValueError(f"图层选择有歧义 {selector}，请用图层 GUID")
    raise ValueError(f"两份文件均无图层 {selector}")


def compare_layers(old, new):
    result = []
    for key in sorted(old.layers.keys() | new.layers.keys()):
        before, after = old.layers.get(key), new.layers.get(key)
        matched = before is not None and after is not None
        result.append({
            "id": key, "old": before, "new": after, "matched_by_id": matched,
            "renamed": matched and before["name"] != after["name"],
            "full_path_changed": matched and before["full_path"] != after["full_path"],
            "parent_changed": matched and before["parent_layer_id"] != after["parent_layer_id"],
            "index_changed": matched and before["index"] != after["index"],
        })
    return result


def resource_equal(first, second):
    archives = [item.ToJSON(SERIALIZATION) for item in (first, second)]
    if archives[0] == archives[1]:
        return True
    try:
        copies = [CommonObject.FromJSON(archive) for archive in archives]
        for copy in copies:
            copy.Index = 0
        return copies[0].ToJSON(SERIALIZATION) == copies[1].ToJSON(SERIALIZATION)
    except SerializationException:
        # Rhino cannot rebuild some entries. Without proof they count as different.
        return False


def user_strings(item):
    strings = item.GetUserStrings()
    return dict(sorted((key, strings[key]) for key in strings.AllKeys))


def is_instance(geometry):
    return isinstance(geometry, InstanceReferenceGeometry)


def instance_reference(geometry):
    return {"parent_idef_id": str(geometry.ParentIdefId),
            "xform": list(geometry.Xform.ToDoubleArray(True))}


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
    # Same rule as rhino_layer_fingerprint.py, which is injected separately.
    # Breps and revolved surfaces save lazily cached bounding boxes. Saving can write
    # an empty cache, so fill it before comparing. Options must leave out cached display meshes.
    geometry.GetBoundingBox(False)
    if geometry.GetType().Name == "Brep":
        for surface in geometry.Surfaces:
            surface.GetBoundingBox(False)
    return archive_json(geometry, options)


def geometry_equal(first, second):
    if first.GetType() != second.GetType():
        return False
    if is_instance(first):
        return instance_reference(first) == instance_reference(second)
    # GeometryEquals also reports cache-only differences. Identical archives are equal.
    return (GeometryBase.GeometryEquals(first, second)
            or geometry_archive(first, GEOMETRY_ONLY) == geometry_archive(second, GEOMETRY_ONLY))


def compare_object(old, new, key):
    before, after = old.objects.get(key), new.objects.get(key)
    if before is None:
        return "added", []
    if after is None:
        return "deleted", []
    changes = []
    if not geometry_equal(before.Geometry, after.Geometry):
        changes.append("geometry")
    elif ((before.Geometry.HasUserData or after.Geometry.HasUserData)
          and geometry_archive(before.Geometry, GEOMETRY_ONLY) != geometry_archive(after.Geometry, GEOMETRY_ONLY)):
        changes.append("geometry_user_data")
    if (attributes_archive(before.Attributes, old.resources, SERIALIZATION)
            != attributes_archive(after.Attributes, new.resources, SERIALIZATION)) or user_strings(before.Geometry) != user_strings(after.Geometry):
        changes.append("attributes")
    if old.object_layers[key] != new.object_layers[key]:
        changes.append("layer")
        return "moved_layer", changes
    return ("modified" if changes else "unchanged"), changes


def coordinates(point):
    return [point.X, point.Y, point.Z]


def model_bounds(snapshot, geometry):
    if not is_instance(geometry):
        return geometry.GetBoundingBox(True)
    definition = snapshot.definitions.get(str(geometry.ParentIdefId))
    if definition is None or any(member not in snapshot.objects for member in definition["members"]):
        return BoundingBox.Empty
    if definition["children"]:
        return geometry.GetBoundingBox(True)
    # The instance's cached bounds can be absent in File3dm. For flat blocks,
    # resolve the members and measure them in the instance's coordinates.
    bounds = BoundingBox.Empty
    for member in definition["members"]:
        bounds.Union(snapshot.objects[member].Geometry.GetBoundingBox(geometry.Xform))
    return bounds


def describe(snapshot, key):
    obj = snapshot.objects.get(key)
    if obj is None:
        return None
    attrs = obj.Attributes
    geo = obj.Geometry
    bbox = model_bounds(snapshot, geo)
    description = {
        "object_id": key, "layer_id": snapshot.object_layers[key],
        "layer_index": attrs.LayerIndex, "name": attrs.Name, "geometry_type": geo.GetType().Name,
        "bbox_min": coordinates(bbox.Min) if bbox.IsValid else None,
        "bbox_max": coordinates(bbox.Max) if bbox.IsValid else None,
        "bbox_center": coordinates(bbox.Center) if bbox.IsValid else None,
        "geometry_crc32": geo.DataCRC(0),
        "object_user_strings": user_strings(attrs),
        "geometry_user_strings": user_strings(geo),
    }
    if is_instance(geo):
        description.update(instance_reference(geo))
    return description


def build_diff(old, new, layer_id):
    result = []
    for key in sorted(old.top_level.keys() | new.top_level.keys()):
        if layer_id not in (old.top_level.get(key), new.top_level.get(key)):
            continue
        status, changes = compare_object(old, new, key)
        if key in old.objects and key in new.objects and (key in old.top_level) != (key in new.top_level):
            status = "changed_membership"
            changes.append("definition_membership")
        before, after = describe(old, key), describe(new, key)
        delta = {}
        if before and after:
            for field in ("bbox_min", "bbox_max", "bbox_center"):
                if before[field] is not None and after[field] is not None:
                    delta[field] = [b - a for a, b in zip(before[field], after[field])]
        result.append({"object_id": key, "status": status, "changes": changes,
                       "old": before, "new": after, "delta_new_minus_old": delta})
    return result


def definition_metadata(definition):
    return [definition.Description, definition.Url, definition.UrlDescription,
            definition.SourceArchive, definition.IsReference, user_strings(definition)]


def describe_definition(snapshot, key):
    record = snapshot.definitions.get(key)
    if record is None:
        return None
    native = record["native"]
    members = []
    for member in record["members"]:
        item = describe(snapshot, member)
        if item is None:
            members.append({"object_id": member, "missing": True})
            continue
        item["layer_path"] = snapshot.layers[item["layer_id"]]["full_path"]
        item["is_definition_object"] = snapshot.objects[member].Attributes.IsInstanceDefinitionObject
        item["is_reference"] = snapshot.objects[member].IsReference
        members.append(item)
    return {"name": native.Name, "index": native.Index, "is_reference": native.IsReference,
            "member_ids": list(record["members"]), "members": members,
            "nested_definition_ids": sorted(record["children"])}


def compare_definition_content(old, new, key):
    before, after = old.definitions.get(key), new.definitions.get(key)
    if before is None or after is None:
        return ["missing_in_source" if before is None else "missing_in_target"], []
    changes = []
    if definition_metadata(before["native"]) != definition_metadata(after["native"]):
        changes.append("metadata")
    if before["members"] != after["members"]:
        changes.append("member_ids_or_order")
    member_changes = []
    for member in sorted(set(before["members"]) & set(after["members"])):
        if member not in old.objects or member not in new.objects:
            member_changes.append({"object_id": member, "changes": ["unresolved_member"]})
            continue
        _, fields = compare_object(old, new, member)
        if old.layer_lineage(old.object_layers[member]) != new.layer_lineage(new.object_layers[member]):
            fields.append("layer_hierarchy")
        if fields:
            member_changes.append({"object_id": member, "changes": fields})
    if member_changes:
        changes.append("members")
    return changes, member_changes


def instances(snapshot, key, selected_layer):
    inside, outside = [], []
    for object_id, root_id in sorted(snapshot.references.get(key, {}).items()):
        layer_id = snapshot.top_level[object_id]
        obj = snapshot.objects[object_id]
        item = {"object_id": object_id, "name": obj.Attributes.Name,
                "layer_id": layer_id, "layer_path": snapshot.layers[layer_id]["full_path"],
                **instance_reference(obj.Geometry), "indirect": root_id != key}
        (inside if layer_id == selected_layer else outside).append(item)
    return inside, outside


def block_dependencies(old, new, selected_layer):
    rows = []
    for key in sorted(old.references.keys() | new.references.keys()):
        if not any(snapshot.top_level[object_id] == selected_layer
                   for snapshot in (old, new) for object_id in snapshot.references.get(key, {})):
            continue
        old_inside, old_outside = instances(old, key, selected_layer)
        new_inside, new_outside = instances(new, key, selected_layer)
        before, after = describe_definition(old, key), describe_definition(new, key)
        changes, member_changes = compare_definition_content(old, new, key)
        matched = before is not None and after is not None
        rows.append({"definition_id": key, "old": before, "new": after, "matched_by_id": matched,
                     "renamed": matched and before["name"] != after["name"],
                     "index_changed": matched and before["index"] != after["index"],
                     "content_changed": bool(changes), "changes": changes, "member_changes": member_changes,
                     "layer_instances": {"old": old_inside, "new": new_inside},
                     "other_layer_instances": {"old": old_outside, "new": new_outside},
                     "cross_layer_impact": bool(changes and (old_outside or new_outside))})
    return rows


def write_support(obj, *, definition_member=False, shared=False):
    """Return why an object cannot be copied. With shared, resource_blockers checks its table references."""
    geo, attrs = obj.Geometry, obj.Attributes
    if (geo.GetType().Name not in ORDINARY_TYPES and not is_instance(geo)) or not geo.IsValid:
        return "几何类型超出支持范围或几何无效"
    if obj.IsReference or obj.HasUserData:
        return "对象为外部参照或携带未验证的对象级数据"
    if geo.HasUserData or geo.GetUserStrings().Count:
        return "几何携带用户数据，尚未验证跨文件写回"
    # Permit names, user strings and normal built-in colors. Refuse attributes whose
    # references (viewport, plugin data) are not remapped.
    if attrs.UserData.Count != int(attrs.UserStringCount > 0):
        return "对象携带用户字符串以外的用户数据"
    if attrs.GroupCount and not shared:
        return "对象引用了未验证的组"
    if not shared and (attrs.MaterialIndex >= 0 or attrs.MaterialSource != ObjectMaterialSource.MaterialFromLayer):
        return "对象引用了未验证的材质"
    if attrs.ColorSource not in (ObjectColorSource.ColorFromLayer, ObjectColorSource.ColorFromObject):
        return "对象颜色依赖材质或父对象"
    plain = attrs.Duplicate()
    plain.LayerIndex = 0
    plain.ObjectId = Guid.Empty
    plain.Name = None
    defaults = ObjectAttributes()
    if definition_member:
        plain.Mode = defaults.Mode
    if shared:
        plain.RemoveFromAllGroups()
        plain.MaterialIndex, plain.MaterialSource = defaults.MaterialIndex, defaults.MaterialSource
        plain.LinetypeIndex, plain.LinetypeSource = defaults.LinetypeIndex, defaults.LinetypeSource
    plain.ObjectColor = defaults.ObjectColor
    plain.ColorSource = defaults.ColorSource
    if plain.ToJSON(WITHOUT_USER_DATA) != defaults.ToJSON(WITHOUT_USER_DATA):
        return "对象含未验证的属性或资源引用"
    return None


def dependency_blockers(old, new, dependencies):
    blockers = []
    for row in dependencies:
        key = row["definition_id"]
        label = f'{(row["new"] or row["old"] or {}).get("name", "未解析块定义")} ({key})'
        if not row["matched_by_id"]:
            missing = [name for name, side in (("源", "old"), ("目标", "new")) if row[side] is None]
            blockers.append(f'{"和".join(missing)}文件缺失同 ID 块定义 {label}')
        if row["cross_layer_impact"]:
            outside = row["other_layer_instances"]
            impacted = {f'{ref["layer_path"]} / {ref["name"] or "未命名"} ({ref["object_id"]})'
                        for side in ("old", "new") for ref in outside[side]}
            blockers.append(f'共用块定义 {label} 发生变化，波及层外实例 {"、".join(sorted(impacted))}')
        elif row["matched_by_id"] and row["content_changed"]:
            blockers.append(f"块定义 {label} 的内容已变化，未发现层外实例，本轮未验证定义重写")
        reasons = set()
        for side, snapshot in (("old", old), ("new", new)):
            record = snapshot.definitions.get(key)
            if record is None:
                continue
            native = record["native"]
            if native.IsReference or native.SourceArchive or native.HasUserData:
                reasons.add("定义含外链、参照或未验证的用户数据")
            refs = row["layer_instances"][side] + row["other_layer_instances"][side]
            if record["children"] or any(ref["indirect"] for ref in refs):
                reasons.add("涉及嵌套块，当前未验证写回")
            check = [ref["object_id"] for ref in row["layer_instances"][side]]
            for member in record["members"]:
                if member not in snapshot.objects or not snapshot.objects[member].Attributes.IsInstanceDefinitionObject:
                    reasons.add(f"定义成员缺失或归属异常 {member}")
                else:
                    check.append(member)
            for object_id in check:
                reason = write_support(snapshot.objects[object_id],
                                       definition_member=object_id in snapshot.definition_members)
                if reason:
                    reasons.add(f"{object_id} {reason}")
                reasons.update(layer_blockers(old, new, snapshot.object_layers[object_id]))
        blockers.extend(f"块定义 {label} {reason}" for reason in sorted(reasons))
    return blockers


RESOURCE_LABELS = (("materials", "材质", "MaterialIndex"), ("linetypes", "线型", "LinetypeIndex"))


def same_resource(old, new, name, first, second):
    if first < 0 or second < 0:
        return first == second
    ident = resource_id(old.resources[name], first)
    items = [snapshot.resource_items[name].get(ident) for snapshot in (old, new)]
    return (ident == resource_id(new.resources[name], second) and None not in items
            and resource_equal(*items))


def resource_blockers(source, target, object_id, layers, *, writing=True):
    """Why copying the object into target could change its look or any group outside the given layers."""
    attrs = (source if writing else target).objects[object_id].Attributes
    blockers = []
    if writing:
        for name, label, field in RESOURCE_LABELS:
            index = getattr(attrs, field)
            ident = resource_id(source.resources[name], index)
            positions = {value: key for key, value in target.resources[name].items()}
            if index >= 0 and not same_resource(source, target, name, index, positions.get(ident, -1)):
                blockers.append(f"对象使用的{label}在目标文件中不存在或内容不同")
    blockers.extend(group_blockers(source, target, (source if writing else target).group_ids(attrs), layers))
    return blockers


def group_blockers(source, target, groups, layers=None):
    blockers = []
    for group in groups:
        item = source.resource_items["groups"].get(group) or target.resource_items["groups"].get(group)
        if item is None:
            blockers.append("对象所在的组记录缺失")
            continue
        # A group must stay on a single managed layer, even for multi-layer check-ins.
        involved = {key: snapshot.layers[key]["full_path"]
                    for snapshot in (source, target) for key in snapshot.group_layers.get(group, ())}
        if len(involved) != 1 or (layers is not None and not involved.keys() <= layers):
            blockers.append(f"组 {item.Name or group} 涉及多个图层或超出写回范围（{'、'.join(sorted(involved.values()))}），无法局部写回")
    return blockers


def layer_blockers(source, target, key):
    blockers = []
    for snapshot in (source, target):
        for layer_id in snapshot.layer_lineage(key) if key in snapshot.layers else ():
            if layer_id in snapshot.layer_resources:
                blockers.append(f"图层 {snapshot.layer_resources[layer_id]} 来自外部参照或带有未验证的插件数据")
    if key in source.layers and key in target.layers:
        for name, label, _ in RESOURCE_LABELS:
            if not same_resource(source, target, name, source.layer_links[key][name], target.layer_links[key][name]):
                blockers.append(f"图层 {target.layers[key]['full_path']} 的{label}在两个版本中不同，只恢复物体会改变外观")
    return list(dict.fromkeys(blockers))


def resource_positions(model):
    return {name: {str(item.Id): item.Index for item in getattr(model, table)} for name, table in RESOURCE_TABLES}


def copy_attributes(source, object_id, candidate, tables, layer_index):
    """Duplicate attributes for candidate, pointing layer, material, linetype and groups at its own tables."""
    attrs = source.objects[object_id].Attributes.Duplicate()
    groups = source.group_ids(attrs)
    attrs.LayerIndex = layer_index
    if attrs.MaterialIndex >= 0:
        attrs.MaterialIndex = tables["materials"][resource_id(source.resources["materials"], attrs.MaterialIndex)]
    if attrs.LinetypeIndex >= 0:
        attrs.LinetypeIndex = tables["linetypes"][resource_id(source.resources["linetypes"], attrs.LinetypeIndex)]
    attrs.RemoveFromAllGroups()
    for group in groups:
        if group not in tables["groups"]:
            candidate.AllGroups.Add(source.resource_items["groups"][group])
            tables["groups"] = {str(item.Id): item.Index for item in candidate.AllGroups}
        attrs.AddToGroup(tables["groups"][group])
    return attrs


def verify_resources(actual, target, source):
    for name, _ in RESOURCE_TABLES:
        before, after = target.resource_items[name], actual.resource_items[name]
        added = after.keys() - before.keys()
        if before.keys() - after.keys() or added and (name != "groups" or added - source.resource_items[name].keys()):
            raise RuntimeError(f"写回校验失败，共享资源表 {name} 发生变化")
        for key, item in after.items():
            if not resource_equal(item, (source.resource_items[name] if key in added else before)[key]):
                raise RuntimeError(f"写回校验失败，共享资源内容发生变化 {name} {key}")


def plan_restore(old, new, key, differences, dependencies):
    before, after = old.layers.get(key), new.layers.get(key)
    blockers = []
    if before is None or after is None:
        blockers.append("源与目标必须存在相同的 Layer.Id")
    if old.units != new.units:
        blockers.append("文档单位不同，当前不做单位转换")
    if old.unowned_members or new.unowned_members:
        blockers.append("存在未归属任何块定义的内部对象，无法验证写回")
    blockers.extend(dependency_blockers(old, new, dependencies))
    if any(row["status"] != "unchanged" for row in differences):
        blockers.extend(reason for reason in layer_blockers(old, new, key) if reason not in blockers)
    operations = []
    for row in differences:
        object_id, status = row["object_id"], row["status"]
        reason = None
        if status == "moved_layer":
            reason = "同一 ObjectId 跨图层，写回会影响所选层以外的对象归属"
        elif status == "changed_membership":
            reason = "同一 ObjectId 在独立对象与定义成员之间切换，无法局部写回"
        elif status != "unchanged":
            reasons = [write_support(model.objects[object_id], shared=True)
                       for model in (old, new) if object_id in model.objects]
            for writing, model in ((True, old), (False, new)):
                if object_id in model.objects:
                    reasons.extend(resource_blockers(old, new, object_id, {key}, writing=writing))
            reason = "；".join(sorted({item for item in reasons if item})) or None
        action = {"added": "delete", "deleted": "add", "modified": "replace",
                  "unchanged": "skip", "moved_layer": "skip", "changed_membership": "skip"}[status]
        if reason:
            row_name = (row["old"] or row["new"])["name"] or "未命名"
            blockers.append(f"{row_name} ({object_id}) {reason}")
            action = "skip"
        operations.append({"action": action, "object_id": object_id,
                           "name": (row["old"] or row["new"])["name"],
                           "reason": reason or ("对象一致" if status == "unchanged" else None)})
    return {
        "can_execute": not blockers, "blockers": blockers, "operations": operations,
        "counts": dict(Counter(item["action"] for item in operations)),
        "mapping": {"layer_id": key, "old_index": before["index"] if before else None,
                    "target_index": after["index"] if after else None,
                    "old_name": before["name"] if before else None,
                    "target_name": after["name"] if after else None},
        "risks": ["还原指定层中的独立对象和可验证的块实例，沿用目标图层表和块定义表",
                  "GUID 变化只会表现为新增或删除，适配器不推断对象血缘",
                  "按原生几何、属性、材质、线型和组验证对象，不保证插件数据保真"],
    }


def write_restore(old, new, key, plan, stage, target_path):
    # Use a separate model instance so the original target remains available for verification.
    with read_model(target_path) as candidate:
        tables = resource_positions(candidate)
        for item in plan["operations"]:
            action, id_text = item["action"], item["object_id"]
            object_id = Guid(id_text)
            if action in ("delete", "replace") and not candidate.Objects.Delete(object_id):
                raise RuntimeError(f"删除目标对象失败 {id_text}")
            if action in ("add", "replace"):
                obj = old.objects[id_text]
                attrs = copy_attributes(old, id_text, candidate, tables,
                                        new.layers[old.object_layers[id_text]]["index"])
                geometry = obj.Geometry
                if is_instance(geometry):
                    # The plan verified the same ParentIdefId and content in the
                    # target table. Carry the native reference and its cached bounds.
                    written = candidate.Objects.AddInstanceObject(geometry, attrs)
                else:
                    written = candidate.Objects.Add(geometry, attrs)
                if written != object_id:
                    raise RuntimeError(f"写回未保留 ObjectId {id_text} -> {written}")
        if not candidate.Write(stage, 8):
            raise RuntimeError("File3dm 写入失败")

    with read_model(stage) as saved:
        actual = Snapshot(saved)
        if actual.units != new.units or actual.layer_archives != new.layer_archives:
            raise RuntimeError("写回校验失败，目标单位或图层表发生变化")
        verify_resources(actual, new, old)
        if actual.definitions.keys() != new.definitions.keys():
            raise RuntimeError("写回校验失败，目标块定义集合发生变化")
        for definition_id, definition in new.definitions.items():
            if (actual.definitions[definition_id]["native"].ToJSON(SERIALIZATION)
                    != definition["native"].ToJSON(SERIALIZATION)
                    or compare_definition_content(new, actual, definition_id)[0]):
                raise RuntimeError(f"写回校验失败，目标块定义发生变化 {definition_id}")
        verified = {}
        restored_ids = {obj_id for obj_id, layer_id in old.top_level.items() if layer_id == key}
        replaced_ids = {obj_id for obj_id, layer_id in new.top_level.items() if layer_id == key}
        for obj_id in sorted(restored_ids | (new.objects.keys() - replaced_ids)):
            snapshot = old if obj_id in restored_ids else new
            if compare_object(snapshot, actual, obj_id)[0] != "unchanged":
                raise RuntimeError(f"写回校验失败，对象不一致 {obj_id}")
            verified[obj_id] = ("restored_layer" if snapshot is old else
                                "definition_member" if obj_id in new.definition_members else "other_layer")
        if verified.keys() != actual.objects.keys():
            raise RuntimeError("写回校验失败，存在未预期的对象")
        return {"object_ids": verified, "layers": list(actual.layers.values()),
                "definition_ids": sorted(actual.definitions)}


def run_request(request):
    with read_model(request["old"]) as before, read_model(request["new"]) as after:
        old, new = Snapshot(before), Snapshot(after)
        action = request["action"]
        result = {"rhino": str(Rhino.RhinoApp.Version), "source_units": old.units,
                  "target_units": new.units}
        layers = compare_layers(old, new)
        if action == "layers":
            return {**result, "layers": layers}
        key = resolve_layer(request["layer"], old, new)
        differences = build_diff(old, new, key)
        result["layer"] = next(layer for layer in layers if layer["id"] == key)
        dependencies = block_dependencies(old, new, key)
        result["block_dependencies"] = dependencies
        if action == "diff":
            return {**result, "objects": differences,
                    "counts": dict(Counter(row["status"] for row in differences))}
        if action != "restore":
            raise ValueError(action)
        plan = plan_restore(old, new, key, differences, dependencies)
        result.update(plan)
        if request.get("stage") and plan["can_execute"]:
            result["verified"] = write_restore(old, new, key, plan, request["stage"], request["new"])
        return result
