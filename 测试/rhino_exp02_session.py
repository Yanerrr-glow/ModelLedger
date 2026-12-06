"""Rhino-side fixtures and measurements, loaded after rhino_exp01_session.py."""

from contextlib import contextmanager
import math

from Rhino.DocObjects import InstanceObject, Material
from Rhino.Geometry import GeometryBase, InstanceReferenceGeometry, Vector3d
from System import Array


SAMPLE_NAMES = ('V1', 'V2_instance_move', 'V2_shared_def_edit', 'V2_def_renamed')


def attributes(index, name):
    attrs = ObjectAttributes()
    attrs.LayerIndex = index
    attrs.Name = name
    return attrs


def add_layer(doc, name, color):
    layer = Layer()
    layer.Name = name
    layer.Color = color
    index = doc.Layers.Add(layer)
    require(index >= 0, f"创建图层失败 {name}")
    return index


def add_definition(doc, name, geometry, attrs):
    index = doc.InstanceDefinitions.Add(name, '', Point3d.Origin, geometry, attrs)
    require(index >= 0, f"创建定义失败 {name}")
    return doc.InstanceDefinitions[index]


def add_instance(doc, definition, layer, name, x, y, z):
    object_id = doc.Objects.AddInstanceObject(
        definition.Index, Transform.Translation(x, y, z), attributes(layer, name))
    require(object_id != System.Guid.Empty, f"插入实例失败 {name}")
    return object_id


def document_definitions(doc):
    return {item.Name: item for item in doc.InstanceDefinitions if not item.IsDeleted}


def widen_entry(doc):
    right = named_objects(doc)['Entry_Right_Jamb']
    require(doc.Objects.Replace(right.Id, box(4000, 4200, -200, 0, 0, 3000)), "修改入口净宽失败")


def change_definition(doc, name, x, y, z):
    definition = document_definitions(doc)[name]
    member = definition.GetObjects()[0]
    require(doc.InstanceDefinitions.ModifyGeometry(
        definition.Index, Array[GeometryBase]([box(0, x, 0, y, 0, z)]),
        Array[ObjectAttributes]([member.Attributes.Duplicate()])), f"修改定义几何失败 {name}")


def create_exp02(directory):
    v1, moved, edited, renamed = (directory / (name + '.3dm') for name in SAMPLE_NAMES)
    require(not any(path.exists() for path in (v1, moved, edited, renamed)), "请使用空样本目录")
    doc = Rhino.RhinoDoc.CreateHeadless(None)
    try:
        doc.ModelUnitSystem = Rhino.UnitSystem.Millimeters
        doc.ModelAbsoluteTolerance = 0.001
        entry = add_layer(doc, '入口', Color.SteelBlue)
        facade = add_layer(doc, '立面', Color.IndianRed)
        default = doc.Layers.CurrentLayerIndex
        add_box(doc, entry, 'Entry_Left_Jamb', box(-200, 0, -200, 0, 0, 3000))
        add_box(doc, entry, 'Entry_Right_Jamb', box(2400, 2600, -200, 0, 0, 3000))
        add_box(doc, facade, 'Facade_Panel', box(1800, 2800, 0, 180, 3600, 4600))
        shared = add_definition(doc, 'Shared_Bracket', box(0, 200, 0, 200, 0, 200),
                                attributes(default, 'Bracket_Body'))
        exclusive = add_definition(doc, 'Facade_Only_Fin', box(0, 120, 0, 80, 0, 500),
                                   attributes(entry, 'Fin_Body'))
        add_instance(doc, shared, entry, 'Entry_Bracket_1', 500, 0, 2800)
        add_instance(doc, shared, facade, 'Facade_Bracket_1', 2300, 0, 3900)
        add_instance(doc, exclusive, facade, 'Facade_Fin_1', 3100, 0, 3900)
        write(doc, v1)
    finally:
        doc.Dispose()

    doc = open_active(v1)
    widen_entry(doc)
    facade_id = named_objects(doc)['Facade_Bracket_1'].Id
    require(doc.Objects.Transform(facade_id, Transform.Translation(350, 0, 600), True)
            == facade_id, "实例平移改变了 GUID")
    save_active(doc, moved)

    doc = open_active(v1)
    widen_entry(doc)
    change_definition(doc, 'Shared_Bracket', 450, 200, 200)
    save_active(doc, edited)

    doc = open_active(moved)
    definition = document_definitions(doc)['Shared_Bracket']
    require(doc.InstanceDefinitions.Modify(definition.Index, 'Shared_Bracket_Renamed',
                                           definition.Description, True), "定义改名失败")
    save_active(doc, renamed)
    return {"rhino": str(Rhino.RhinoApp.Version), "samples": [str(p) for p in (v1, moved, edited, renamed)]}


def save_active(doc, path):
    doc.Views.Redraw()
    write(doc, path, update_active_path=True)
    require(not doc.Modified and Path(doc.Path).resolve() == path.resolve(), f"另存失败 {path}")


def xyz(point):
    return [point.X, point.Y, point.Z]


def model_bounds(geometry):
    bbox = geometry.GetBoundingBox(True)
    return {"bbox_min": xyz(bbox.Min), "bbox_max": xyz(bbox.Max), "bbox_center": xyz(bbox.Center),
            "bbox_size": xyz(bbox.Max - bbox.Min)}


def measure_exp02(doc):
    objects = {}
    for name, obj in named_objects(doc).items():
        if obj.IsInstanceDefinitionGeometry:
            continue
        attrs = obj.Attributes
        data = {"id": str(obj.Id), "attributes_id": str(attrs.ObjectId),
                "type": obj.GetType().Name, "geometry_type": obj.Geometry.GetType().Name,
                "layer_id": str(doc.Layers[attrs.LayerIndex].Id), "layer_index": attrs.LayerIndex,
                **model_bounds(obj.Geometry)}
        if isinstance(obj, InstanceObject):
            # InstanceReferenceGeometry's File3dm bounds need not be usable. Measure
            # the resolved definition members in instance world coordinates here.
            members = obj.InstanceDefinition.GetObjects()
            if not any(isinstance(member, InstanceObject) for member in members):
                bbox = BoundingBox.Empty
                for member in members:
                    bbox.Union(member.Geometry.GetBoundingBox(obj.InstanceXform))
                data.update(bbox_min=xyz(bbox.Min), bbox_max=xyz(bbox.Max),
                            bbox_center=xyz(bbox.Center), bbox_size=xyz(bbox.Max - bbox.Min))
            data.update(parent_idef_id=str(obj.Geometry.ParentIdefId),
                        definition_id=str(obj.InstanceDefinition.Id),
                        xform=list(obj.InstanceXform.ToDoubleArray(True)))
        objects[name] = data
    definitions = {}
    for name, definition in document_definitions(doc).items():
        definitions[name] = {
            "id": str(definition.Id), "index": definition.Index, "is_reference": definition.IsReference,
            "member_ids": [str(member_id) for member_id in definition.GetObjectIds()],
            "members": [{"id": str(obj.Id), "layer_index": obj.Attributes.LayerIndex,
                         "layer": doc.Layers[obj.Attributes.LayerIndex].Name,
                         "is_reference": obj.IsReference,
                         "is_definition_geometry": obj.IsInstanceDefinitionGeometry,
                         "is_solid": getattr(obj.Geometry, 'IsSolid', None),
                         **model_bounds(obj.Geometry)} for obj in definition.GetObjects()],
        }
    return {"document_serial": doc.RuntimeSerialNumber, "path": doc.Path,
            "units": str(doc.ModelUnitSystem), "objects": objects, "definitions": definitions,
            "entry_width_mm": (objects['Entry_Right_Jamb']['bbox_min'][0]
                               - objects['Entry_Left_Jamb']['bbox_max'][0])}


@contextmanager
def edit_copy(path):
    doc = Rhino.RhinoDoc.OpenHeadless(str(path))
    require(doc is not None, f"打开对照源失败 {path}")
    try:
        yield doc
    finally:
        doc.Dispose()


def inspect_file(path):
    model = File3dm.Read(str(path))
    require(model is not None, f"File3dm 读失败 {path}")
    try:
        layers = {layer.Index: layer.Name for layer in model.AllLayers}
        definitions = {
            item.Name: {"id": str(item.Id), "index": item.Index, "is_reference": item.IsReference,
                        "member_ids": [str(member) for member in item.GetObjectIds()]}
            for item in model.AllInstanceDefinitions
        }
        objects = {
            str(obj.Attributes.ObjectId): {
                "name": obj.Attributes.Name, "layer_index": obj.Attributes.LayerIndex,
                "layer": layers[obj.Attributes.LayerIndex], "is_reference": obj.IsReference,
                "is_definition_object": obj.Attributes.IsInstanceDefinitionObject,
                "geometry_type": obj.Geometry.GetType().Name,
                "parent_idef_id": (str(obj.Geometry.ParentIdefId)
                                   if isinstance(obj.Geometry, InstanceReferenceGeometry) else None),
            } for obj in model.Objects
        }
        return {"definitions": definitions, "objects": objects}
    finally:
        model.Dispose()


def reindex_definitions(source, target):
    original = File3dm.Read(str(source))
    rebuilt = File3dm()
    try:
        rebuilt.Settings.ModelUnitSystem = original.Settings.ModelUnitSystem
        rebuilt.Settings.ModelAbsoluteTolerance = original.Settings.ModelAbsoluteTolerance
        for layer in sorted(original.AllLayers, key=lambda item: -item.Index):
            rebuilt.AllLayers.Add(layer)
        index_by_id = {layer.Id: layer.Index for layer in rebuilt.AllLayers}
        target_indices = {layer.Index: index_by_id[layer.Id] for layer in original.AllLayers}
        for definition in sorted(original.AllInstanceDefinitions, key=lambda item: -item.Index):
            rebuilt.AllInstanceDefinitions.Add(definition)
        for obj in original.Objects:
            attrs = obj.Attributes.Duplicate()
            attrs.LayerIndex = target_indices[attrs.LayerIndex]
            require(rebuilt.Objects.Add(obj.Geometry, attrs) == attrs.ObjectId, "重排对照对象 GUID 变化")
        require(rebuilt.Write(str(target), 8), "写定义重排对照失败")
    finally:
        rebuilt.Dispose()
        original.Dispose()


def make_exp02_controls(source, directory):
    with edit_copy(source) as doc:
        change_definition(doc, 'Facade_Only_Fin', 250, 80, 500)
        write(doc, directory / 'V2_exclusive_def_edit.3dm')
    with edit_copy(source) as doc:
        shared = document_definitions(doc)['Shared_Bracket']
        facade = named_objects(doc)['Facade_Bracket_1'].Attributes.LayerIndex
        inner = InstanceReferenceGeometry(shared.Id, Transform.Identity)
        nested = add_definition(doc, 'Outer_Bracket', inner, attributes(facade, 'Nested_Bracket'))
        add_instance(doc, nested, facade, 'Facade_Outer_1', 2000, 0, 4500)
        write(doc, directory / 'V2_nested.3dm')
    with edit_copy(source) as doc:
        exclusive = document_definitions(doc)['Facade_Only_Fin']
        require(doc.InstanceDefinitions.Delete(exclusive.Index, True, True), "缺失定义对照删除失败")
        write(doc, directory / 'V2_missing_def.3dm')
    with edit_copy(source) as doc:
        definition = document_definitions(doc)['Facade_Only_Fin']
        member_layer = doc.Layers[definition.GetObjects()[0].Attributes.LayerIndex]
        material = Material()
        material.Name = 'Probe_Material'
        material.DiffuseColor = Color.Green
        material_index = doc.Materials.Add(material)
        require(material_index >= 0, "材质对照创建失败")
        modified = Layer()
        modified.CopyAttributesFrom(member_layer)
        modified.RenderMaterialIndex = material_index
        require(doc.Layers.Modify(modified, member_layer.Index, True), "块内部图层材质修改失败")
        write(doc, directory / 'V2_material.3dm')
    with edit_copy(source) as doc:
        panel = named_objects(doc)['Facade_Panel']
        geometry = panel.DuplicateGeometry()
        require(geometry.SetUserString('UnverifiedData', 'probe')
                and doc.Objects.Replace(panel.Id, geometry), "几何用户数据对照修改失败")
        write(doc, directory / 'V2_user_data.3dm')
    with edit_copy(source) as doc:
        objects = named_objects(doc)
        facade = objects['Facade_Bracket_1']
        facade_id, shared, facade_layer = facade.Id, facade.InstanceDefinition, facade.Attributes.LayerIndex
        fin_id = objects['Facade_Fin_1'].Id
        rotation = Transform.Rotation(math.pi / 2, Vector3d.ZAxis, Point3d(2650, 0, 4500))
        require(doc.Objects.Transform(facade_id, rotation, True) == facade_id, "实例旋转改变了 GUID")
        add_instance(doc, shared, facade_layer, 'Facade_Bracket_Extra', 4500, 0, 4500)
        require(doc.Objects.Delete(fin_id, True), "删除实例对照失败")
        write(doc, directory / 'V2_instance_edits.3dm')
        group_index = doc.Groups.Add('Unverified_Group')
        require(group_index >= 0 and doc.Groups.AddToGroup(group_index, facade_id), "组引用对照失败")
        write(doc, directory / 'V2_group.3dm')
    reindex_definitions(directory / 'V2_instance_edits.3dm', directory / 'V2_reindexed_defs.3dm')
    paths = [source, *(directory / f'{name}.3dm' for name in (
        'V2_exclusive_def_edit', 'V2_nested', 'V2_missing_def', 'V2_reindexed_defs', 'V2_group'))]
    return {path.stem: inspect_file(path) for path in paths}


def run_request(request):
    action = request['action']
    if action == 'controls':
        return make_exp02_controls(Path(request['source']), Path(request['directory']))
    result_path = Path(request['result_path'])

    def on_idle(sender, event):
        Rhino.RhinoApp.Idle -= on_idle
        try:
            if action == 'create':
                result = create_exp02(Path(request['directory']))
            elif action == 'measure':
                paths = [Path(item) for item in request['paths']]
                active = Rhino.RhinoDoc.ActiveDoc
                if active and active.Path and Path(active.Path).resolve() == paths[0].resolve():
                    paths[0], paths[1] = paths[1], paths[0]
                result = {"rhino": str(Rhino.RhinoApp.Version), "models": {
                    path.stem: measure_exp02(open_active(path)) for path in paths}}
            else:
                raise ValueError(action)
            payload = {"ok": True, "result": result}
        except Exception:
            payload = {"ok": False, "error": traceback.format_exc()}
        draft = result_path.with_suffix('.pending')
        draft.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        draft.rename(result_path)

    Rhino.RhinoApp.Idle += on_idle
    return {"scheduled": True}
