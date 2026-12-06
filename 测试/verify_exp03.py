"""Verify interleaved native checkins in a live Rhino 8.36 session."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from test_temp import managed_temp_dir

from verify_exp01 import ROOT, require, run, sha256
from ledger_core import Ledger, LedgerError
from rhino_adapter import RhinoAdapter
from verify_exp03_core import verify_core


SAMPLES = ROOT / "数据" / "public" / "exp03_interleaved_checkin"
SOURCE = SAMPLES / "V1.3dm"
CLI = ROOT / "src" / "modelledger_cli.py"
SESSION = "\n".join(Path(__file__).with_name(f"rhino_exp0{i}_session.py").read_text(encoding="utf-8")
                    for i in (1, 2, 3))


def dump(path, result):
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def record_hashes(status):
    hashes = {}
    for record in status["versions"]:
        actual = sha256(Path(record["snapshot"]))
        require(actual == record["sha256"], f'历史快照哈希不符 {record["snapshot"]}')
        hashes[record["version_id"]] = actual
    return hashes


class Experiment:
    def __init__(self, port, output):
        self.port = port
        self.output = output
        self.commands = {}

    def cli(self, label, repo, *options, expected=0):
        command = [sys.executable, "-B", str(CLI), "--repo", str(repo),
                   "--port", str(self.port), *map(str, options)]
        proc = subprocess.run(command, encoding="utf-8", capture_output=True, check=False)
        print(f"{label} [{proc.returncode}]", flush=True)
        self.commands[label] = {"command": command, "exit_code": proc.returncode,
                                "stdout": proc.stdout, "stderr": proc.stderr}
        require(proc.returncode == expected, f"{label}\n{proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if expected == 0 else proc.stderr.strip()

    def session(self, label, action, **args):
        path = self.output / f"{label}.json"
        try:
            run(self.port, SESSION, {"action": action, "result_path": str(path), **args})
        except RuntimeError as exc:
            if "10054" not in str(exc) and "closed connection" not in str(exc):
                raise
        deadline = time.monotonic() + 35
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        require(path.exists(), f"Rhino 未写入会话证据 {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        require(payload["ok"], payload.get("error"))
        result = payload["result"]
        require(result["rhino"].startswith("8.36."), f'需要 Rhino 8.36，当前 {result["rhino"]}')
        print(f'{label} [Rhino {result["rhino"]}]', flush=True)
        return result

    def checkout(self, label, repo, owner, layer):
        return self.cli(label, repo, "checkout", layer, "--owner", owner)

    def checkin(self, label, repo, row, request_id, expected=0):
        return self.cli(label, repo, "checkin", row["checkout_id"], "--owner", row["owner"],
                        "--request-id", request_id, "--message", request_id, expected=expected)

    def assign_pair(self, label, repo):
        self.cli(f"{label}.init", repo, "init", SOURCE)
        alice = self.checkout(f"{label}.checkout-alice", repo, "Alice", "入口")
        bob = self.checkout(f"{label}.checkout-bob", repo, "Bob", "立面")
        status = self.cli(f"{label}.status-checked-out", repo, "status")
        require(status["head"] == "v1" and status["checkouts"] == [alice, bob], "签出状态或路径不符")
        require(alice["work_copy"] != bob["work_copy"] and alice["container_id"] != bob["container_id"],
                "签出未分配独立副本或容器")
        for row in (alice, bob):
            require(row["baseline"] == "v1" and sha256(Path(row["work_copy"])) == sha256(SOURCE),
                    f"未签出完整同基线模型 {row}")
        return alice, bob


def require_commit(result, version, parent, owner):
    record = result["version"]
    require(not result["replayed"] and (record["version_id"], record["parent_id"], record["committer"])
            == (version, parent, owner), f"提交记录异常 {result}")


def interleave(exp, label, order):
    repo = exp.output / label
    alice, bob = exp.assign_pair(label, repo)
    if label == "A":
        error = exp.cli("A.duplicate-lock", repo, "checkout", "入口", "--owner", "Bob", expected=1)
        require(all(term in error for term in ("入口", alice["container_id"], "Alice", "v1")), error)
    exp.session(f"{label}.rhino-edits", "edit", edits=[
        ("Alice", alice["work_copy"], "alice"), ("Bob", bob["work_copy"], "bob")])
    editors = {"Alice": alice, "Bob": bob}
    requests = {"Alice": "req-alice-1", "Bob": "req-bob-1"}
    first, second = order
    v2 = exp.checkin(f"{label}.first", repo, editors[first], requests[first])
    require_commit(v2, "v2", "v1", first)
    mid = exp.cli(f"{label}.status-v2", repo, "status")
    history = record_hashes(mid)
    require(mid["head"] == "v2" and mid["checkouts"] == [editors[second]], "首签未保留另一位的 v1 签出")
    if label == "A":
        again = exp.checkin("A.replay", repo, alice, requests["Alice"])
        require(again == {"version": v2["version"], "replayed": True}, "幂等返回内容异常")
        require(exp.cli("A.status-after-replay", repo, "status") == mid, "重复请求改变仓库")
        error = exp.checkin("A.request-reused", repo, bob, requests["Alice"], expected=1)
        require("request_id 已用于其他提交" in error, error)
    v3 = exp.checkin(f"{label}.second", repo, editors[second], requests[second])
    require_commit(v3, "v3", "v2", second)
    final = exp.cli(f"{label}.status-v3", repo, "status")
    require(final["head"] == "v3" and not final["checkouts"], "第二次签入未推进或未解锁")
    require({key: value for key, value in record_hashes(final).items() if key != "v3"} == history,
            "交错签入改写了历史")
    return {f'{label}.{row["version_id"]}': row["snapshot"] for row in final["versions"]}


def blocked_edit(exp, repo, label, owner, layer, edit, terms):
    row = exp.checkout(f"C.{label}-checkout", repo, owner, layer)
    edited = exp.session(f"C.{label}-rhino", "edit", edits=[(label, row["work_copy"], edit)])
    before = exp.cli(f"C.{label}-before", repo, "status")
    history = record_hashes(before)
    work = Path(row["work_copy"])
    work_hash = sha256(work)
    error = exp.checkin(f"C.{label}-blocked", repo, row, f"req-{label}", expected=1)
    require(all(term in error for term in terms), error)
    after = exp.cli(f"C.{label}-after", repo, "status")
    require(after == before and record_hashes(after) == history and sha256(work) == work_hash,
            f"{label} 失败后 HEAD、历史、签出或工作副本变化")
    exp.cli(f"C.{label}-release", repo, "release", row["checkout_id"], "--owner", owner)
    require(sha256(work) == work_hash, f"{label} 撤销误删工作副本")
    return row, edited["edits"][label]


def verify_guards(exp):
    repo = exp.output / "C-guards"
    exp.cli("C.init", repo, "init", SOURCE)
    released, wrong_layer = blocked_edit(exp, repo, "wrong-layer", "Alice", "入口", "wrong_layer",
                                        ("未签出的容器", "立面", "Facade_Panel_B"))
    acquired = exp.checkout("C.bob-acquires-released-entry", repo, "Bob", "入口")
    after = exp.cli("C.status-after-release", repo, "status")
    require(acquired["container_id"] == released["container_id"] and after["checkouts"] == [acquired]
            and acquired["baseline"] == "v1", "撤销后 Bob 未取得同入口容器")
    exp.cli("C.bob-releases-entry", repo, "release", acquired["checkout_id"], "--owner", "Bob")
    _, moved = blocked_edit(exp, repo, "move-layer", "Alice", "入口", "move_layer",
                            ("未签出的容器", "跨图层移动", "入口", "立面", "Facade_Panel_B"))
    _, shared = blocked_edit(exp, repo, "shared-definition", "Bob", "立面", "shared_definition",
                             ("未签出的容器", "共用块定义", "Shared_Bracket", "入口", "Entry_Bracket_1"))
    require(wrong_layer["after"]["objects"]["Facade_Panel_B"]["bbox_min"] == [2150, 0, 4200]
            and moved["before"]["objects"]["Facade_Panel_B"]["id"] == moved["after"]["objects"]["Facade_Panel_B"]["id"]
            and moved["after"]["objects"]["Facade_Panel_B"]["layer_id"]
            == moved["before"]["objects"]["Entry_Left_Jamb"]["layer_id"], "越界编辑样本未实际生效")
    member_sizes = [shared[side]["definitions"]["Shared_Bracket"]["members"][0]["bbox_size"][0]
                    for side in ("before", "after")]
    require(member_sizes == [200, 450], f"共用定义样本未实际生效 {member_sizes}")


def verify_faults(exp):
    repo = exp.output / "C-race"
    alice, bob = exp.assign_pair("C.race", repo)
    exp.session("C.race-rhino-edits", "edit", edits=[
        ("Alice", alice["work_copy"], "alice"), ("Bob", bob["work_copy"], "bob")])
    before = exp.cli("C.race-v1", repo, "status")
    history = record_hashes(before)
    hashes = {row["owner"]: sha256(Path(row["work_copy"])) for row in (alice, bob)}
    ledger = Ledger(repo, RhinoAdapter(exp.port))
    fault_evidence = {}

    def fail_state_replace(source, destination):
        require(destination == ledger.state_path, "注入点不是仓库状态发布")
        raise OSError("注入故障：状态文件原子替换前失败")

    bob_req = "req-bob-race"
    try:
        with patch("ledger_core.os.replace", side_effect=fail_state_replace):
            ledger.checkin("Bob", bob["checkout_id"], bob_req, bob_req)
    except OSError as exc:
        require("注入故障" in str(exc), str(exc))
        fault_evidence["publish_error"] = str(exc)
    else:
        raise RuntimeError("模拟发布失败未生效")
    after = exp.cli("C.after-publish-failure", repo, "status")
    require(after == before and record_hashes(after) == history
            and {row["owner"]: sha256(Path(row["work_copy"])) for row in (alice, bob)} == hashes
            and len(list((repo / "snapshots").iterdir())) == 1, "发布失败破坏了仓库或工作副本")

    class RaceAdapter(RhinoAdapter):
        def apply(self, work, head, container_id, output):
            super().apply(work, head, container_id, output)
            fault_evidence["discarded_alice_candidate_sha256"] = sha256(output)
            winner = exp.checkin("C.bob-retry-wins-race", repo, bob, bob_req)
            require_commit(winner, "v2", "v1", "Bob")
            fault_evidence["winner"] = winner

    alice_req = "req-alice-race"
    try:
        Ledger(repo, RaceAdapter(exp.port)).checkin("Alice", alice["checkout_id"], alice_req, alice_req)
    except LedgerError as exc:
        require("预期 v1，实际 v2" in str(exc), str(exc))
        fault_evidence["race_error"] = str(exc)
    else:
        raise RuntimeError("旧候选未被 HEAD 条件推进拦截")
    after_race = exp.cli("C.after-real-head-race", repo, "status")
    racing_history = record_hashes(after_race)
    require(after_race["head"] == "v2" and after_race["checkouts"] == [alice]
            and racing_history["v1"] == history["v1"]
            and racing_history["v2"] == fault_evidence["winner"]["version"]["sha256"]
            and sha256(Path(alice["work_copy"])) == hashes["Alice"], "抢跑后丢失历史、锁或工作副本")
    require_commit(exp.checkin("C.alice-rechecks-and-retries", repo, alice, alice_req), "v3", "v2", "Alice")
    final = exp.cli("C.race-v3", repo, "status")
    require(final["head"] == "v3" and not final["checkouts"]
            and {key: digest for key, digest in record_hashes(final).items() if key != "v3"} == racing_history,
            "重试后历史变化或未释放锁")
    dump(exp.output / "faults.json", {**fault_evidence, "initial_sha256": history,
                                     "after_race_sha256": racing_history, "work_sha256": hashes})
    return {f'C.{row["version_id"]}': row["snapshot"] for row in final["versions"]}


def verify_models(payload):
    models = payload["models"]
    require(len({model["document_serial"] for model in models.values()}) == len(models), "未逐份实际重开")
    base = models["A.v1"]
    require(set(base["objects"]) == {"Entry_Left_Jamb", "Entry_Right_Jamb", "Entry_Bracket_1",
                                    "Facade_Panel_B", "Facade_Bracket_1"}, "V1 对象集合不符")
    shared = base["definitions"]["Shared_Bracket"]
    expected = {
        "A.v1": (2400, False), "A.v2": (4000, False), "A.v3": (4000, True),
        "B.v1": (2400, False), "B.v2": (2400, True), "B.v3": (4000, True),
        "C.v1": (2400, False), "C.v2": (2400, True), "C.v3": (4000, True),
    }
    for label, model in models.items():
        width, moved = expected[label]
        objects = model["objects"]
        require(model["units"] == "Millimeters" and model["entry_width_mm"] == width
                and objects.keys() == base["objects"].keys() and model["definitions"] == base["definitions"],
                f"{label} 单位、宽度、对象或块定义异常")
        for name, row in objects.items():
            reference = base["objects"][name]
            require(row["id"] == row["attributes_id"] == reference["id"]
                    and row["type"] == reference["type"] and row["layer_id"] == reference["layer_id"]
                    and row["layer_index"] == reference["layer_index"], f"{label} {name} 身份或类型变化")
        require(objects["Entry_Left_Jamb"] == base["objects"]["Entry_Left_Jamb"]
                and objects["Entry_Bracket_1"] == base["objects"]["Entry_Bracket_1"], f"{label} 入口基准对象变化")
        for name in ("Entry_Bracket_1", "Facade_Bracket_1"):
            obj = objects[name]
            require(obj["type"] == "InstanceObject" and obj["definition_id"] == obj["parent_idef_id"] == shared["id"]
                    and obj["bbox_size"] == [200, 200, 200], f"{label} {name} 块引用异常")
        for name, start, delta in (
                ("Facade_Panel_B", [1800, 0, 3600], [350, 0, 600]),
                ("Facade_Bracket_1", [2300, 0, 3900], [200, 0, 300])):
            obj, reference = objects[name], base["objects"][name]
            require(obj["bbox_min"] == [value + shift * moved for value, shift in zip(start, delta)]
                    and obj["bbox_size"] == reference["bbox_size"], f"{label} {name} 位置或尺寸异常")
            if "xform" in obj:
                shift = dict(zip((3, 7, 11), delta))
                require(obj["xform"] == [value + shift.get(i, 0) * moved for i, value in enumerate(reference["xform"])],
                        f"{label} {name} 实例变换异常")
    require(models["A.v3"]["objects"] == models["B.v3"]["objects"] == models["C.v3"]["objects"]
            and len(payload["final_geometry_by_id"]) == 5 and all(payload["final_geometry_by_id"].values()),
            "两种顺序或重试结果存在对象级差异")
    require(base["objects"]["Entry_Bracket_1"]["bbox_min"] == [500, 0, 2800], "入口块定位异常")


def verify(port, output):
    output.mkdir(parents=True, exist_ok=True)
    require(not any(output.iterdir()), f"复验目录必须为空 {output}")
    digest = (SAMPLES / "V1.sha256").read_text(encoding="ascii").split()[0]
    require(sha256(SOURCE) == digest, "V1 源样本哈希不符")
    exp = Experiment(port, output)
    print(output, flush=True)
    try:
        paths = interleave(exp, "A", ("Alice", "Bob"))
        paths.update(interleave(exp, "B", ("Bob", "Alice")))
        verify_guards(exp)
        paths.update(verify_faults(exp))
        snapshot_hashes = {label: sha256(Path(path)) for label, path in paths.items()}
        require(all(snapshot_hashes[f"{label}.v1"] == digest for label in ("A", "B", "C")), "初始快照不符")
        measurements = exp.session("rhino-reopens", "measure", paths=paths)
        verify_models(measurements)
        require(snapshot_hashes == {label: sha256(Path(path)) for label, path in paths.items()}
                and sha256(SOURCE) == digest, "重开过程修改了快照或源样本")
        adapter = RhinoAdapter(port)
        equality = adapter.inspect(Path(paths["A.v3"]), Path(paths["B.v3"]))
        require(not equality.affected and not equality.blockers, f"最终文件原生比较有差异 {equality}")
        dump(output / "snapshot-hashes.json", snapshot_hashes)
        dump(output / "core-comparison.json", verify_core(output, require))
    finally:
        dump(output / "commands.json", exp.commands)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10500)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    try:
        with managed_temp_dir("verify_exp03", keep=args.keep_temp, output_dir=args.out_dir, rhino_port=args.port) as output:
            verify(args.port, output)
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
