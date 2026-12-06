"""Exercise the loopback Workbench with Rhino 8.36 and an offline instance."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from queue import Queue
import shutil
import socket
import subprocess
import sys
from threading import Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
from xml.etree import ElementTree

from test_temp import managed_temp_dir
from verify_exp01 import ROOT, require, run, sha256
from verify_exp03 import SESSION


UI = ROOT / "src" / "modelledger_ui.py"
MODELS = ROOT / "数据" / "public"
EXPECTED_PNG = b"\x89PNG\r\n\x1a\n"
FIXTURES = SESSION + """
from System import Action
from System.Drawing import Bitmap, Graphics

def run_request(req):
    action = req["action"]
    if action == "mark_document":
        result = {}
        def mark():
            doc = Rhino.RhinoDoc.ActiveDoc
            if doc is not None and Path(doc.Path).resolve() == Path(req["path"]):
                doc.Modified = req["modified"]
                result["modified"] = doc.Modified
        Rhino.RhinoApp.InvokeAndWait(Action(mark))
        return result
    if action == "with_bitmap":
        model = File3dm.Read(req["source"])
        bitmap = Bitmap(80, 60)
        graphics = Graphics.FromImage(bitmap)
        try:
            graphics.Clear(Color.SteelBlue)
            model.SetPreviewImage(bitmap)
            require(model.Write(req["target"], 8), "测试模型无法写入内置预览")
        finally:
            graphics.Dispose()
            bitmap.Dispose()
            model.Dispose()
        return {"ok": True}
    doc = Rhino.RhinoDoc.OpenHeadless(req["source"])
    try:
        if action == "measure":
            return measure_exp02(doc)
        if action == "entry":
            widen_entry(doc)
        elif action == "facade":
            move_panel(doc)
            target = named_objects(doc)["Facade_Bracket_1"]
            require(doc.Objects.Transform(target.Id, Transform.Translation(200, 0, 300), True)
                    == target.Id, "立面图块未保留构件身份")
        elif action == "shared":
            change_definition(doc, "Shared_Bracket", 450, 200, 200)
        else:
            raise ValueError(action)
        write(doc, Path(req["target"]))
    finally:
        doc.Dispose()
    return {"ok": True}
"""


@contextmanager
def serve(output, label, rhino_port, *, repo=None):
    state = output / f"{label}-recent.json"
    command = [sys.executable, "-B", str(UI), "--port", "0", "--rhino-port", str(rhino_port),
               "--state-file", str(state), "--no-browser"]
    if repo:
        command += ["--repo", str(repo)]
    with (output / f"{label}-server.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, encoding="utf-8")
        try:
            ready = Queue()
            Thread(target=lambda: ready.put(process.stdout.readline().strip()), daemon=True).start()
            url = ready.get(timeout=15)
            require(url.startswith("http://127.0.0.1:"), f"工作台未监听，查看 {log.name}")
            yield Client(url)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()


class Client:
    def __init__(self, url):
        self.url = url
        self.opener = build_opener(ProxyHandler({}))

    def request(self, route, body=None, *, expected=200, headers=None):
        request = Request(self.url + route,
                          data=None if body is None else json.dumps(body).encode("utf-8"),
                          headers={"Content-Type": "application/json", **(headers or {})})
        try:
            response = self.opener.open(request, timeout=150)
        except HTTPError as exc:
            response = exc
        with response:
            mime = response.headers.get_content_type()
            content = response.read()
            payload = json.loads(content) if mime == "application/json" else content
            require(response.code == expected, f"{route}: 预期 {expected}，实际 {response.code}\n{payload}")
            if mime == "application/json":
                require(payload.get("ok") is (expected == 200), f"{route} 的 ok 字段错误：{payload}")
            return payload, mime

    def get(self, route, **options):
        return self.request(route, **options)[0]

    def post(self, action, repo, *, expected=200, **values):
        route = action if action.startswith("/") else f"/api/repo/{action}"
        return self.request(route, {"repo": str(repo), **values}, expected=expected)[0]

    def status(self, repo):
        return self.get("/api/repo/status?" + urlencode({"repo": str(repo)}))



def assert_caches(client, repo, status, formats=None):
    for row in status["versions"]:
        version = row["version_id"]
        meta = row["meta"]
        require(row["has_preview"] and row["preview_url"] and meta, f"{version} 未登记离线缓存")
        stored = json.loads((repo / "meta" / f"{version}.json").read_text(encoding="utf-8"))
        require(meta == stored and row["preview_kind"] == meta["preview_kind"], f"{version} 的缓存字段不一致")
        layers = meta["layers"]
        require(meta["units"] == "Millimeters" and meta["layer_count"] == len(layers)
                and {"入口", "立面"}.issubset({layer["name"] for layer in layers})
                and all(layer["id"] and type(layer["index"]) is int and layer["full_path"] for layer in layers)
                and sum(layer["object_count"] for layer in layers) == meta["object_count"]
                and len(meta["objects"]) == meta["object_count"] and meta["block_definition_count"] > 0,
                f"{version} 元数据不完整")
        require(all(len(obj["bbox_min"]) == len(obj["bbox_max"]) == 3 and obj["color"].startswith("#")
                    for obj in meta["objects"]), f"{version} 顶层对象的边界或颜色不完整")
        content, mime = client.request(row["preview_url"])
        require(content == (repo / "previews" / meta["preview_file"]).read_bytes(), f"{version} 预览内容不同")
        if mime == "image/svg+xml":
            image = ElementTree.fromstring(content)
            require(image.tag == "{http://www.w3.org/2000/svg}svg"
                    and "俯视" in "".join(image.itertext()) and "正视" in "".join(image.itertext()),
                    f"{version} SVG 缺少双视图")
        else:
            require(mime == "image/png" and content.startswith(EXPECTED_PNG) and b"IEND" in content,
                    f"{version} 预览格式无效")
        if formats and version in formats:
            require(mime == formats[version], f"{version} 未使用预期预览格式 {mime}")
        require(sha256(Path(row["snapshot"])) == row["sha256"], f"{version} 快照被修改")


def reject(client, action, repo, code, *, expected=409, **values):
    response = client.post(action, repo, expected=expected, **values)
    require(response["code"] == code and response["error"], response)
    return response["error"]


def digest_files(paths):
    return {Path(path): sha256(Path(path)) for path in paths}


def verify_versions(client, port, output, initial_active):
    samples = MODELS / "exp02_shared_block"
    original, moved, shared = (samples / f"{stem}.3dm" for stem in ("V1", "V2_instance_move", "V2_shared_def_edit"))
    sample_hashes = digest_files((original, moved, shared))
    source, repo = output / "设计工作.3dm", output / "共用图块项目"
    shutil.copyfile(original, source)
    init = {"source": str(source), "owner": "fixture-author", "message": "初始版本", "name": "工作台测试项目"}
    initial = client.post("/api/repos/init", repo, **init)
    state = initial["status"]
    require(initial["repo"] == str(repo) and state["ok"] and state["repo"] == str(repo)
            and state["head"] == "v1" and state["name"] == init["name"] and state["working_file"] == str(source)
            and state["working_file_exists"] and not state["working_file_dirty"], initial)
    assert_caches(client, repo, state, {"v1": "image/svg+xml"})
    first = state["versions"][0]
    require(first["parent_id"] is None and first["sha256"] == sample_hashes[original]
            and first["committer"] == "fixture-author" and first["message"] == init["message"] and first["created_at"], first)

    shutil.copyfile(moved, source)
    require(client.status(repo)["working_file_dirty"], "工作文件保存后未标记改动")
    args = {"owner": "fixture-author", "message": "移动立面图块", "request_id": "move"}
    record = client.post("record", repo, **args)
    require(record["version"]["version_id"] == "v2" and record["version"]["parent_id"] == "v1"
            and record["version"]["sha256"] == sample_hashes[moved]
            and not record["replayed"] and not record["status"]["working_file_dirty"], record)
    require(client.post("record", repo, **args) == {**record, "replayed": True}, "存档幂等重试失败")
    reject(client, "record", repo, "CONFLICT", **{**args, "message": "不同参数"})
    require("源文件与当前最新版本完全一致，无需重复存档" ==
            reject(client, "record", repo, "CONFLICT", owner="fixture-author", message="重复保存"), "重复内容提示异常")
    assert_caches(client, repo, record["status"])
    require(client.get("/api/health")["active_doc"] == initial_active, "采集预览切换了 Rhino 活动文档")
    print("[PASS] 在线初始化、元数据、工作文件脏状态、幂等存档和重复内容拒绝", flush=True)

    snapshots = [Path(row["snapshot"]) for row in client.status(repo)["versions"]]
    protected = digest_files((source, *snapshots))
    selection = {"old_version": "v1", "new_version": "v2", "layer": "立面"}
    layers = client.post("layers", repo, old_version="v1", new_version="v2")
    require(layers["source_units"] == layers["target_units"] == "Millimeters"
            and any(row["old"]["name"] == "立面" and row["matched_by_id"] for row in layers["layers"]),
            "图层列表未按稳定标识正确匹配")
    diff = client.post("diff", repo, **selection)
    require(any(row["old"]["name"] == "Facade_Bracket_1" and row["status"] == "modified" for row in diff["objects"])
            and diff["block_dependencies"], "未读出立面块实例变动")
    current = {**selection, "new_version": "__working__"}
    require(client.post("diff", repo, **current, source=str(original))["objects"] == diff["objects"],
            "__working__ 未使用仓库绑定路径")
    plan = client.post("restore/preview", repo, **current)
    require(plan["can_execute"] and not plan["blockers"] and plan["counts"]["replace"] == 1
            and plan["mapping"]["old_name"] == "立面" and plan["operations"] and plan["risks"], plan)
    reject(client, "restore/execute", repo, "CONFLICT", **selection, preview_token="过期预览")
    for protected_path in (source, original, *snapshots):
        reject(client, "restore/execute", repo, "CONFLICT", **selection, output=str(protected_path))
    custom_output = output / "自选恢复结果.3dm"
    explicit = client.post("restore/execute", repo, **current, output=str(custom_output))
    require(Path(explicit["output"]) == custom_output, explicit)
    custom_hash = sha256(custom_output)
    reject(client, "restore/execute", repo, "CONFLICT", **current, output=str(custom_output))
    require(sha256(custom_output) == custom_hash, "已存在的自选输出被改写")
    restored = client.post("restore/execute", repo, **selection)
    recovered = Path(restored["output"])
    require(recovered.is_file() and recovered.parent == repo / "restored"
            and recovered.name.startswith("v1_to_v2_立面_") and restored["verified"]["definition_ids"], restored)
    measured = run(port, FIXTURES, {"action": "measure", "source": str(recovered)})
    require(measured["entry_width_mm"] == 4000
            and measured["objects"]["Facade_Bracket_1"]["bbox_min"] == [2300, 0, 3900],
            "恢复副本未保留 v2 入口和 v1 立面")
    require(digest_files(protected) == protected, "恢复改写了工作文件或历史快照")

    shutil.copyfile(shared, source)
    recorded = client.post("record", repo, owner="fixture-author", message="修改共用图块定义")
    require(recorded["version"]["version_id"] == "v3" and not recorded["status"]["working_file_dirty"], recorded)
    shared_selection = {**selection, "new_version": "v3"}
    blocked = client.post("restore/preview", repo, **shared_selection)
    require(not blocked["can_execute"] and any("Entry_Bracket_1" in row for row in blocked["blockers"]), blocked)
    blocked_output = output / "被阻断的恢复.3dm"
    reject(client, "restore/execute", repo, "BLOCKED", **shared_selection, output=str(blocked_output))
    require(not blocked_output.exists() and digest_files(snapshots) == {path: protected[path] for path in snapshots}
            and sha256(source) == sample_hashes[shared] and digest_files(sample_hashes) == sample_hashes,
            "阻断后生成了输出或改写源模型与快照")
    assert_caches(client, repo, recorded["status"])
    print("[PASS] 图层对比、工作文件解析、恢复重开量测、拒绝覆盖、共用块阻断和 SHA-256", flush=True)
    return repo, restored


def verify_embedded_and_degraded(client, port, output, initial_active):
    repo = output / "预览降级项目"
    source = output / "带内置预览.3dm"
    run(port, FIXTURES, {"action": "with_bitmap", "source": str(MODELS / "exp02_shared_block" / "V1.3dm"),
                         "target": str(source)})
    repo.mkdir()
    obstacle = repo / "previews"
    obstacle.write_text("模拟缓存目录不可创建", encoding="utf-8")
    args = {"source": str(source), "owner": "fixture-author", "message": "缓存降级", "request_id": "init"}
    degraded = client.post("/api/repos/init", repo, **args)
    require(degraded.get("warnings") and degraded["status"]["head"] == "v1"
            and not degraded["status"]["versions"][0]["has_preview"], "缓存失败阻止了版本提交")
    obstacle.rename(repo / "模拟障碍")
    retry = client.post("/api/repos/init", repo, **args)
    require(retry["status"]["head"] == "v1" and len(retry["status"]["versions"]) == 1, "初始化重试创建了重复快照")
    assert_caches(client, repo, retry["status"], {"v1": "image/png"})
    require(client.get("/api/health")["active_doc"] == initial_active, "内置 PNG 提取切换了 Rhino 活动文档")
    print("[PASS] 缓存写入异常后提交仍成功，幂等补建内置 PNG", flush=True)


def edit_work(port, output, row, action):
    work = Path(row["work_copy"])
    edited = output / f"{uuid4().hex}.3dm"
    run(port, FIXTURES, {"action": action, "source": str(work), "target": str(edited)})
    shutil.copyfile(edited, work)


def verify_collab(client, port, output, offline_repo):
    repo = output / "协作项目"
    source = output / "协作工作.3dm"
    shutil.copyfile(MODELS / "exp03_interleaved_checkin" / "V1.3dm", source)
    client.post("/api/repos/init", repo, source=str(source), owner="fixture-author", message="初始版本", request_id="initial")
    first = client.post("checkout", repo, owner="Alice", container="入口")
    alice = first["checkout"]
    bob = client.post("checkout", repo, owner="Bob", container="立面")["checkout"]
    require(first["status"]["checkouts"] == [alice] and alice["baseline"] == bob["baseline"] == "v1"
            and alice["work_copy"] != bob["work_copy"], "工作副本非独立或签出未登记")
    denied = reject(client, "checkout", repo, "CONFLICT", owner="Bob", container=alice["container_id"])
    require("Alice" in denied and "v1" in denied, denied)
    require("签出" in reject(client, "record", repo, "BLOCKED", owner="Alice", message="不应写入"),
            "活跃签出未阻断存档")
    edit_work(port, output, alice, "facade")
    checkin = {"owner": "Alice", "checkout_id": alice["checkout_id"], "message": "完成图层调整"}
    wrong_hash = sha256(Path(alice["work_copy"]))
    blocked = reject(client, "checkin", repo, "BLOCKED", request_id="outside", **checkin)
    require("立面" in blocked and client.status(repo)["head"] == "v1"
            and client.status(repo)["checkouts"] == [alice, bob] and sha256(Path(alice["work_copy"])) == wrong_hash,
            "越界签入后状态改变")
    shutil.copyfile(source, alice["work_copy"])
    edit_work(port, output, alice, "entry")
    reject(client, "checkin", repo, "CONFLICT", request_id="initial", **checkin)
    merged = client.post("checkin", repo, request_id="entry", **checkin)
    require(merged["version"]["version_id"] == "v2" and merged["status"]["checkouts"] == [bob], merged)
    require(client.post("checkin", repo, request_id="entry", **checkin)["replayed"], "签入幂等失败")
    reject(client, "release", repo, "CONFLICT", owner="Alice", checkout_id=bob["checkout_id"])
    released = client.post("release", repo, owner="Bob", checkout_id=bob["checkout_id"])
    require(released["released"] == bob and Path(bob["work_copy"]).is_file()
            and not released["status"]["checkouts"], "撤销未保留副本")
    assert_caches(client, repo, released["status"])
    holder = client.post("checkout", offline_repo, owner="Bob", container="入口")["checkout"]
    reject(client, "record", offline_repo, "BLOCKED", owner="fixture-author", request_id="move", message="移动立面图块")
    print("[PASS] 排他签出、禁止绕过、越界阻断、签入重放、撤销并保留副本", flush=True)
    return holder


def verify_open(client, port, restored):
    path = restored["output"]
    opened = client.request("/api/repo/open-in-rhino", {"path": path})[0]
    require(opened["path"] == path and client.get("/api/health")["active_doc"] == path, "没有打开恢复副本")
    try:
        marked = run(port, FIXTURES, {"action": "mark_document", "path": path, "modified": True})
        require(marked.get("modified"), "未能设置测试文档的未保存标记")
        refused = client.request("/api/repo/open-in-rhino",
                                 {"path": str(MODELS / "exp02_shared_block/V1.3dm")}, expected=409)[0]
        require(refused == {"ok": False, "code": "CONFLICT",
                            "error": "Rhino 当前文档有未保存修改，请先保存后再打开其他版本"}
                and client.get("/api/health")["active_doc"] == path, refused)
    finally:
        run(port, FIXTURES, {"action": "mark_document", "path": path, "modified": False})
    print("[PASS] 在 Rhino 打开恢复文件，保护当前文档未保存修改", flush=True)


def verify_offline(output, port, repo, checkout):
    with socket.socket() as unserved:
        unserved.bind(("127.0.0.1", 0))
        rhino_port = unserved.getsockname()[1]
        with serve(output, "offline", rhino_port, repo=repo) as client:
            started = monotonic()
            health = client.get("/api/health")
            require(monotonic() - started < 3.5 and not health["rhino_online"]
                    and health["rhino_port"] == rhino_port and health["default_repo"] == str(repo), health)
            configured = client.request("/api/config/rhino-port", {"port": rhino_port})[0]
            require(not configured["rhino_online"] and configured["rhino_port"] == rhino_port, configured)
            require(client.request("/api/config/rhino-port", {"port": port})[0]["rhino_online"], "无法重新连接 Rhino")
            client.request("/api/config/rhino-port", {"port": rhino_port})
            invalid = client.request("/api/config/rhino-port", {"port": True}, expected=400)[0]
            require(invalid["code"] == "INVALID", invalid)
            opened = client.post("/api/repos/open", repo)
            state = client.status(repo)
            require(opened["repo"] == str(repo) and opened["status"] == state and state["head"] == "v3"
                    and [row["version_id"] for row in state["versions"]] == ["v1", "v2", "v3"]
                    and state["checkouts"] == [checkout], "离线状态、时间线或签出记录不完整")
            recent = client.get("/api/health")["recent_repos"][0]
            require(recent["path"] == str(repo) and recent["name"] == state["name"]
                    and recent["working_file"] == state["working_file"] and recent["last_opened"], recent)
            assert_caches(client, repo, state)
            for action in ("layers", "diff", "restore/preview", "restore/execute", "open-in-rhino",
                           "record", "checkout", "checkin"):
                reject(client, action, repo, "RHINO_OFFLINE", expected=503,
                       old_version="v1", new_version="v3", layer="入口")
            released = client.post("release", repo, owner=checkout["owner"], checkout_id=checkout["checkout_id"])
            require(released["released"] == checkout and not released["status"]["checkouts"]
                    and Path(checkout["work_copy"]).is_file(), "离线撤销失败")
            bad_query = urlencode({"repo": str(repo), "version": "../state.json"})
            require(client.get("/api/repo/preview?" + bad_query, expected=404)["code"] == "NOT_FOUND",
                    "版本预览接受了穿越路径")
            cache_meta = repo / "meta" / "v1.json"
            original = cache_meta.read_bytes()
            try:
                corrupt = {**json.loads(original), "preview_file": "../state.json"}
                cache_meta.write_text(json.dumps(corrupt), encoding="utf-8")
                require(client.get(state["versions"][0]["preview_url"], expected=404)["code"] == "NOT_FOUND",
                        "预览缓存接受了穿越路径")
            finally:
                cache_meta.write_bytes(original)
            client.get("/api/repo/status?repo=../", expected=400)
            client.request("/api/repos/open", {"repo": str(repo)}, headers={"Origin": "https://example.invalid"}, expected=403)
            client.request("/api/health", headers={"Host": "example.invalid"}, expected=403)
    print("[PASS] 秒级离线探针、端口切换、离线列表与 v1–v3 预览、离线撤销和访问边界", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10500, help="Rhino 本机连接端口")
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    with managed_temp_dir("verify_ui", keep=args.keep_temp, output_dir=args.out_dir, rhino_port=args.port) as output:
        verify(args.port, output)


def verify(port, output):
    output.mkdir(parents=True, exist_ok=True)
    require(not any(output.iterdir()), "请使用空验收目录")
    with serve(output, "online", port) as client:
        health = client.get("/api/health")
        require(health["rhino_online"] and health["rhino_port"] == port
                and health["rhino_version"].startswith("8.36."), f"需要在线的 Rhino 8.36，当前 {health}")
        require(len(health["demo_samples"]) == 2
                and all(Path(sample["source"]).is_file() and sample["label"] for sample in health["demo_samples"]),
                "健康接口的示例列表不完整")
        for name, expected in (("index.html", "text/html"), ("app.js", "text/javascript"), ("style.css", "text/css")):
            if (UI.parent / "ui" / name).is_file():
                content, mime = client.request("/" if name == "index.html" else f"/{name}")
                require(mime == expected and content, f"{name} 的静态托管异常")
        repo, restored = verify_versions(client, port, output, health["active_doc"])
        verify_embedded_and_degraded(client, port, output, health["active_doc"])
        checkout = verify_collab(client, port, output, repo)
        verify_open(client, port, restored)
    verify_offline(output, port, repo, checkout)
    print(f"Workbench API 验收通过 · Rhino {health['rhino_version']} · {output}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
