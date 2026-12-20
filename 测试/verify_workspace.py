"""Verify the workspace HTTP contract against Rhino 8.36 and offline port 19999."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import stat
import subprocess
import sys
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from test_temp import managed_temp_dir
from verify_exp02 import EXPECTED_HASHES, SAMPLES, measure_active
from verify_ui import Client, FIXTURES, ROOT, UI, require, run, sha256


OWNER = "fixture-author"
ORIGINAL = "模型/单体/教学楼.3dm"
RENAMED = "模型/单体/教学楼_深化.3dm"
ZONES = ["模型", "脚本", "图片", "文本"]
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="32"><rect width="48" height="32"/></svg>'
IGNORED = (".git", "__pycache__", ".DS_Store", "Thumbs.db", "desktop.ini", "ghost.3dmbak",
           "ghost.3dm.bak", "ghost.3dm.rhl", "draft.tmp", "~$draft.txt")
CHECKOUT_FIXTURE = FIXTURES + """
def widen_entry(doc):
    right = named_objects(doc)["Entry_Right_Jamb"]
    require(doc.Objects.Replace(right.Id, box(4600, 4800, -200, 0, 0, 3000)), "修改签出入口净宽失败")
"""


@contextmanager
def serve(output, label, port, root):
    command = [sys.executable, "-B", str(UI), "--port", "0", "--rhino-port", str(port),
               "--state-file", str(output / f"{label}-recent.json"), "--workspace", str(root), "--no-browser"]
    with (output / f"{label}-server.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, encoding="utf-8")
        try:
            ready = Queue()
            Thread(target=lambda: ready.put(process.stdout.readline().strip()), daemon=True).start()
            url = ready.get(timeout=15)
            require(url.startswith("http://127.0.0.1:"), f"工作台未监听，见 {log.name}")
            yield WorkspaceClient(url, root)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()


class WorkspaceClient(Client):
    def __init__(self, url, root):
        super().__init__(url)
        self.root = root

    def query(self, route, **params):
        return f"/api/ws/{route}?" + urlencode({"ws": self.root, **params})

    def read(self, route, *, expected=200, **params):
        return self.get(self.query(route, **params), expected=expected)

    def mutate(self, route, *, expected=200, **params):
        payload = {"root" if route in ("init", "open") else "ws": str(self.root)}
        return self.request(f"/api/ws/{route}", {**payload, **params}, expected=expected)[0]

    def model(self, action, path=ORIGINAL, **params):
        return self.mutate(f"model/{action}", path=path, **params)

    def detail(self, path=ORIGINAL):
        return self.read("model/detail", path=path)

    def open_in_rhino(self, path):
        payload = self.request("/api/rhino/open", {"path": str(path)})[0]
        require(Path(payload["path"]) == path and Path(self.get("/api/health")["active_doc"]) == path, payload)


def setup_project(root):
    for path in ("案例分析", "模型/单体", "图片/素材", "图片/渲染图", "文本/说明"):
        (root / path).mkdir(parents=True)
    (root / "README.md").write_text("# 教学楼项目\n工作区简介", encoding="utf-8")
    (root / "模型/单体/ReadMe.Md").write_text("# 单体模型", encoding="utf-8")
    (root / "案例分析/原始内容.txt").write_text("已有内容", encoding="utf-8")
    (root / "图片/素材/体量.svg").write_bytes(SVG)
    (root / "文本/说明/设计.txt").write_bytes("设计说明".encode("gb18030"))
    (root / "文本/说明/长文本.txt").write_bytes(b"a" * (512 * 1024 - 1) + "中".encode() + b"end")
    shutil.copyfile(SAMPLES / "V1.3dm", root / "案例分析/参考.3dm")
    shutil.copyfile(SAMPLES / "V1.3dm", root / ORIGINAL)
    for name in IGNORED:
        (root / "模型/单体" / name).write_bytes(b"ignore")
    (root / "可选目录").mkdir()


def test_offline_init(client, output):
    root = client.root
    health = client.get("/api/health")
    require(not health["rhino_online"] and health["rhino_port"] == 19999
            and health["default_workspace"] == str(root) and health["recent_workspaces"] == []
            and {"recent_repos", "demo_samples", "default_repo"} <= health.keys(), health)
    legacy = output / "旧仓库"
    legacy.mkdir()
    (legacy / "state.json").write_text("{}", encoding="utf-8")
    require(client.mutate("open", root=str(legacy), expected=409)["code"] == "LEGACY_REPO", "旧仓库识别失败")
    original_cases = {path.name: sha256(path) for path in (root / "案例分析").iterdir()}
    workspace = client.mutate("init", name="教学楼项目")["workspace"]
    require(workspace["tracked_model_count"] == 0 and workspace["active_checkouts"] == [], workspace)
    require(client.mutate("init", name="重复", expected=409)["code"] == "CONFLICT", "重复初始化")
    require({path.name: sha256(path) for path in (root / "案例分析").iterdir()} == original_cases, "既有目录改变")
    internal = root / ".modelledger"
    require((internal / "models").is_dir() and (internal / "project.json").is_file(), "内部目录未创建")
    if os.name == "nt":
        require(internal.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN, ".modelledger 未标记为隐藏")
    tree = client.read("tree", path="")
    require([item["name"] for item in tree["entries"]][:len(ZONES)] == ZONES
            and tree["entries"][-1]["name"] == "README.md"
            and tree["readme"]["content"].startswith("# 教学楼项目") and tree["zone"] == "root", tree)
    models = client.read("tree", path="模型/单体")
    require({entry["name"] for entry in models["entries"]} == {"教学楼.3dm", "ReadMe.Md"}
            and models["readme"]["content"] == "# 单体模型"
            and models["breadcrumbs"][-1]["path"] == "模型/单体", models)
    case = client.detail("案例分析/参考.3dm")
    require(not case["trackable"] and not case["tracked"] and case["hint"], case)
    require(not next(item for item in client.read("tree", path="案例分析")["entries"]
                     if item["kind"] == "model")["model_info"]["trackable"], "非模型分区可追踪")
    client.model("track", "案例分析/参考.3dm", owner=OWNER, expected=400)
    require(client.mutate("mkdir", parent="图片", name="过程图")["path"] == "图片/过程图", "新建子文件夹失败")
    require(client.get("/api/health")["recent_workspaces"][0]["path"] == str(root), "最近工作空间未登记")
    for value in ("../", "E:/outside", "/图片", "图片/../文本", ".modelledger", "模型\\单体",
                  "文本/说明/设计.txt:alternate", "图片/./素材"):
        require(client.read("tree", path=value, expected=400)["code"] == "INVALID", value)
    outside = output / "外部"
    outside.mkdir()
    (outside / "泄漏.txt").write_text("outside", encoding="utf-8")
    link = root / "外部链接"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt" or exc.winerror != 1314:
            raise
        # Junction creation needs no Windows symbolic-link privilege.
        command = ("New-Item -ItemType Junction -Path $env:MODELLEDGER_TEST_LINK "
                   "-Target $env:MODELLEDGER_TEST_LINK_TARGET -ErrorAction Stop | Out-Null")
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                       env={**os.environ, "MODELLEDGER_TEST_LINK": str(link),
                            "MODELLEDGER_TEST_LINK_TARGET": str(outside)}, check=True)
    require(not any(row["name"] == link.name for row in client.read("tree")["entries"]), "列表暴露了越界链接")
    client.read("file/text", path="外部链接/泄漏.txt", expected=400)
    require_offline_files(client)

    fresh = output / "自动创建"
    client.mutate("init", root=str(fresh), name="新项目")
    require(all((fresh / zone).is_dir() for zone in ZONES), "未自动创建工作分区")
    optional = output / "自行分区"
    client.mutate("init", root=str(optional), name="自选", create_zones=False)
    require({path.name for path in optional.iterdir()} == {".modelledger"}, "未遵循 create_zones")
    client.mutate("open")
    print("[PASS] 离线初始化、已有目录、工作分区、隐藏属性与路径边界", flush=True)


def require_offline_files(client, prefix=""):
    prefix = prefix + "/" if prefix else ""
    raw_url = client.query("file/raw", path=prefix + "图片/素材/体量.svg")
    with client.opener.open(client.url + raw_url, timeout=15) as response:
        require(response.read() == SVG and response.headers.get_content_type() == "image/svg+xml"
                and "sandbox" in response.headers["Content-Security-Policy"], "SVG 内容或沙箱头缺失")
    text = client.read("file/text", path=prefix + "文本/说明/设计.txt")
    require(text["content"] == "设计说明" and not text["truncated"] and text["ext"] == ".txt", text)
    long = client.read("file/text", path=prefix + "文本/说明/长文本.txt")
    require(long["truncated"] and long["content"] == "a" * (512 * 1024 - 1), "文本截断异常")


def cached(client, url, meta):
    content, mime = client.request(url)
    require(content and mime in ("image/png", "image/svg+xml") and meta
            and {"入口", "立面"} <= {layer["name"] for layer in meta["layers"]}, "离线预览或图层缓存缺失")
    return {"url": url, "mime": mime, "layers": meta["layers"]}


def test_restore(client, port, output):
    root = client.root
    working = root / ORIGINAL
    tracker = client.model("track", owner=OWNER, message="纳入教学楼", request_id="track")
    require(tracker == client.model("track", owner=OWNER, message="纳入教学楼", request_id="track"),
            "重复追踪请求未重放 v1")
    model_id = tracker["model_id"]
    client.mutate("model/history", rel_path=ORIGINAL, action="settings", enabled=False)
    repo = root / ".modelledger/models" / model_id
    require(tracker["detail"]["status"]["head"] == "v1", tracker)
    shutil.copyfile(SAMPLES / "V2_instance_move.3dm", working)
    recorded = client.model("record", owner=OWNER, message="v2 入口及立面", request_id="v2")
    require(recorded["version"]["version_id"] == "v2", recorded)
    require(client.model("record", owner=OWNER, message="v2 入口及立面", request_id="v2")["replayed"],
            "记版请求未幂等重放")
    layers = client.model("layers", old="v1", new="working")["layers"]
    require(any(row["new"] and row["new"]["name"] == "立面" and row["changed_count"] == 1 for row in layers), layers)
    require(client.model("layers", old="working", new="v1")["layers"], "working 来源不可用")
    diff = client.model("diff", old="v1", new="working", layer="立面")
    require(diff["counts"] == {"modified": 1, "unchanged": 2}, diff)
    preview = client.model("restore/preview", old="v1", new="working", layer="立面")
    require(preview["can_execute"] and preview["counts"] == {"replace": 1, "skip": 2}, preview)
    before = {path.relative_to(root).as_posix() for path in (root / "模型").rglob("*")}
    stage = client.model("restore/stage", old="v1", new="working", layer="立面")["restore"]
    staged = Path(stage["staged_path"])
    require(staged.is_file() and staged.parent == repo / "staged" and staged.stem == stage["restore_id"]
            and staged.with_suffix(".json").is_file() and stage["summary"]["changed_count"] == 1
            and stage["layer_name"] == "立面" and client.detail()["pending_restores"] == [stage]
            and {path.relative_to(root).as_posix() for path in (root / "模型").rglob("*")} == before, stage)

    apply = {"restore_id": stage["restore_id"], "owner": OWNER}
    checkout = client.model("checkout", owner=OWNER, container="入口")["checkout"]
    require(client.model("restore/apply", expected=409, **apply)["code"] == "BLOCKED", "活跃签出未阻断恢复")
    client.model("release", checkout_id=checkout["checkout_id"], owner=OWNER)
    client.open_in_rhino(working)
    try:
        require(run(port, FIXTURES, {"action": "mark_document", "path": str(working), "modified": True})
                .get("modified"), "无法设置测试工作文件为未保存")
        blocked = client.model("restore/apply", expected=409, **apply)
        require("先保存或关闭" in blocked["error"] and client.detail()["status"]["head"] == "v2", blocked)
    finally:
        run(port, FIXTURES, {"action": "mark_document", "path": str(working), "modified": False})
    client.open_in_rhino(staged)
    shutil.copyfile(SAMPLES / "V2_def_renamed.3dm", working)
    dirty_digest = sha256(working)
    require(client.detail()["status"]["working_file_dirty"], "脏盘状态未识别")
    fixed = client.model("restore/apply", **apply)
    versions = fixed["detail"]["status"]["versions"]
    require(fixed["applied"] and fixed["backup_version"] == "v2.1" and fixed["new_version"] == "v3"
            and versions[2]["message"] == "自动备份：应用局部恢复前" and versions[2]["sha256"] == dirty_digest
            and versions[3]["message"] == "局部恢复「立面」图层（自 v1）" and versions[3]["sha256"] == sha256(working)
            and not fixed["detail"]["status"]["working_file_dirty"] and not fixed["detail"]["pending_restores"]
            and not staged.exists() and not staged.with_suffix(".json").exists(), fixed)
    require(client.model("restore/apply", **apply)["new_version"] == "v3", "重复应用增加了版本")
    base = output / "对照_v1.3dm"
    moved = output / "对照_v2.3dm"
    shutil.copyfile(SAMPLES / "V1.3dm", base)
    shutil.copyfile(SAMPLES / "V2_instance_move.3dm", moved)
    active = measure_active(port, (base, working, moved), output / "active-open.json")
    measured = active["models"]
    actual, v1, v2 = (measured[path.stem] for path in (working, base, moved))
    require(actual["entry_width_mm"] == v2["entry_width_mm"] == 4000 and v1["entry_width_mm"] == 2400
            and actual["objects"]["Facade_Bracket_1"] == v1["objects"]["Facade_Bracket_1"]
            and v2["objects"]["Facade_Bracket_1"]["bbox_min"] == [2650, 0, 4500]
            and actual["objects"]["Facade_Bracket_1"]["bbox_min"] == [2300, 0, 3900]
            and actual["objects"]["Entry_Bracket_1"] == v2["objects"]["Entry_Bracket_1"]
            and Path(actual["path"]).resolve() == working
            and len({item["document_serial"] for item in measured.values()}) == 3, "Rhino 重开读数与 v1/v2 不符")
    discard = client.model("restore/stage", old="v1", new="v2", layer="立面")["restore"]
    discarded = client.model("restore/discard", restore_id=discard["restore_id"])
    require(discarded["discarded"] and not Path(discard["staged_path"]).exists()
            and not discarded["detail"]["pending_restores"], discarded)
    client.model("restore/discard", restore_id="../state", expected=404)
    print("[PASS] v1/v2、恢复确认副本、双重保护、自动备份与 Rhino 重开实测", flush=True)
    return model_id, fixed, active


def test_collaboration(client, port, output):
    source = client.root / ORIGINAL
    shutil.copyfile(SAMPLES / "V2_shared_def_edit.3dm", source)
    preview = client.model("restore/preview", old="v1", new="working", layer="立面")
    require(not preview["can_execute"] and any("共用块定义" in reason for reason in preview["blockers"]), preview)
    blocked = client.model("restore/stage", old="v1", new="working", layer="立面", expected=409)
    require(blocked["code"] == "BLOCKED" and not client.detail()["pending_restores"], blocked)
    shutil.copyfile(client.detail()["status"]["versions"][-1]["snapshot"], source)
    row = client.model("checkout", owner="Alice", container="入口")["checkout"]
    client.model("checkout", owner="Bob", container="入口", expected=409)
    other = client.model("checkout", owner="Bob", container="立面")["checkout"]
    checkout_tree = client.read("tree")
    expected_ids = {row["checkout_id"], other["checkout_id"]}
    require(checkout_tree["active_checkouts"] == checkout_tree["workspace"]["active_checkouts"]
            and checkout_tree["workspace"]["active_checkout_count"] == 2
            and {entry["checkout_id"] for entry in checkout_tree["active_checkouts"]} == expected_ids, checkout_tree)
    expected_summary = {"model_id", "model_rel_path", "model_name", "checkout_id",
                        "owner", "container_path", "base_version", "created_at"}
    require(all(expected_summary <= entry.keys() and entry["base_version"] == "v3"
                and entry["model_rel_path"] == ORIGINAL for entry in checkout_tree["active_checkouts"]),
            "项目级签出字段不全")
    client.model("record", owner=OWNER, expected=409)
    edited = output / "入口签出修改.3dm"
    run(port, CHECKOUT_FIXTURE, {"action": "entry", "source": row["work_copy"], "target": str(edited)})
    shutil.copyfile(edited, row["work_copy"])
    args = {"checkout_id": row["checkout_id"], "owner": "Alice", "message": "入口签入", "request_id": "alice"}
    checked_in = client.model("checkin", **args)
    require(checked_in["version"]["version_id"] == "v4" and checked_in["detail"]["status"]["checkouts"] == [other]
            and client.model("checkin", **args)["replayed"], checked_in)
    print("[PASS] 共用块拦截、排他签出、项目级汇总与签入重放", flush=True)
    return other, checkout_tree["active_checkouts"]


def test_offline_relink(client, model_id, other):
    root = client.root
    released = client.model("release", checkout_id=other["checkout_id"], owner=other["owner"])
    require(released["released"] == other and Path(other["work_copy"]).is_file()
            and not client.read("tree")["active_checkouts"], released)
    original, renamed = root / ORIGINAL, root / RENAMED
    outside = root / "模型" / renamed.name
    original.rename(outside)
    tree = client.read("tree", path="模型")
    untracked = next(item for item in tree["entries"] if item["kind"] == "model")
    require(not untracked["model_info"]["rename_candidates"] and not tree["missing_models"]
            and not client.detail(f"模型/{renamed.name}")["rename_candidates"], tree)
    client.model("relink", expected=400, model_id=model_id, new_path=f"模型/{renamed.name}")
    outside.rename(renamed)
    tree = client.read("tree", path="模型/单体")
    candidate, = client.detail(RENAMED)["rename_candidates"]
    require(tree["missing_models"][0]["model_id"] == model_id
            and candidate["confidence"] == "exact" and candidate["old_rel_path"] == ORIGINAL
            and candidate["head"] == "v4"
            and next(item for item in tree["entries"] if item["kind"] == "model")["model_info"]
            ["rename_candidates"] == [candidate], tree)
    edit = renamed.with_name("其他同目录.3dm")
    shutil.copyfile(SAMPLES / "V2_shared_def_edit.3dm", edit)
    require(client.detail("模型/单体/其他同目录.3dm")["rename_candidates"][0]["confidence"] == "same_dir",
            "编辑后同目录候选缺失")
    edit.unlink()
    relink = client.model("relink", model_id=model_id, new_path=RENAMED)
    status = relink["detail"]["status"]
    ledger_state = json.loads((Path(status["repo"]) / "state.json").read_text(encoding="utf-8"))
    require(status["head"] == "v4" and status["working_file"] == ledger_state["working_file"] == str(renamed)
            and len(status["versions"]) == 5 and client.detail(RENAMED)["model_id"] == model_id, relink)
    print("[PASS] 离线撤销签出、同目录改名识别、原地接续及跨目录拒绝", flush=True)
    return candidate


def test_milestone(client, offline, model_id):
    root = client.root
    working = root / RENAMED
    shutil.copyfile(SAMPLES / "V2_instance_move.3dm", working)
    dirty = sha256(working)
    require(offline.read("tree")["workspace"]["dirty_model_count"] == 1, "项目脏模型计数错误")
    args = {"note": "完成体量与立面", "zones": ZONES, "owner": OWNER}
    unavailable = offline.mutate("milestones/create", name="离线自动", auto_record_dirty=True, expected=503, **args)
    require(unavailable["code"] == "RHINO_OFFLINE" and working.name in unavailable["error"]
            and unavailable["dirty_models"] == [RENAMED] and not (root / "离线自动").exists(), unavailable)
    offline_archive = offline.mutate("milestones/create", name="磁盘留样", auto_record_dirty=False, **args)
    disk_model, = offline_archive["milestone"]["models"]
    require(disk_model["dirty_at_archive"] and disk_model["version_id"] == "v4"
            and disk_model["sha256"] == dirty and disk_model["head_sha256"] != dirty
            and not offline_archive["auto_recorded"], offline_archive)
    require(sha256(root / "磁盘留样" / RENAMED) == dirty, "离线归档未复制磁盘版本")
    for name in (".modelledger", "模型", "COM1", "非法/目录", "末尾.", "相邻 "):
        client.mutate("milestones/create", name=name, expected=400, **args)
    client.mutate("milestones/create", name="案例分析", expected=409, **args)
    packaged = client.mutate("milestones/create", name="一草", auto_record_dirty=True, **args)
    archived, = packaged["milestone"]["models"]
    require(archived["version_id"] == "v5" and archived["model_id"] == model_id and archived["sha256"] == dirty
            and archived["message"] == "阶段封存「一草」前自动存档" and not archived["dirty_at_archive"]
            and len(packaged["auto_recorded"]) == 1 and packaged["workspace"]["dirty_model_count"] == 0, packaged)
    for zone in ZONES:
        require((root / "一草" / zone).is_dir(), f"归档未生成分区 {zone}")
    require(sha256(root / "一草" / RENAMED) == sha256(working) == dirty
            and {path.name for path in (root / "一草/模型/单体").iterdir()} == {working.name, "ReadMe.Md"},
            "工作模型或杂文件过滤错误")
    client.mutate("milestones/create", name="一草", expected=409, **args)
    client.mutate("mkdir", parent="一草/图片", name="不允许", expected=409)
    client.mutate("init", root=str(root / "一草" / "新工作空间"), name="不允许", expected=409)
    client.model("track", f"一草/{RENAMED}", expected=400)
    shutil.copyfile(SAMPLES / "V2_def_renamed.3dm", working)
    continued = client.model("record", RENAMED, owner=OWNER, message="第二阶段继续深化", request_id="v6")
    require(continued["version"]["version_id"] == "v6" and sha256(root / "一草" / RENAMED) == dirty, continued)

    tree = offline.read("tree")
    require([row["name"] for row in tree["entries"]][:len(ZONES) + 2] == [*ZONES, "一草", "磁盘留样"]
            and tree["entries"][len(ZONES)]["milestone_info"]["id"] == packaged["milestone"]["id"]
            and tree["readme"]["content"].startswith("# 教学楼项目"), tree)
    archive_tree = offline.read("tree", path="一草/模型/单体")
    item = next(row for row in archive_tree["entries"] if row["kind"] == "model")
    require(item["model_info"]["in_milestone"] and not item["model_info"]["trackable"]
            and item["model_info"]["archived_version_id"] == "v5"
            and archive_tree["readme"]["content"] == "# 单体模型", archive_tree)
    require_offline_files(offline, "一草")
    history = offline.read("milestones")["milestones"]
    require([row["name"] for row in history] == ["一草", "磁盘留样"]
            and history[0]["models"] == [archived], history)
    current = offline.detail(RENAMED)
    frozen = offline.detail(f"一草/{RENAMED}")
    require(current["status"]["head"] == "v6" and frozen["source_model_rel_path"] == RENAMED
            and frozen["archived_version_id"] == "v5" and frozen["milestone"]["name"] == "一草"
            and frozen["archived_meta"]["sha256"] == dirty and frozen["archived_preview_url"] == item["preview_url"],
            frozen)
    head = current["status"]["head"]
    head_layers = offline.read("model/version-layers", model_id=model_id, version=head)
    live_cache = cached(offline, current["preview_url"], head_layers)
    archived_cache = cached(offline, frozen["archived_preview_url"], frozen["archived_meta"])
    for version in current["status"]["versions"]:
        if version["kind"] == "checkpoint":
            require(version["source"] == "restore-backup" and not version["has_preview"]
                    and not version["has_layer_index"], version)
            continue
        layer_data = offline.read("model/version-layers", model_id=model_id, version=version["version_id"])
        require(layer_data["sha256"] == version["sha256"] and version["has_layer_index"]
                and not {"layers", "objects"} & version["meta"].keys(), version)
        cached(offline, version["preview_url"], layer_data)
    require(offline.read("model/layer-changes", model_id=model_id, old="v5", new="v6")["source"] == "index",
            "新版提交索引无法在离线工作台读取")
    offline.read("model/preview", model_id=model_id, version="../state.json", expected=404)
    offline.read("model/preview", model_id="../project", version="v1", expected=404)
    offline.model("record", RENAMED, expected=503, owner=OWNER, message="当前离线")
    offline.model("layers", RENAMED, expected=503, old="v1", new="working")
    require(not list((root / ".modelledger").glob("tmp_ms_*")), "里程碑暂存未回收")
    print("[PASS] 在线自动存档、离线按磁盘打包、阶段只读及归档缩略图/图层", flush=True)
    return history, live_cache, archived_cache


def test_concurrency(output, first, port):
    with serve(output, "offline-peer", port, first.root) as second, ThreadPoolExecutor(max_workers=6) as tasks:
        def mkdir_once(client):
            body = json.dumps({"ws": str(client.root), "parent": "图片", "name": "并发目录"}).encode()
            request = Request(client.url + "/api/ws/mkdir", data=body,
                              headers={"Content-Type": "application/json"})
            try:
                response = client.opener.open(request, timeout=15)
            except HTTPError as exc:
                response = exc
            with response:
                return response.code

        race = [tasks.submit(mkdir_once, client) for client in (first, second)]
        reads = [tasks.submit(second.read, "tree") for _ in range(4)]
        require(sorted(future.result() for future in race) == [200, 409], "跨进程互斥失效")
        require(all(future.result()["ok"] for future in reads), "并发目录读取失败")
    print("[PASS] 两个服务进程对同一工作空间并发读写", flush=True)


def test_restore_publish_failure(client):
    working = client.root / RENAMED
    initial = sha256(working)
    client.open_in_rhino(working)
    stage = client.model("restore/stage", RENAMED, old="v1", new="v2", layer="立面")["restore"]
    model_repo = Path(client.detail(RENAMED)["status"]["repo"])
    obstacle = model_repo / "meta" / "v7.json"
    obstacle.mkdir()
    args = {"restore_id": stage["restore_id"], "owner": OWNER}
    try:
        status = 403 if os.name == "nt" else 500
        failed = client.model("restore/apply", RENAMED, expected=status, **args)
    finally:
        obstacle.rmdir()
    detail = client.detail(RENAMED)
    require(detail["status"]["head"] == "v6" and detail["pending_restores"] == [stage]
            and sha256(working) == initial, "存档失败后工作文件或确认副本未保全")
    retry = client.model("restore/apply", RENAMED, **args)
    require(retry["new_version"] == "v7" and retry["backup_version"] is None
            and not Path(stage["staged_path"]).exists() and not retry["detail"]["pending_restores"],
            "原子替换失败后的重试未完成")
    disposable = client.model("restore/stage", RENAMED, old="v1", new="v2", layer="立面")["restore"]
    client.open_in_rhino(Path(disposable["staged_path"]))
    discarded = client.model("restore/discard", RENAMED, restore_id=disposable["restore_id"])
    require(discarded["discarded"] and not Path(disposable["staged_path"]).exists(),
            "打开状态下丢弃确认副本失败")
    print("[PASS] 恢复存档故障回滚、已打开工作文件的安全替换及确认副本清理", flush=True)
    return {"failure_code": failed["code"], "working_sha256_before_failure": initial,
            "retry_version": retry["new_version"]}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10500, help="在线 Rhino 8.36 本机桥接端口")
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    with managed_temp_dir("verify_workspace", keep=args.keep_temp, output_dir=args.out_dir, rhino_port=args.port) as output:
        verify(args.port, output)


def verify(port, output):
    output.mkdir(parents=True, exist_ok=True)
    require(not any(output.iterdir()), "请使用空验收目录")
    root = output / "真实项目"
    before = {name: sha256(SAMPLES / name) for name in EXPECTED_HASHES}
    require(before == EXPECTED_HASHES, "源样本 SHA-256 与初始记录不符")
    setup_project(root)
    with serve(output, "offline", 19999, root) as offline:
        test_offline_init(offline, output)
        test_concurrency(output, offline, 19999)
        with serve(output, "online", port, root) as online:
            health = online.get("/api/health")
            require(health["rhino_online"] and health["rhino_version"].startswith("8.36.")
                    and not health["rhino"].get("modified"), "需要无未保存修改的测试 Rhino 8.36 实例")
            online.mutate("open")
            model_id, restored, active = test_restore(online, port, output)
            other, checkouts = test_collaboration(online, port, output)
            rename = test_offline_relink(offline, model_id, other)
            milestones, current_cache, archived_cache = test_milestone(online, offline, model_id)
            recovery = test_restore_publish_failure(online)
    after = {name: sha256(SAMPLES / name) for name in EXPECTED_HASHES}
    require(before == after, "源样本 SHA-256 发生变化")
    report = {"rhino": health["rhino_version"], "rhino_port": port, "offline_port": 19999,
              "project": str(root), "source_sha256_before": before, "source_sha256_after": after,
              "restored": restored, "rhino_reopen": active, "active_checkouts": checkouts,
              "rename_candidate": rename, "milestones": milestones, "offline_current_cache": current_cache,
              "offline_archived_cache": archived_cache, "restore_publish_recovery": recovery}
    evidence = output / "verification.json"
    evidence.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Workspace API 验收通过 · Rhino {health['rhino_version']} · {evidence}", flush=True)


if __name__ == "__main__":
    main()
