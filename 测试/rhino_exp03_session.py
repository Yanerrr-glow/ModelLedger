"""Active-document fixture, edits and reopens for the third Rhino experiment."""


def create_exp03(path):
    doc = Rhino.RhinoDoc.CreateHeadless(None)
    try:
        doc.ModelUnitSystem = Rhino.UnitSystem.Millimeters
        doc.ModelAbsoluteTolerance = 0.001
        entry = add_layer(doc, "入口", Color.SteelBlue)
        facade = add_layer(doc, "立面", Color.IndianRed)
        add_box(doc, entry, "Entry_Left_Jamb", box(-200, 0, -200, 0, 0, 3000))
        add_box(doc, entry, "Entry_Right_Jamb", box(2400, 2600, -200, 0, 0, 3000))
        add_box(doc, facade, "Facade_Panel_B", box(1800, 2800, 0, 180, 3600, 4600))
        shared = add_definition(doc, "Shared_Bracket", box(0, 200, 0, 200, 0, 200),
                                attributes(doc.Layers.CurrentLayerIndex, "Bracket_Body"))
        add_instance(doc, shared, entry, "Entry_Bracket_1", 500, 0, 2800)
        add_instance(doc, shared, facade, "Facade_Bracket_1", 2300, 0, 3900)
        write(doc, path)
    finally:
        doc.Dispose()


def move_panel(doc):
    panel = named_objects(doc)["Facade_Panel_B"]
    geometry = panel.DuplicateGeometry()
    require(geometry.Transform(Transform.Translation(350, 0, 600))
            and doc.Objects.Replace(panel.Id, geometry), "立面板平移失败")


def edit_exp03(path, change):
    doc = open_active(path)
    before = measure_exp03(doc)
    if change == "alice":
        widen_entry(doc)
    elif change in ("bob", "wrong_layer"):
        move_panel(doc)
        if change == "bob":
            instance_id = named_objects(doc)["Facade_Bracket_1"].Id
            require(doc.Objects.Transform(instance_id, Transform.Translation(200, 0, 300), True)
                    == instance_id, "立面实例平移失败或 GUID 发生变化")
    elif change == "move_layer":
        objects = named_objects(doc)
        panel = objects["Facade_Panel_B"]
        attrs = panel.Attributes.Duplicate()
        attrs.LayerIndex = objects["Entry_Left_Jamb"].Attributes.LayerIndex
        require(doc.Objects.ModifyAttributes(panel.Id, attrs, True), "跨层编辑失败")
    elif change == "shared_definition":
        change_definition(doc, "Shared_Bracket", 450, 200, 200)
    else:
        raise ValueError(change)
    options = FileWriteOptions()
    options.SuppressDialogBoxes = True
    options.UpdateDocumentPath = True
    doc.Views.Redraw()
    require(doc.WriteFile(str(path), options) and not doc.Modified
            and Path(doc.Path).resolve() == path.resolve(), f"工作副本保存失败 {path}")
    return {"edit": change, "before": before, "after": measure_exp03(doc)}


def measure_exp03(doc):
    result = measure_exp02(doc)
    for name, obj in named_objects(doc).items():
        if not obj.IsInstanceDefinitionGeometry:
            result["objects"][name]["geometry_crc32"] = obj.Geometry.DataCRC(0)
    return result


def document_geometry(doc):
    return {str(obj.Id): obj.DuplicateGeometry() for obj in doc.Objects if not obj.IsInstanceDefinitionGeometry}


def measure_snapshots(paths):
    models = {}
    final_geometry = {}
    for label, path in paths.items():
        doc = open_active(Path(path))
        models[label] = measure_exp03(doc)
        if label in ("A.v3", "B.v3"):
            final_geometry[label] = document_geometry(doc)
    first, second = (final_geometry[label] for label in ("A.v3", "B.v3"))
    require(first.keys() == second.keys(), "最终文件的对象 GUID 集合不同")
    equality = {}
    for key, geometry in first.items():
        other = second[key]
        if isinstance(geometry, InstanceReferenceGeometry):
            equality[key] = (isinstance(other, InstanceReferenceGeometry)
                             and geometry.ParentIdefId == other.ParentIdefId
                             and list(geometry.Xform.ToDoubleArray(True)) == list(other.Xform.ToDoubleArray(True)))
        else:
            equality[key] = GeometryBase.GeometryEquals(geometry, other)
    return {"models": models, "final_geometry_by_id": equality}


def run_request(request):
    result_path = Path(request["result_path"])

    def on_idle(sender, event):
        Rhino.RhinoApp.Idle -= on_idle
        try:
            action = request["action"]
            result = {"rhino": str(Rhino.RhinoApp.Version)}
            if action == "create":
                path = Path(request["path"])
                create_exp03(path)
                result["model"] = measure_exp03(open_active(path))
            elif action == "edit":
                result["edits"] = {label: edit_exp03(Path(path), change)
                                   for label, path, change in request["edits"]}
            elif action == "measure":
                result.update(measure_snapshots(request["paths"]))
            else:
                raise ValueError(action)
            payload = {"ok": True, "result": result}
        except Exception:
            payload = {"ok": False, "error": traceback.format_exc()}
        draft = result_path.with_suffix(".pending")
        draft.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        draft.rename(result_path)

    Rhino.RhinoApp.Idle += on_idle
    return {"scheduled": True}
