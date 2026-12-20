"""Real Rhino check for saved caches, shifted table positions and restoring grouped or shaded layers.

Run with Rhino 8 listening: python 测试/verify_rhino_links.py [--rhino-port 10500]
Only small files in a temporary folder are written. The open document is not touched.
"""
import argparse
from pathlib import Path
import sys

SOURCES = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCES))

from rhino_host import run
from rhino_layer_changes import compare_layer_indexes
from test_temp import managed_temp_dir


SOURCE = "\n".join((SOURCES / name).read_text(encoding="utf-8") for name in (
    "rhino_file3dm.py", "rhino_layer_fingerprint.py")) + '''
restore_request = run_request
''' + (SOURCES / "rhino_ledger_host.py").read_text(encoding="utf-8") + '''


def build(path, first=True, boxes=2, color=10, layer_color=30):
    """Layers T1 (optional) and T2, with a material, a T2-only group and a group shared with T3."""
    from Rhino.DocObjects import Group, Layer, Material
    from Rhino.Geometry import Box, Interval, Plane
    from System.Drawing import Color
    import uuid
    def ident(name):
        return Guid(str(uuid.uuid5(uuid.NAMESPACE_DNS, name)))
    model = File3dm()
    model.Settings.ModelUnitSystem = Rhino.UnitSystem.Meters
    def entry(table, item, name):
        item.Name, item.Id = name, ident(name)
        table.Add(item)
        return next(row.Index for row in table if row.Id == ident(name))
    names = (["T1"] if first else []) + ["T2", "T3"]
    for name in names:
        shade, skin, layer = Material(), Material(), Layer()
        shade.DiffuseColor = Color.FromArgb(color if name == "T2" else 1, 0, 0)
        skin.DiffuseColor = Color.FromArgb(layer_color if name == "T2" else 2, 0, 0)
        own = entry(model.AllMaterials, shade, "M" + name)
        layer.RenderMaterialIndex = entry(model.AllMaterials, skin, "L" + name)
        position = entry(model.AllLayers, layer, name)
        for number in range(boxes if name == "T2" else 1):
            attrs = ObjectAttributes()
            attrs.ObjectId, attrs.LayerIndex = ident(f"{name}-{number}"), position
            attrs.MaterialSource, attrs.MaterialIndex = ObjectMaterialSource.MaterialFromObject, own
            solid = Box(Plane.WorldXY, Interval(number * 2, number * 2 + 1), Interval(0, 1), Interval(0, 1)).ToBrep()
            model.Objects.Add(solid, attrs)
    return model, ident


def group(model, ident, made, members):
    model.AllGroups.Add(made)
    index = next(item.Index for item in model.AllGroups if item.Id == made.Id)
    for member in members:
        obj = model.Objects.FindId(ident(member))
        attrs, geometry = obj.Attributes.Duplicate(), obj.Geometry.Duplicate()
        attrs.AddToGroup(index)
        model.Objects.Delete(attrs.ObjectId)
        model.Objects.Add(geometry, attrs)


def run_request(request):
    if request["action"] == "build":
        # File3dm cannot create a Group directly. One document lends the same groups to every file.
        doc = Rhino.RhinoDoc.CreateHeadless(None)
        for name in ("spare", "own", "shared"):
            doc.Groups.Add(name)
        made = {item.Name: item for item in doc.Groups}
        for row in request["files"]:
            groups = row.pop("groups")
            move = row.pop("move", False)
            path = row.pop("path")
            model, ident = build(path, **row)
            for name, members in groups:
                group(model, ident, made[name], members)
            if move:
                obj = model.Objects.FindId(ident("T3-0"))
                geometry, attrs = obj.Geometry.Duplicate(), obj.Attributes.Duplicate()
                geometry.Translate(100, 0, 0)
                model.Objects.Delete(attrs.ObjectId)
                model.Objects.Add(geometry, attrs)
            if not model.Write(path, 8):
                raise RuntimeError(path)
            model.Dispose()
        doc.Dispose()
        return True
    if request["action"] == "inspect":
        with read_model(request["old"]) as work, read_model(request["new"]) as head:
            return " ".join(scan(head, work, check_write_support=True)[1])
    if request["action"] == "checkin":
        with read_model(request["old"]) as work, read_model(request["new"]) as head:
            scope = [str(layer.Id) for layer in work.AllLayers if layer.Name in request["layers"]]
            try:
                apply_scope(work, head, scope, request["new"], request["stage"])
            except ValueError as exc:
                return str(exc)
            return ""
    if request["action"] == "index":
        with read_model(request["path"]) as model:
            return layer_fingerprints(model)
    if request["action"] == "resave":
        with read_model(request["path"]) as model:
            for obj in model.Objects:
                obj.Geometry.GetBoundingBox(False)
            return model.Write(request["out"], 8)
    return restore_request(request)
'''


def verify(port, root):
    def path(name):
        return str(root / f"{name}.3dm")

    both, shared = ["T2-0", "T2-1"], ["T2-0", "T3-0"]
    full = [["spare", []], ["own", both], ["shared", ["T3-0"]]]
    files = [
        dict(path=path("source"), groups=full),
        # T1, its materials and the first group are gone, so every later position shifts.
        dict(path=path("shifted"), first=False, groups=full[1:]),
        dict(path=path("missing"), first=False, boxes=0, groups=[["shared", ["T3-0"]]]),
        dict(path=path("recolored"), first=False, boxes=1, color=99, groups=[["own", ["T2-0"]], ["shared", shared]]),
        dict(path=path("reskinned"), first=False, boxes=1, layer_color=99, groups=[["own", ["T2-0"]], ["shared", shared]]),
        dict(path=path("cross"), groups=[["shared", shared]]),
        dict(path=path("moved"), boxes=0, groups=[["shared", ["T3-0"]]], move=True),
        dict(path=path("stable"), boxes=0, groups=[["shared", ["T3-0"]]]),
        dict(path=path("regrouped"), boxes=0, groups=[["shared", []]]),
    ]
    assert run(port, SOURCE, dict(action="build", files=files), timeout=60)

    def changed(before, after):
        a, b = (run(port, SOURCE, dict(action="index", path=path(name)), timeout=30) for name in (before, after))
        return {(row["new"] or row["old"])["name"]: row["states"]
                for row in compare_layer_indexes(a, b)["layers"] if row["states"] != ["unchanged"]}

    def restore(target, stage=None):
        return run(port, SOURCE, dict(action="restore", old=path("source"), new=path(target), layer="T2",
                                      **({"stage": path(stage)} if stage else {})), timeout=30)

    assert changed("source", "shifted") == {"T1": ["deleted"]}, changed("source", "shifted")
    assert run(port, SOURCE, dict(action="resave", path=path("source"), out=path("resaved")), timeout=30)
    assert changed("source", "resaved") == {}

    result = restore("missing", "restored")
    assert result["can_execute"] and result["counts"] == {"add": 2}, result["blockers"]
    diff = run(port, SOURCE, dict(action="diff", old=path("source"), new=path("restored"), layer="T2"), timeout=30)
    assert diff["counts"] == {"unchanged": 2}, diff["counts"]
    assert changed("shifted", "restored") == {}, changed("shifted", "restored")

    for target, expected in (("recolored", "对象使用的材质"), ("reskinned", "的材质在两个版本中不同")):
        result = restore(target, "refused")
        assert not result["can_execute"] and any(expected in row for row in result["blockers"]), (target, result["blockers"])
        assert not Path(path("refused")).exists(), target

    for old, new in (("cross", "stable"), ("cross", "moved"), ("cross", "regrouped"), ("stable", "cross")):
        for action, layers in (("restore", ["T2"]), ("inspect", []), ("checkin", ["T2"]), ("checkin", ["T2", "T3"])):
            response = run(port, SOURCE, dict(action=action, old=path(old), new=path(new), layer="T2",
                                              layers=layers, stage=path("refused")), timeout=30)
            reason = " ".join(response["blockers"]) if action == "restore" else response
            assert all(word in reason for word in ("组 shared", "T2", "T3")), (old, new, action, reason)
            assert not Path(path("refused")).exists()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rhino-port", type=int, default=10500)
    arguments = parser.parse_args()
    with managed_temp_dir("rhino-links") as folder:
        verify(arguments.rhino_port, folder)
    print("PASS caches, shifted positions, same-layer groups, materials and 16 cross-layer refusals")
