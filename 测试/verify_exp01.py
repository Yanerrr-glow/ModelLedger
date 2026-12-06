"""Run the CLI and verify the experiment in the active Rhino 8 document."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

from test_temp import managed_temp_dir


ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "数据" / "public" / "exp01_local_layer_restore"
SESSION_SOURCE = Path(__file__).with_name("rhino_exp01_session.py")
CLI = ROOT / "src" / "modelledger_rhino.py"
EXPECTED_HASHES = {
    "V1.3dm": "003424b391aaa3a1777163b1d04b553747699f4a7587f02052d59cef1b917989",
    "V2.3dm": "d47ca7dfe4e2d4cc0fd956774aa28298b884e7b94ac45026b2be78f3ab2b42c9",
    "V2_renamed.3dm": "436eb9d661d64768ac308a807c0cdfce3f86b7836e45ba6f9254bcb4d5ccf99a",
}

sys.path.insert(0, str(CLI.parent))
from modelledger_rhino import sha256
from rhino_host import run


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_session(port, request):
    return run(port, SESSION_SOURCE.read_text(encoding="utf-8"), request)


def measure_active(port, paths, evidence):
    request = {"action": "measure", "paths": [str(p) for p in paths],
               "result_path": str(evidence)}
    dispatch_error = None
    try:
        run_session(port, request)
    except RuntimeError as exc:
        if "10054" not in str(exc) and "closed connection" not in str(exc):
            raise
        dispatch_error = str(exc)
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline and not evidence.exists():
        time.sleep(0.2)
    require(evidence.exists(), f"Rhino 未写入活动文档证据 {dispatch_error or ''}")
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    require(payload["ok"], payload.get("error"))
    return payload["result"]


def verify(port, output):
    v1, v2, renamed = (SAMPLES / name for name in EXPECTED_HASHES)
    restored = output / "V2_restored_facade.3dm"
    renamed_restored = output / "V2_renamed_restored.3dm"
    reindexed = output / "V2_reindexed.3dm"
    reindexed_restored = output / "V2_reindexed_restored.3dm"
    crossed = output / "V2_cross_layer.3dm"
    blocked = output / "blocked.3dm"
    measured = output / "active_open.json"
    paths = (restored, renamed_restored, reindexed, reindexed_restored, crossed, blocked, measured,
             output / "V2_edits.3dm", output / "verification.json")
    require(not any(path.exists() for path in paths), f"复验输出已存在 {output}")
    output.mkdir(parents=True, exist_ok=True)
    commands = {}

    def cli(label, action, old, new, *options, expected=0):
        command = [sys.executable, "-B", str(CLI), "--port", str(port),
                   action, str(old), str(new), *map(str, options)]
        proc = subprocess.run(command, encoding="utf-8", capture_output=True, check=False)
        print(f"{label} [{proc.returncode}]", flush=True)
        require(proc.returncode == expected, f"{label}\n{proc.stderr}\n{proc.stdout}")
        result = json.loads(proc.stdout) if expected == 0 else proc.stderr.strip()
        commands[label] = {"command": command, "exit_code": proc.returncode, "result": result}
        return result

    def hashes():
        return {name: sha256(SAMPLES / name) for name in EXPECTED_HASHES}

    require(hashes() == EXPECTED_HASHES, "源样本 SHA-256 与初始记录不符")
    layers = cli("layers_v2", "layers", v1, v2)
    facade = next(layer for layer in layers["layers"] if layer["old"]["name"] == "立面")
    facade_id = facade["id"]
    require(len(layers["layers"]) == 2 and facade["matched_by_id"] and not facade["renamed"],
            "V1/V2 图层对应异常")
    entry_diff = cli("diff_entry", "diff", v1, v2, "--layer", "入口")
    require(entry_diff["counts"] == {"modified": 1, "unchanged": 1}, "入口差异异常")
    right = next(row for row in entry_diff["objects"] if row["status"] == "modified")
    require(right["changes"] == ["geometry"] and right["delta_new_minus_old"]["bbox_center"]
            == [1600, 0, 0], "入口替换未保持 ID 或位置变化量不符")
    facade_diff = cli("diff_facade", "diff", v1, v2, "--layer", "立面")
    require(facade_diff["counts"] == {"modified": 1, "unchanged": 2}, "立面差异异常")
    preview = cli("preview_v2", "restore", v1, v2, "--layer", facade_id, "--preview")
    require(preview["can_execute"] and preview["counts"] == {"replace": 1, "skip": 2}
            and not restored.exists(), "预览计划异常")
    cli("restore_v2", "restore", v1, v2, "--layer", "立面", "--output", restored)

    rename_layers = cli("layers_renamed", "layers", v1, renamed)
    renamed_layer = next(layer for layer in rename_layers["layers"] if layer["id"] == facade_id)
    require(renamed_layer["matched_by_id"] and renamed_layer["renamed"]
            and renamed_layer["full_path_changed"] and not renamed_layer["index_changed"],
            "改名层对应异常")
    rename_diff = cli("diff_renamed", "diff", v1, renamed, "--layer", "立面_改名测试")
    require(rename_diff["objects"] == facade_diff["objects"], "改名影响了对象差异")
    rename_plan = cli("preview_renamed", "restore", v1, renamed, "--layer", "立面", "--preview")
    require(rename_plan["can_execute"] and rename_plan["operations"] == preview["operations"],
            "改名影响了恢复计划")
    cli("restore_renamed", "restore", v1, renamed, "--layer", facade_id,
        "--output", renamed_restored)

    edits = run_session(port, {"action": "controls", "v2": str(v2), "directory": str(output)})
    controls_diff = cli("diff_reindexed", "diff", v1, reindexed, "--layer", facade_id)
    require(controls_diff["layer"]["index_changed"]
            and controls_diff["counts"] == {"added": 1, "deleted": 1, "modified": 2},
            "增删、属性变化或重排索引差异异常")
    observed = {row["object_id"]: row for row in controls_diff["objects"]}
    require(observed[edits["copy_id"]]["status"] == "added"
            and observed[edits["moved_layer_id"]]["changes"] == ["attributes"], "对照分类错误")
    copy_geometry = observed[edits["copy_id"]]["new"]
    original_geometry = observed[edits["copy_of"]]["new"]
    require(all(copy_geometry[field] == original_geometry[field]
                for field in ("name", "geometry_crc32", "bbox_min", "bbox_max")),
            "复制对照需要同名同几何")
    map_plan = cli("preview_reindexed", "restore", v1, reindexed, "--layer", facade_id, "--preview")
    require(map_plan["can_execute"] and map_plan["mapping"]["old_index"] == 1
            and map_plan["mapping"]["target_index"] == 0
            and map_plan["counts"] == {"add": 1, "delete": 1, "replace": 2}, "索引写回计划异常")
    cli("restore_reindexed", "restore", v1, reindexed, "--layer", facade_id,
        "--output", reindexed_restored)

    for name in ("立面", "入口"):
        diff = cli(f"diff_crossed_{name}", "diff", v1, crossed, "--layer", name)
        row = next(row for row in diff["objects"] if row["object_id"] == edits["moved_layer_id"])
        require(row["status"] == "moved_layer" and row["changes"] == ["attributes", "layer"]
                and row["old"]["layer_id"] != row["new"]["layer_id"], "跨层移动未识别")
    preview = cli("preview_crossed", "restore", v1, crossed, "--layer", facade_id, "--preview")
    require(not preview["can_execute"] and "跨图层" in str(preview["blockers"]), "跨层写回未阻断")
    error = cli("blocked_restore", "restore", v1, crossed, "--layer", facade_id,
                "--output", blocked, expected=1)
    require("跨图层" in error and not blocked.exists(), "跨层写回生成了输出")
    error = cli("refuse_source_output", "restore", v1, v2, "--layer", facade_id,
                "--output", v2, expected=1)
    require("尚不存在" in error, "没有拒绝覆盖源文件")

    active = measure_active(port, (v1, v2, restored, renamed, renamed_restored, reindexed_restored),
                            measured)
    verify_measurements(active, facade_id)
    require(hashes() == EXPECTED_HASHES, "验收后源文件发生变化")
    report = {"rhino": active["rhino"], "sources_sha256_before_after": hashes(),
              "controls": edits, "cli": commands, "active_open": active}
    (output / "verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Rhino active opens: {len(active['models'])}. Verified {len(commands)} CLI commands.")
    print(output / "verification.json")


def verify_measurements(active, facade_id):
    models = active["models"]
    require(active["rhino"].startswith("8.36.") and len(models) == 6, "Rhino 版本或重开数不符")
    require(len({m["document_serial"] for m in models.values()}) == 6, "文档未实际切换")
    base, target = models["V1"], models["V2"]
    names = {"Entry_Left_Jamb", "Entry_Right_Jamb", "Facade_Panel_A", "Facade_Panel_B",
             "Facade_Panel_C"}
    for name, model in models.items():
        require(model["units"] == "Millimeters" and model["layer_count"] == 2
                and model["object_count"] == 5 and model["objects"].keys() == names, name)
        require(model["entry_width_mm"] == (2400 if name == "V1" else 4000), f"{name} 入口净宽")
        for object_name, obj in model["objects"].items():
            require(obj["id"] == obj["attributes_id"] == base["objects"][object_name]["id"]
                    and obj["type"] == "Brep", f"{name} 对象身份 {object_name}")
    require(base["objects"]["Facade_Panel_B"]["bbox_center"] == [2300, 90, 4100]
            and target["objects"]["Facade_Panel_B"]["bbox_center"] == [2650, 90, 4700], "构件中心")
    require(models["V2_renamed"]["objects"] == target["objects"], "改名样本对象变化")
    for name in ("V2_restored_facade", "V2_renamed_restored", "V2_reindexed_restored"):
        model = models[name]
        for object_name in names:
            reference = base if object_name.startswith("Facade") else target
            require(model["objects"][object_name] == reference["objects"][object_name],
                    f"{name} 对象与预期不符 {object_name}")
        facade_layer = next(layer for layer in model["layers"] if layer["id"] == facade_id)
        require(facade_layer["name"] == ("立面_改名测试" if "renamed" in name else "立面"),
                f"{name} 目标图层名未保留")
        require(facade_layer["index"] == (0 if "reindexed" in name else 1), "重开后的索引不符")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10500)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    try:
        with managed_temp_dir("verify_exp01", keep=args.keep_temp, output_dir=args.out_dir, rhino_port=args.port) as output:
            verify(args.port, output)
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
