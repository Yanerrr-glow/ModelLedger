"""Verify offline script histories and read their output in Rhino's GH kernel."""

import argparse
import json
from pathlib import Path
import shutil
import sys
from xml.etree import ElementTree

from test_temp import managed_temp_dir
from verify_workspace import require, serve, sha256

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from rhino_host import run
from gh_archive import read_archive


RHINO_FIXTURE = r"""
from pathlib import Path
import clr
import Rhino

gh_dir = Path(Rhino.RhinoApp.GetPlugInObject("Grasshopper").GetType().Assembly.Location).parent
clr.AddReference(str(gh_dir / "GH_IO.dll"))
clr.AddReference(str(gh_dir / "Grasshopper.dll"))
from GH_IO.Serialization import GH_Archive
from GH_IO.Types import GH_Types, GH_Point2D, GH_Point3D, GH_Point4D, GH_Interval1D, GH_Interval2D, GH_Line, GH_BoundingBox, GH_Plane, GH_Version
from Grasshopper import Instances
from Grasshopper.Kernel import GH_Document
from Grasshopper.Kernel.Parameters import Param_Number
from Grasshopper.Kernel.Special import GH_BooleanToggle, GH_Group, GH_NumberSlider, GH_Panel, GH_ValueList, GH_ValueListItem
from System import Array, Byte, DateTime, Decimal, Double, Enum, Guid, Int64, Single
from System.Drawing import Color, Rectangle, Point, PointF, Size, SizeF, RectangleF, Bitmap


def add(doc, obj, x, y, nickname=None):
    obj.CreateAttributes()
    obj.Attributes.Pivot = PointF(x, y)
    if nickname is not None:
        obj.NickName = nickname
    assert doc.AddObject(obj, False)
    obj.Attributes.PerformLayout()
    return obj


def number(value):
    return Decimal.Parse(str(value), __import__("System").Globalization.CultureInfo.InvariantCulture)


def archive_types(archive):
    chunk = archive.CreateTopLevelNode("ModelLedgerOpaque")
    values = {
        "Boolean": True, "Byte": Byte(17), "Int32": -21, "Int64": Int64(195925961532),
        "Single": Single(1.25), "Double": Double(1.5), "Decimal": number("123456789012345678.012340"),
        "Date": DateTime(2026, 12, 4), "Guid": Guid("12345678-1234-abcd-9876-0123456789ab"),
        "String": "不透明插件数据\r\n<& 😀" + ("长" * 60),
        "ByteArray": Array[Byte]([0, 1, 2, 255]), "DoubleArray": Array[Double]([1.0, -2.5, 3.0]),
        "DrawingPoint": Point(2, 3), "DrawingPointF": PointF(1.5, 2.5),
        "DrawingSize": Size(2, 3), "DrawingSizeF": SizeF(1.5, 2.5),
        "DrawingRectangle": Rectangle(1, 2, 3, 4), "DrawingRectangleF": RectangleF(1.5, 2.5, 3.5, 4.5),
        "DrawingColor": Color.FromArgb(141, 31, 65, 193), "DrawingBitmap": Bitmap(2, 3),
        "Point2D": GH_Point2D(1, 2), "Point3D": GH_Point3D(1, 2, 3), "Point4D": GH_Point4D(1, 2, 3, 4),
        "Interval1D": GH_Interval1D(1, 2), "Interval2D": GH_Interval2D(1, 2, 3, 4),
        "Line": GH_Line(1, 2, 3, 4, 5, 6), "BoundingBox": GH_BoundingBox(1, 2, 3, 4, 5, 6),
        "Plane": GH_Plane(1, 2, 3, 4, 5, 6, 7, 8, 9), "Version": GH_Version(8, 36, 0),
    }
    for key, value in values.items():
        getattr(chunk, "Set" + key)(key, value)
    chunk.SetPath("Path", "C:/未使用", "示例.txt")


def write_versions(doc, folder, version):
    archive = GH_Archive()
    assert archive.AppendObject(doc, "Definition")
    archive_types(archive)
    for fmt in ("gh", "ghx"):
        assert archive.WriteToFile(str(folder / (version + "." + fmt)), True, False)


def component(name):
    proxy = next(p for p in Instances.ComponentServer.ObjectProxies
                 if p.Desc.Name == name and not p.Obsolete)
    return proxy.CreateInstance()


def generate(folder):
    doc = GH_Document()
    slider = add(doc, GH_NumberSlider(), 100, 90, "扭转角度")
    slider.Slider.Minimum, slider.Slider.Maximum = number(0), number(90)
    slider.Slider.DecimalPlaces = 2
    slider.SetSliderValue(number(45.25))
    default = add(doc, GH_NumberSlider(), 100, 140)
    toggle = add(doc, GH_BooleanToggle(), 100, 195, "雨棚")
    toggle.Value = True
    panel = add(doc, GH_Panel(), 100, 260, "层高")
    panel.UserText = "4.2\r\n3.9 <&"
    monitor = add(doc, GH_Panel(), 530, 90, "监视")
    picks = add(doc, GH_ValueList(), 120, 470, "方案")
    picks.ListItems.Clear()
    picks.ListItems.Add(GH_ValueListItem("方案甲", "1.25"))
    picks.ListItems.Add(GH_ValueListItem("方案乙", "2.50"))
    picks.ListItems[0].Selected = True
    addition = add(doc, component("Addition"), 370, 95)
    addition.Params.Input[0].AddSource(slider)
    addition.Params.Input[1].AddSource(default)
    monitor.AddSource(addition.Params.Output[0])
    group = GH_Group()
    add(doc, group, 0, 0, "入口控制")
    group.Colour = Color.FromArgb(115, 124, 165, 250)
    for obj in (slider, default, toggle, panel, monitor, picks, addition):
        group.AddObject(obj.InstanceGuid)
    write_versions(doc, folder, "v1")
    slider.SetSliderValue(number(18.5))
    slider.Slider.Maximum = number(30)
    toggle.Value = False
    panel.UserText = "5.1\n4.1"
    picks.ListItems[0].Selected = False
    picks.ListItems[1].Selected = True
    extra = add(doc, Param_Number(), 660, 200, "新增电池")
    extra.AddSource(addition.Params.Output[0])
    group.AddObject(extra.InstanceGuid)
    write_versions(doc, folder, "v2")
    default.SetSliderValue(number(0.63))
    write_versions(doc, folder, "dirty")
    doc.Dispose()
    return {key: str(obj.InstanceGuid) for key, obj in (
        ("slider", slider), ("default", default), ("toggle", toggle), ("panel", panel),
        ("monitor", monitor), ("picks", picks), ("extra", extra))}


def run_request(request):
    if "files" in request:
        return {name: read_graph(path) for name, path in request["files"].items()}
    result = generate(Path(request["folder"]))
    return {"version": str(Rhino.RhinoApp.Version), "guids": result,
            "types": {str(key): int(key) for key in Enum.GetValues(GH_Types)}}


def read_graph(path):
    archive = GH_Archive()
    assert archive.ReadFromFile(path), path
    doc = GH_Document()
    try:
        assert archive.ExtractObject(doc, "Definition"), path
        assert archive.MessageCount(False, True, True) == 0, [m.Message for m in archive.Messages]
        result = {"objects": {}, "parameters": {}, "wires": {}, "groups": {}, "read_errors": 0}
        for obj in doc.Objects:
            guid = str(obj.InstanceGuid)
            result["objects"][guid] = [obj.Name, obj.NickName, str(obj.ComponentGuid)]
            ports = list(obj.Params.Input) if hasattr(obj, "Params") else [obj]
            for port in ports:
                if getattr(port, "SourceCount", 0):
                    result["wires"][str(port.InstanceGuid)] = [str(src.InstanceGuid) for src in port.Sources]
            if isinstance(obj, GH_NumberSlider):
                result["parameters"][guid] = {"value": str(obj.CurrentValue),
                                              "min": str(obj.Slider.Minimum), "max": str(obj.Slider.Maximum)}
            elif isinstance(obj, GH_BooleanToggle):
                result["parameters"][guid] = obj.Value
            elif isinstance(obj, GH_Panel):
                result["parameters"][guid] = obj.UserText
            elif isinstance(obj, GH_ValueList):
                result["parameters"][guid] = [[item.Name, item.Expression] for item in obj.ListItems if item.Selected]
            elif isinstance(obj, GH_Group):
                result["groups"][guid] = [obj.NickName, sorted(str(value) for value in obj.ObjectIDs)]
        opaque = archive.GetRootNode.FindChunk("ModelLedgerOpaque")
        result["opaque"] = [opaque.GetString("String"), str(opaque.GetDecimal("Decimal")),
                            list(opaque.GetByteArray("ByteArray")), opaque.GetDrawingBitmap("DrawingBitmap").Height]
        return result
    finally:
        doc.Dispose()
"""


def svg(client, url):
    with client.opener.open(client.url + url, timeout=15) as response:
        require(response.headers["Content-Type"] == "image/svg+xml"
                and "sandbox" in response.headers["Content-Security-Policy"], dict(response.headers))
        data = response.read()
    root = ElementTree.fromstring(data)
    require(root.attrib["width"] == "720" and root.attrib["height"] == "420"
            and b"#1D4ED8" in data and "入口控制".encode() in data, data)


def parameters(summary):
    return {p["guid"]: p for p in summary["parameters"]}


def setup(client, folder):
    root = client.root
    require(not client.get("/api/health")["rhino_online"], "HTTP 验收必须使用离线 Rhino 端口 19999")
    project = client.mutate("init", name="GH 离线验收")["workspace"]
    require(list(project["zones"].values()) == ["模型", "脚本", "图片", "文本"]
            and [entry["name"] for entry in client.read("tree")["entries"]] == list(project["zones"].values()),
            project)
    # Reproduce a schema-2 workspace created before the scripts zone existed.
    legacy = folder / "旧工作空间"
    client.mutate("init", root=str(legacy), name="旧项目", create_zones=False)
    config = legacy / ".modelledger" / "project.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    del data["zones"]["scripts"]
    del data["scripts"]
    config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    require(client.mutate("open", root=str(legacy))["workspace"]["zones"]["scripts"] == "脚本", data)
    (legacy / "脚本").mkdir()
    shutil.copyfile(folder / "v1.gh", legacy / "脚本/旧项目可纳管.gh")
    legacy_client = type(client)(client.url, legacy)
    require(legacy_client.read("tree", path="脚本")["entries"][0]["script_info"]["trackable"],
            "旧项目未识别后来创建的分区")
    (root / "脚本/幕墙").mkdir()
    (root / "脚本/另一目录").mkdir()
    for name in ("备份.gh~", "备份.GHX~", "会话.GH.AUTOSAVE"):
        (root / "脚本/幕墙" / name).write_bytes(b"backup")
    require(client.read("tree", path="脚本/幕墙")["entries"] == [], "GH 杂文件未隐藏")
    shutil.copyfile(folder / "v1.gh", root / "模型/外部.gh")
    outside = client.read("script/detail", path="模型/外部.gh")
    require(not outside["trackable"] and outside["working_summary"]["param_count"] == 6, outside)
    client.mutate("script/track", path="模型/外部.gh", expected=400)
    for path in ("脚本/../模型/外部.gh", ".modelledger/scripts/123.gh", "脚本\\幕墙\\x.gh"):
        client.read("script/detail", path=path, expected=400)


def exercise_format(client, folder, fmt, guids):
    root = client.root
    rel = f"脚本/幕墙/围护.{fmt}"
    working = root / rel
    v1, v2, dirty = (folder / f"{label}.{fmt}" for label in ("v1", "v2", "dirty"))
    shutil.copyfile(v1, working)

    def post(action, **params):
        return client.mutate(f"script/{action}", path=rel, **params)

    def detail():
        return client.read("script/detail", path=rel)

    initial = detail()
    require(initial["trackable"] and not initial["tracked"] and initial["format"] == fmt, initial)
    svg(client, initial["working_summary"]["preview_url"])
    track = post("track", owner="fixture-author", message="初始方案", request_id="init")
    script_id = track["script_id"]
    repo = root / ".modelledger" / "scripts" / script_id
    version = track["detail"]["status"]["versions"][0]
    require(version["sha256"] == sha256(v1) == sha256(repo / "snapshots" / f"v1.{fmt}")
            and (repo / "state.json").is_file() and (repo / "meta/v1.json").is_file(), version)
    require(post("track", owner="fixture-author", message="初始方案", request_id="init")["script_id"] == script_id, script_id)
    post("track", expected=409)
    svg(client, version["preview_url"])
    client.read("script/preview", script_id=script_id, version="v1", token="wrong", expected=404)
    client.read("script/preview", script_id="../", version="v1", token=version["sha256"], expected=404)
    p = parameters(version["meta"])
    require(p[guids["slider"]]["is_named"] and not p[guids["default"]]["is_named"]
            and p[guids["panel"]]["meta"]["is_input"] and p[guids["panel"]]["can_restore_value"]
            and not p[guids["monitor"]]["meta"]["is_input"] and not p[guids["monitor"]]["can_restore_value"]
            and p[guids["picks"]]["value"] == [{"name": "方案甲", "expression": "1.25"}]
            and p[guids["panel"]]["value"] == "4.2\r\n3.9 <&"
            and p[guids["slider"]]["group_names"] == ["入口控制"], p)

    shutil.copyfile(v2, working)
    tree = client.read("tree", path="脚本/幕墙")
    row = next(row for row in tree["entries"] if row["rel_path"] == rel)
    require(row["kind"] == "script" and row["script_info"]["dirty"] and tree["workspace"]["dirty_script_count"] == 1,
            tree)
    require(parameters(detail()["working_summary"])[guids["slider"]]["value"] == 18.5, detail())
    record = post("record", message="v2 扭转角与电池", request_id="record")
    require(record["version"]["version_id"] == "v2" and record["version"]["parent_id"] == "v1"
            and record["version"]["sha256"] == sha256(v2), record)
    require(post("record", message="v2 扭转角与电池", request_id="record")["version"] == record["version"], record)
    post("record", message="改用相同编号", request_id="record", expected=409)
    post("record", request_id="duplicate", expected=409)
    diff = post("diff", old="v1", new="v2")
    slider = parameters(diff)[guids["slider"]]
    require(diff["param_summary"]["modified"] == 4 and slider["delta_number"] == -26.75
            and slider["range_changed"] and diff["groups"][0]["objects"]["added"] == [guids["extra"]]
            and diff["groups"][0]["wire_added"] == 1 and diff["components"]["wire_added"] == 1, diff)

    query = {"old": "v1", "new": "working", "mode": "params"}
    preview = post("restore/preview", **query)
    require(preview["can_execute"] and preview["summary"]["changed_param_count"] == 4
            and any("45.25" in warning and "上限" in warning for warning in preview["warnings"])
            and any(row["guid"] == guids["monitor"] for row in preview["skipped_params"]), preview)
    only = post("restore/stage", **query, param_guids=[guids["toggle"]])["restore"]
    candidate = Path(only["staged_path"])
    require(candidate.is_file() and only["summary"]["changed_param_count"] == 1, only)
    post("restore/discard", restore_id=only["restore_id"])
    require(not candidate.exists() and not detail()["pending_restores"], only)
    post("restore/stage", **query, param_guids=[guids["monitor"]], expected=409)

    visible_before = {path.name for path in working.parent.iterdir()}
    staged = post("restore/stage", **query)["restore"]
    staged_path = Path(staged["staged_path"])
    require(staged_path.parent == repo / "staged" and sha256(working) == sha256(v2)
            and visible_before == {path.name for path in working.parent.iterdir()}, staged)
    shutil.copyfile(dirty, working)
    applied = post("restore/apply", restore_id=staged["restore_id"], owner="fixture-author")
    require(applied["applied"] and applied["backup_version"]["version_id"] == "v3"
            and applied["backup_version"]["message"] == "自动备份：应用脚本恢复前"
            and applied["backup_version"]["sha256"] == sha256(dirty)
            and applied["new_version"]["version_id"] == "v4"
            and applied["new_version"]["sha256"] == sha256(working) == staged["sha256"]
            and not staged_path.exists() and not applied["detail"]["pending_restores"]
            and not applied["detail"]["status"]["working_file_dirty"], applied)
    restored = folder / f"params-restored.{fmt}"
    shutil.copyfile(working, restored)
    target_archive, restored_archive = map(read_archive, (v2, restored))
    require(target_archive.serialize() == v2.read_bytes(), "未修改的档案必须可逐字节回写")
    opaque = lambda archive: archive.root.child("ModelLedgerOpaque").items
    original_items, restored_items = opaque(target_archive), opaque(restored_archive)
    for key, value in original_items.items():
        result = restored_items[key]
        require(target_archive.payload[value.start:value.end] ==
                restored_archive.payload[result.start:result.end], f"插件块字段被改写 {key}")

    query = {"old": "v1", "new": "v4", "mode": "full"}
    require(post("restore/preview", **query)["can_execute"], query)
    full = post("restore/stage", **query)["restore"]
    rollback = post("restore/apply", restore_id=full["restore_id"])
    require(rollback["new_version"]["version_id"] == "v5" and rollback["backup_version"] is None
            and sha256(working) == sha256(v1), rollback)
    moved = f"脚本/另一目录/临时改名.{fmt}"
    working.rename(root / moved)
    wrong = client.read("script/detail", path=moved)
    require(not wrong["rename_candidates"], wrong)
    client.mutate("script/relink", script_id=script_id, new_path=moved, expected=400)
    renamed = f"脚本/幕墙/围护_深化.{fmt.upper()}"
    (root / moved).rename(root / renamed)
    tree = client.read("tree", path="脚本/幕墙")
    require(any(item["script_id"] == script_id for item in tree["missing_scripts"]), tree)
    candidates = client.read("script/detail", path=renamed)["rename_candidates"]
    require(candidates[0]["script_id"] == script_id and candidates[0]["confidence"] == "exact", candidates)
    latest = client.mutate("script/relink", script_id=script_id, new_path=renamed)
    require(latest["script_id"] == script_id and latest["detail"]["status"]["head"] == "v5", latest)
    require(not client.read("tree", path="脚本/幕墙")["missing_scripts"], "接续后仍有缺失脚本")
    post("open", expected=404)
    require(client.mutate("script/open", path=renamed, expected=503)["code"] == "RHINO_OFFLINE", renamed)
    print(f"[PASS] {fmt} 离线纳管、SVG、幂等、对比、参数与整版恢复、改名接续", flush=True)
    return renamed, script_id, restored


def milestones(client, cases, folder):
    for rel, _, restored in cases:
        shutil.copyfile(folder / f"v2{restored.suffix}", client.root / rel)
    result = client.mutate("milestones/create", name="脚本封存", zones=["脚本"], owner="fixture-author")
    records = result["milestone"]["scripts"]
    require(result["milestone"]["script_count"] == len(cases)
            and result["workspace"]["tracked_script_count"] == len(cases)
            and result["workspace"]["dirty_script_count"] == 0, result)
    for rel, script_id, _ in cases:
        archived = f"脚本封存/{rel}"
        detail = client.read("script/detail", path=archived)
        row = records[rel]
        require(row["script_id"] == script_id and row["version_id"] == "v6" and not row["dirty_at_archive"]
                and row["sha256"] == sha256(client.root / archived)
                and detail["in_milestone"] and not detail["trackable"] and detail["archived_version_id"] == "v6"
                and detail["archived_meta"]["sha256"] == row["sha256"]
                and detail["working_summary"]["wire_count"] == 4, detail)
        svg(client, detail["archived_preview_url"])
        for action in ("track", "record", "restore/stage"):
            client.mutate(f"script/{action}", path=archived, old="v1", new="working", mode="params", expected=409)
        require(client.mutate("script/open", path=archived, expected=503)["code"] == "RHINO_OFFLINE", archived)
    client.mutate("init", root=str(client.root / "脚本封存"), name="不能写入归档", expected=409)
    rel = cases[0][0]
    shutil.copyfile(folder / "v1.gh", client.root / rel)
    manual = client.mutate("milestones/create", name="磁盘现状", zones=["脚本"], auto_record_dirty=False)["milestone"]
    detail = client.read("script/detail", path=f"磁盘现状/{rel}")
    require(manual["scripts"][rel]["dirty_at_archive"] and detail["archived_meta"]["wire_count"] == 3
            and detail["archived_meta"]["sha256"] == sha256(folder / "v1.gh"), detail)
    svg(client, detail["archived_preview_url"])
    print("[PASS] 离线阶段归档、自动提交、脏归档精确预览与只读保护", flush=True)


def verify_kernel(port, folder, cases, guids):
    paths = {f"{fmt}-{name}": str(folder / f"{name}.{fmt}")
             for fmt in ("gh", "ghx") for name in ("v1", "v2")}
    paths.update({f"{restored.suffix[1:]}-restored": str(restored) for _, _, restored in cases})
    results = run(port, RHINO_FIXTURE, {"files": paths})
    for fmt in ("gh", "ghx"):
        v1, v2, restored = (results[f"{fmt}-{name}"] for name in ("v1", "v2", "restored"))
        require(restored["read_errors"] == 0 and restored["objects"] == v2["objects"]
                and restored["groups"] == v2["groups"] and restored["wires"] == v2["wires"]
                and guids["extra"] in restored["wires"] and guids["extra"] not in v1["objects"]
                and restored["opaque"] == v2["opaque"], restored)
        p = restored["parameters"]
        require(p[guids["slider"]] == {"value": "45.25", "min": "0", "max": "45.25"}
                and all(p[guids[k]] == v1["parameters"][guids[k]] for k in ("toggle", "panel", "picks"))
                and all(p[guids[k]] == v2["parameters"][guids[k]] for k in ("default", "monitor")), p)
        print(f"[PASS] Rhino GH_Archive + GH_Document 回读 {fmt}，零警告或错误，"
              f"{len(restored['objects'])} 个对象（含 Group），保留 {sum(map(len, restored['wires'].values()))} 条连线",
              flush=True)
    (folder / "rhino-readback.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10500)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    with managed_temp_dir("verify_gh", keep=args.keep_temp) as folder:
        verify(args.port, folder)


def verify(port, folder):
    print(folder, flush=True)
    result = run(port, RHINO_FIXTURE, {"folder": str(folder)})
    require(result["version"].startswith("8.36.") and len(result["types"]) == 30, result)
    print(f"[PASS] Rhino {result['version']} 在内存内生成 GH_IO 二进制和 XML 样本", flush=True)
    with serve(folder, "offline", 19999, folder / "项目") as client:
        setup(client, folder)
        print("[PASS] 离线四分区、新旧项目兼容、文件识别与路径边界", flush=True)
        cases = [exercise_format(client, folder, fmt, result["guids"]) for fmt in ("gh", "ghx")]
        milestones(client, cases, folder)
    verify_kernel(port, folder, cases, result["guids"])


if __name__ == "__main__":
    main()
