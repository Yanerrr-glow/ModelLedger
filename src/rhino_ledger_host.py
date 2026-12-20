"""Ledger-specific comparisons inside Rhino, loaded after rhino_file3dm.py."""

from collections import defaultdict
import hashlib
import os
import struct
import xml.etree.ElementTree as ET

from Rhino.DocObjects import Layer
from Rhino.FileIO import BinaryArchiveException, BinaryArchiveReader
from System import Boolean, Func


RDK_PLUGIN_ID = "16592d58-4a2f-401d-bf5e-3b87741c1b1b"
LAYER_STRUCTURE_ID = "layer_structure"


def render_archive_digest(data):
    if len(data) < 8:
        return hashlib.sha256(data).hexdigest()
    version, length = struct.unpack_from("<II", data)
    end = 8 + length
    if version != 4 or end > len(data):
        return hashlib.sha256(data).hexdigest()
    try:
        xml = ET.fromstring(bytes(data[8:end]).rstrip(b"\0"))
    except ET.ParseError:
        return hashlib.sha256(data).hexdigest()
    document = xml.find("render-content-manager-document")
    provider = None
    if document is not None:
        # Saving in Rhino 8.36 can materialize the default render provider
        # and move an empty texture-proxy section without editing the model.
        provider = document.find("default-content-section")
        if (provider is not None and not provider.attrib
                and [(item.tag, item.text, item.attrib, len(item)) for item in provider]
                == [("plugin", "4F793AD6-60CE-4AAF-8A7E-6E36C752486C", {}, 0), ("rdk", "true", {}, 0)]):
            for item in list(provider):
                provider.remove(item)
        proxy = document.find("texture-proxy-section")
        if (proxy is not None and not proxy.attrib and len(proxy) == 1
                and proxy[0].tag == "combined" and not proxy[0].attrib and len(proxy[0]) == 0
                and not (proxy[0].text or "").strip()):
            document.remove(proxy)
    for item in xml.iter():
        if (len(item) or item is provider) and not (item.text or "").strip():
            item.text = None
        if not (item.tail or "").strip():
            item.tail = None
    normalized = ET.canonicalize(ET.tostring(xml)).encode("utf-8")
    digest = hashlib.sha256(normalized)
    digest.update(data[end:])
    return digest.hexdigest()


def read_plugin_data(model, entry):
    """Return the raw bytes. One call per byte is slow for archives over 1 MB, so read 16 at a time.

    Rhino does not report the length. Reading past the end raises, so count whole blocks first.
    """
    blocks = 0
    data = bytearray()

    def count(owner, reader):
        nonlocal blocks
        while not reader.AtEnd():
            reader.ReadGuid()
            blocks += 1
        return True

    def read(owner, reader):
        for _ in range(blocks):
            data.extend(bytes(reader.ReadGuid().ToByteArray()))
        while not reader.AtEnd():
            data.append(reader.ReadByte())
        return not reader.ReadErrorOccured

    try:
        model.PlugInData.TryRead(entry, Func[File3dm, BinaryArchiveReader, Boolean](count))
    except BinaryArchiveException:
        # Fewer than 16 bytes are left after the last whole block.
        pass
    if not model.PlugInData.TryRead(entry, Func[File3dm, BinaryArchiveReader, Boolean](read)):
        raise ValueError(f"无法校验文档渲染存档 ({entry.PlugInId})")
    return bytes(data)


def plugin_archives(model):
    # The built-in render archive is present even in the plain 3dm samples.
    # Verify its bytes without interpreting or transferring plugin data.
    archives = []
    for entry in model.PlugInData:
        plugin_id = str(entry.PlugInId)
        if plugin_id != RDK_PLUGIN_ID:
            raise ValueError(f"文档含未验证的插件数据 ({plugin_id})")
        archives.append(render_archive_digest(read_plugin_data(model, entry)))
    return archives


def normalized_dimstyle_archive(style):
    # Rhino 8 File3dm.Read() synthesizes a default DimensionStyle with a fresh
    # random Guid whenever a .3dm lacks a DimStyles table (e.g. rhino3dm outputs).
    copy = style.Duplicate()
    copy.Id = Guid.Empty
    return copy.ToJSON(SERIALIZATION)


def document_state(model):
    settings = model.Settings
    notes = model.Notes
    return {
        "文档单位与公差": (str(settings.ModelUnitSystem), settings.ModelAbsoluteTolerance,
                       settings.ModelAngleToleranceRadians, settings.ModelRelativeTolerance),
        "图纸单位与公差": (str(settings.PageUnitSystem), settings.PageAbsoluteTolerance,
                       settings.PageAngleToleranceRadians, settings.PageRelativeTolerance),
        "文档距离显示": (str(settings.ModelDistanceDisplayMode), settings.ModelDistanceDisplayPrecision,
                     str(settings.PageDistanceDisplayMode), settings.PageDistanceDisplayPrecision),
        "文档线型比例": settings.LinetypeDisplayScale,
        "文档基点": coordinates(settings.ModelBasepoint),
        "文档备注": (notes.Notes or "", notes.IsHtml),
        f"渲染存档 ({RDK_PLUGIN_ID})": plugin_archives(model),
        "文档字符串": {key: model.Strings.GetValue(key)
                   for key in (model.Strings.GetKey(index) for index in range(model.Strings.Count))},
        "标注样式表": [normalized_dimstyle_archive(item) for item in model.AllDimStyles],
        **{label: [item.ToJSON(SERIALIZATION) for item in getattr(model, table)]
           for label, table in (("材质表", "AllMaterials"), ("线型表", "AllLinetypes"),
                                ("组表", "AllGroups"),
                                ("填充样式表", "AllHatchPatterns"))},
    }


def layer_label(key, *snapshots):
    return next(snapshot.layers[key]["full_path"] for snapshot in snapshots if key in snapshot.layers)


def normalized_layer_archive(layer):
    copy = Layer.FromJSON(layer.ToJSON(SERIALIZATION))
    copy.Index = 0
    return archive_json(copy, SERIALIZATION)


def has_resources(snapshot, key):
    """Layer definitions with table references are not rewritten yet. Their objects can be."""
    return key in snapshot.layer_resources or any(index >= 0 for index in snapshot.layer_links.get(key, {}).values())


def ledger_snapshot(model):
    snapshot = Snapshot(model)
    snapshot.layer_archives = {str(layer.Id): normalized_layer_archive(layer) for layer in model.AllLayers}
    return snapshot


def scan(old_model, new_model, *, check_write_support=False, snapshots=None):
    old, new = snapshots or (ledger_snapshot(old_model), ledger_snapshot(new_model))
    affected = defaultdict(list)
    blockers = []
    try:
        before, after = document_state(old_model), document_state(new_model)
    except ValueError as exc:
        global_changes = [str(exc)]
    else:
        global_changes = [f"{key}发生变化，无法归属到可局部写回的图层"
                          for key in before if before[key] != after[key]]
    if old.unowned_members or new.unowned_members:
        global_changes.append("存在未归属任何块定义的内部对象")

    layer_changes = {key for key in old.layers.keys() | new.layers.keys()
                     if old.layer_archives.get(key) != new.layer_archives.get(key)}
    for key in sorted(layer_changes):
        before, after = old.layers.get(key), new.layers.get(key)
        change = "新增图层" if before is None else "删除图层" if after is None else "图层定义变化"
        reason = f"{change} {layer_label(key, new, old)} ({key})"
        affected[LAYER_STRUCTURE_ID].append(reason)
        if before is not None:
            affected[key].append(reason)
            if (after is None or before["parent_layer_id"] != after["parent_layer_id"]
                    or before["full_path"] != after["full_path"]):
                for child in sorted(old.layers.keys() - {key}):
                    if key in old.layer_lineage(child):
                        affected[child].append(f"{reason}，波及 {layer_label(child, new, old)}")
        if after is None and any(old.object_layers.get(member) == key for member in old.definition_members):
            blockers.append(f"{reason}，图层仍被块定义成员引用")
        if check_write_support and after is not None and (has_resources(new, key) or has_resources(old, key)):
            blockers.append(f"{reason}，包含未验证的共享资源或参照")

    for key in sorted(old.top_level.keys() | new.top_level.keys()):
        owners = {old.top_level.get(key), new.top_level.get(key)} - {None}
        status, _ = compare_object(old, new, key)
        if key in old.objects and key in new.objects and (key in old.top_level) != (key in new.top_level):
            status = "changed_membership"
        if status == "unchanged":
            continue
        obj = (new if key in new.objects else old).objects[key]
        name = obj.Attributes.Name or "未命名"
        reason = f"对象 {name} ({key}) {status}"
        if status == "changed_membership":
            blockers.append(f"对象 {name} ({key}) 切换块定义成员归属")
        elif status == "moved_layer":
            reason = (f"对象 {name} ({key}) 跨图层移动，"
                      f"{layer_label(old.top_level[key], old)} → {layer_label(new.top_level[key], new)}")
        if check_write_support:
            reasons = {write_support(snapshot.objects[key], shared=True)
                       for snapshot in (old, new) if key in snapshot.top_level} - {None}
            groups = {group for snapshot in (old, new) if key in snapshot.top_level
                      for group in snapshot.group_ids(snapshot.objects[key].Attributes)}
            reasons.update(group_blockers(new, old, groups))
            blockers.extend(f"对象 {name} ({key}) {problem}" for problem in sorted(reasons))
        for owner in sorted(owners):
            resource = owner if owner in old.layers else LAYER_STRUCTURE_ID
            affected[resource].append(f"{layer_label(owner, new, old)} / {reason}")

    for key in sorted(old.definitions.keys() | new.definitions.keys()):
        before, after = old.definitions.get(key), new.definitions.get(key)
        changes, _ = compare_definition_content(old, new, key)
        if before and after:
            if before["native"].ToJSON(SERIALIZATION) != after["native"].ToJSON(SERIALIZATION):
                changes.append("definition_archive")
            for snapshot, record in ((old, before), (new, after)):
                for member in record["members"]:
                    if member in snapshot.object_layers and layer_changes.intersection(
                            snapshot.layer_lineage(snapshot.object_layers[member])):
                        changes.append("member_layer")
        if not changes:
            continue
        refs = defaultdict(set)
        for snapshot in (old, new):
            for object_id in snapshot.references.get(key, {}):
                layer = snapshot.top_level[object_id]
                name = snapshot.objects[object_id].Attributes.Name or "未命名"
                refs[layer].add(f"{layer_label(layer, snapshot)} / {name} ({object_id})")
        name = (after or before)["native"].Name
        label = f"{'共用' if len(refs) > 1 else ''}块定义 {name} ({key}) 发生变化"
        if not refs:
            global_changes.append(f"无可追溯实例的块定义 {name} ({key}) 发生变化")
        for snapshot, record in ((old, before), (new, after)):
            if record is None:
                continue
            for member in record["members"]:
                layer = snapshot.object_layers.get(member)
                if layer is not None:
                    member_name = snapshot.objects[member].Attributes.Name or "未命名"
                    refs[layer].add(f'{layer_label(layer, snapshot)} / {member_name} ({member})')
        if not refs:
            continue
        for layer, objects in sorted(refs.items()):
            resource = layer if layer in old.layers else LAYER_STRUCTURE_ID
            affected[resource].append(f"{label}，波及 {'、'.join(sorted(objects))}")
        outside = "、".join(sorted({obj for objects in refs.values() for obj in objects}))
        blockers.append(f"{label}，波及 {outside}，当前未验证定义重写")
    return dict(affected), blockers, global_changes


def compare_scope(baseline, work, head, scope):
    base, source, target = map(ledger_snapshot, (baseline, work, head))
    base_impact, _, base_changes = scan(baseline, head, snapshots=(base, target))
    work_impact, _, work_changes = scan(work, head, snapshots=(source, target))
    for key in scope:
        base_changes.extend(base_impact.get(key, []))
        work_changes.extend(work_impact.get(key, []))
        if key == LAYER_STRUCTURE_ID:
            continue
        for previous, changes in ((base, base_changes), (source, work_changes)):
            if (key in previous.layers) != (key in target.layers):
                change = "新增图层" if key in target.layers else "删除图层"
                changes.append(f"{change} {layer_label(key, target, previous)} ({key})")
    if LAYER_STRUCTURE_ID in scope:
        added = source.layers.keys() - base.layers.keys()
        head_paths = {layer["full_path"].casefold(): key for key, layer in target.layers.items()}
        for key in sorted(added):
            path = source.layers[key]["full_path"]
            work_changes.extend(work_impact.get(key, []))
            occupant = head_paths.get(path.casefold())
            if occupant is not None and occupant != key:
                base_changes.append(f"新图层 {path} ({key}) 与 HEAD 图层 ({occupant}) 全路径冲突")
            if key in target.layers and (source.layer_archives[key] != target.layer_archives[key]
                                         or work_impact.get(key)):
                base_changes.append(f"新图层 {path} ({key}) 与 HEAD 同 GUID 图层内容冲突")
    return {"head_equals_base": not base_changes, "head_equals_work": not work_changes,
            "details": list(dict.fromkeys(base_changes + work_changes))}


def verify_scope(actual, source, target, managed):
    expected_layers = (target.layers.keys() - managed) | (source.layers.keys() & managed)
    if actual.layers.keys() != expected_layers:
        raise RuntimeError("写回校验失败，图层集合不符合预期")
    paths = set()
    for key in sorted(expected_layers):
        expected = source if key in managed else target
        path = actual.layers[key]["full_path"]
        if (path.casefold() in paths or path != expected.layers[key]["full_path"]
                or actual.layer_archives[key] != expected.layer_archives[key]):
            raise RuntimeError(f"写回校验失败，图层定义不一致或路径重复 {path} ({key})")
        paths.add(path.casefold())
    if actual.definitions.keys() != target.definitions.keys():
        raise RuntimeError("写回校验失败，块定义集合发生变化")
    for key, record in target.definitions.items():
        if (actual.definitions[key]["native"].ToJSON(SERIALIZATION) != record["native"].ToJSON(SERIALIZATION)
                or compare_definition_content(target, actual, key)[0]):
            raise RuntimeError(f"写回校验失败，块定义发生变化 {key}")
    from_work = {key for key, layer in source.top_level.items() if layer in managed}
    from_head = target.objects.keys() - {key for key, layer in target.top_level.items() if layer in managed}
    if from_work & from_head or actual.objects.keys() != from_work | from_head:
        raise RuntimeError("写回校验失败，对象集合不符合预期")
    for key in sorted(actual.objects):
        expected = source if key in from_work else target
        if compare_object(expected, actual, key)[0] != "unchanged":
            raise RuntimeError(f"写回校验失败，对象不一致 {key}")


def apply_scope(work, head, scope, head_path, output):
    if os.path.lexists(output):
        raise FileExistsError(f"候选输出必须尚不存在 {output}")
    source, target = ledger_snapshot(work), ledger_snapshot(head)
    if source.units != target.units:
        raise ValueError("文档单位不同，当前不做单位转换")
    plugin_archives(work)
    head_state = document_state(head)
    _, blockers, global_changes = scan(head, work, snapshots=(target, source))
    blockers.extend(global_changes)

    structure = LAYER_STRUCTURE_ID in scope
    layers = set(scope) - {LAYER_STRUCTURE_ID}
    created = source.layers.keys() - target.layers.keys() if structure else set()
    deleted = target.layers.keys() - source.layers.keys() if structure else set()
    updated = {key for key in source.layers.keys() & target.layers.keys()
               if source.layer_archives[key] != target.layer_archives[key] and (structure or key in layers)}
    managed = layers | created
    for key in sorted(created | deleted | updated):
        if key not in created and (not structure or key not in layers):
            blockers.append(f"图层定义变化超出签出范围 {layer_label(key, source, target)} ({key})")
        if key in created | updated and (has_resources(source, key) or has_resources(target, key)):
            blockers.append(f"图层含未验证的共享资源或参照 {layer_label(key, source, target)} ({key})")
    for key in sorted(target.layers.keys() - layers):
        if deleted.intersection(target.layer_lineage(key)):
            blockers.append(f"删除祖先图层需要同时签出子图层 {layer_label(key, target)} ({key})")
    for key in sorted(managed):
        blockers.extend(dependency_blockers(source, target, block_dependencies(source, target, key)))

    remove, write = [], []
    for key in sorted(source.top_level.keys() | target.top_level.keys()):
        old_layer, new_layer = target.top_level.get(key), source.top_level.get(key)
        if old_layer not in managed and new_layer not in managed:
            continue
        if compare_object(target, source, key)[0] == "unchanged":
            continue
        if any(layer is not None and layer not in managed for layer in (old_layer, new_layer)):
            blockers.append(f"对象 {key} 跨图层移动超出签出范围")
            continue
        for snapshot, layer in ((target, old_layer), (source, new_layer)):
            if layer is None:
                continue
            reasons = [write_support(snapshot.objects[key], shared=True),
                       *resource_blockers(source, target, key, managed, writing=snapshot is source)]
            blockers.extend(f"对象 {key} {reason}" for reason in reasons if reason)
            blockers.extend(layer_blockers(source, target, layer))
        if old_layer is not None:
            remove.append(key)
        if new_layer is not None:
            write.append(key)
    if blockers:
        raise ValueError("写回被阻断，" + "；".join(dict.fromkeys(blockers)))

    try:
        with read_model(head_path) as candidate:
            table = candidate.AllLayers
            positions = resource_positions(candidate)
            paths = {layer.FullPath.casefold() for layer in table}
            for key in sorted(created, key=lambda item: (len(source.layer_lineage(item)), item)):
                layer = work.AllLayers.FindId(Guid(key))
                path = source.layers[key]["full_path"].casefold()
                if (table.FindId(layer.Id) is not None or path in paths
                        or table.FindName(layer.Name, layer.ParentLayerId) is not None):
                    raise ValueError(f"新图层 GUID 或全路径冲突 {layer_label(key, source)} ({key})")
                table.Add(Layer.FromJSON(layer.ToJSON(SERIALIZATION)))
                added = table.FindId(layer.Id)
                if added is None or added.Name != layer.Name or added.ParentLayerId != layer.ParentLayerId:
                    raise RuntimeError(f"创建图层未保留稳定身份 {key}")
                paths.add(path)
            for key in sorted(updated, key=lambda item: (len(source.layer_lineage(item)), item)):
                layer = table.FindId(Guid(key))
                desired = work.AllLayers.FindId(Guid(key))
                index = layer.Index
                layer.CopyAttributesFrom(desired)
                layer.Index = index
                layer.Name = desired.Name
                layer.ParentLayerId = desired.ParentLayerId

            for key in remove:
                if not candidate.Objects.Delete(Guid(key)):
                    raise RuntimeError(f"删除目标对象失败 {key}")
            for key in write:
                obj = source.objects[key]
                attrs = copy_attributes(source, key, candidate, positions,
                                        table.FindId(Guid(source.top_level[key])).Index)
                if is_instance(obj.Geometry):
                    written = candidate.Objects.AddInstanceObject(obj.Geometry, attrs)
                else:
                    written = candidate.Objects.Add(obj.Geometry, attrs)
                if written != Guid(key):
                    raise RuntimeError(f"写回未保留 ObjectId {key} -> {written}")

            occupied = {obj.Attributes.LayerIndex for obj in candidate.Objects}
            for key in sorted(deleted, key=lambda item: (-len(target.layer_lineage(item)), item)):
                layer = table.FindId(Guid(key))
                if layer.Index in occupied or any(child.ParentLayerId == layer.Id for child in table):
                    raise ValueError(f"图层仍被对象、块定义成员或子层引用 {key}")
                if not table.Delete(layer):
                    raise RuntimeError(f"删除图层失败 {key}")
            if not candidate.Write(output, 8):
                raise RuntimeError("File3dm 写入失败")

        with read_model(output) as candidate:
            if document_state(candidate) != head_state:
                raise RuntimeError("写回校验失败，主版本的文档属性或共享资源表发生变化")
            verify_scope(ledger_snapshot(candidate), source, target, managed)
    except Exception:
        if os.path.lexists(output):
            os.unlink(output)
        raise


def run_request(request):
    action = request["action"]
    if action == "containers":
        with read_model(request["snapshot"]) as model:
            return [{"container_id": key, "name": layer["name"], "path": layer["full_path"]}
                    for key, layer in Snapshot(model).layers.items()]
    if action == "inspect":
        with read_model(request["baseline"]) as base, read_model(request["work"]) as work:
            affected, blockers, global_changes = scan(base, work, check_write_support=True)
            return {"affected": affected, "blockers": blockers + global_changes}

    with read_model(request["work"]) as work, read_model(request["head"]) as head:
        if action == "compare_scope":
            with read_model(request["baseline"]) as baseline:
                return compare_scope(baseline, work, head, request["scope"])
        if action == "apply_scope":
            return apply_scope(work, head, request["scope"], request["head"], request["output"])
        key = request["container_id"]
        if action == "compare":
            with read_model(request["baseline"]) as baseline:
                base_impact, _, base_global = scan(baseline, head)
            work_impact, _, work_global = scan(work, head)
            base_changes = base_impact.get(key, []) + base_global
            work_changes = work_impact.get(key, []) + work_global
            return {"head_equals_base": not base_changes,
                    "head_equals_work": not work_changes,
                    "details": list(dict.fromkeys(base_changes + work_changes))}
        if action != "apply":
            raise ValueError(action)
        plugin_archives(work)
        head_state = document_state(head)
        source, target = Snapshot(work), Snapshot(head)
        plan = plan_restore(source, target, key, build_diff(source, target, key),
                            block_dependencies(source, target, key))
        if not plan["can_execute"]:
            raise ValueError("写回被阻断，" + "；".join(plan["blockers"]))
        verified = write_restore(source, target, key, plan, request["output"], request["head"])
        with read_model(request["output"]) as candidate:
            if document_state(candidate) != head_state:
                raise RuntimeError("写回校验失败，主版本的文档属性或共享资源表发生变化")
        return verified
