"""Verify the Agent CLI against a disposable project and version ledger."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from test_temp import managed_temp_dir

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "src" / "modelledger_agent.py"
sys.path.insert(0, str(CLI.parent))

from ledger_core import Container
from modelledger_agent import AgentWorkspace, WorkspaceError
from rhino_adapter import RhinoAdapter
from workspace_store import LEGACY_ZONES, WorkspaceStore, read_json, write_json


class LocalFixtureAdapter:
    def containers(self, snapshot):
        return [Container("facade", "立面", "立面")]


def verify(port, *, keep=False):
    with managed_temp_dir("verify_agent", keep=keep) as root:
        _verify(port, root)


def _verify(port, root):
    offline_port = 1
    model_id = f"m_{uuid4().hex}"

    def cli(*args, expected=0, use_port=offline_port):
        command = [sys.executable, "-B", str(CLI), "--workspace", str(root),
                   "--port", str(use_port), *args]
        process = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=60)
        assert process.returncode == expected and not process.stderr, (command, process)
        decoded = json.loads(process.stdout)
        assert decoded["ok"] == (expected == 0), decoded
        return decoded["result" if expected == 0 else "error"]

    cli("project-init", "--name", "临时项目")
    legacy = WorkspaceStore(root)
    project_path = root / ".modelledger" / "project.json"
    old_project = read_json(project_path)
    old_project["zones"] = LEGACY_ZONES
    del old_project["scripts"]
    write_json(project_path, old_project)
    before_issues = project_path.read_bytes()
    assert cli("context")["issues"]["total"] == 0
    issue = cli("issue-create", "--title", "立面版本核对", "--body", "比较入口和立面", "--author", "Sol")
    assert issue["status"] == "open" and issue["issue_id"] == "0001"
    assert cli("issue-diff", "0001")["status"] == "needs_reference"
    cli("issue-create", "--title", "第二条", "--body", "演示分页", "--author", "Sol")
    assert cli("issue-list", "--limit", "1")["next_offset"] == 1
    assert cli("issue-list", "--limit", "1", "--offset", "1")["items"][0]["issue_id"] == "0002"
    assert cli("issue-list", "--limit", "0", expected=1)["code"] == "invalid"
    assert cli("issue-show", expected=2)["code"] == "invalid_arguments"
    assert project_path.read_bytes() == before_issues and legacy.workspace_summary()["name"] == "临时项目"
    print("议题创建、分页、JSON 错误与既有项目读取通过")

    samples = ROOT / "数据" / "public" / "exp01_local_layer_restore"
    rel_path = "模型/立面.3dm"
    working = root / rel_path
    shutil.copyfile(samples / "V1.3dm", working)
    adapter = RhinoAdapter(port) if port else LocalFixtureAdapter()
    with legacy._locked() as project:
        ledger = legacy._ledger(model_id, adapter)
        ledger.init(working, "Sol", "原版本备注")
        shutil.copyfile(samples / "V2.3dm", working)
        ledger.record(working, "Sol", "version-test", "第二版备注")
        tracking = {"model_id": model_id, "rel_path": rel_path}
        project["models"][model_id] = tracking
        legacy._save(project)
    versions = cli("model-versions", model_id, "--limit", "1")
    assert versions["head_version"] == "v2" and versions["versions"]["items"][0]["message"] == "原版本备注"
    checkout = ledger.checkout("Sol", "立面")
    ctx = cli("context", "--limit", "1")
    assert ctx["models"]["items"][0] == {**tracking, "head_version": "v2"}
    assert ctx["active_checkouts"]["items"][0]["checkout_id"] == checkout["checkout_id"]
    reference = ("issue-reference", "0001", "--model-id", model_id, "--old-version", "v1", "--new-version")
    assert cli(*reference, "working", expected=1)["code"] == "invalid_reference"
    r1 = cli(*reference, "v2", "--layer", "立面")
    assert r1["reference_id"] == "r1" and r1["old_sha256"] != r1["new_sha256"]
    review = ("issue-review", "0001", "--author", "Sol", "--request-id", "review-key", "--body")
    with ThreadPoolExecutor(max_workers=6) as workers:
        comments = list(workers.map(lambda _: cli(*review, "原样重试"), range(12)))
    assert all(comment == comments[0] for comment in comments)
    assert comments[0]["reference_id"] == "r1" and comments[0]["comment_id"] == "c1"
    assert cli(*review, "改写重试", expected=1)["code"] == "request_conflict"
    r2 = cli(*reference, "v1")
    assert r2["reference_id"] == "r2"
    assert cli(*review, "原样重试") == comments[0]
    second_review = cli("issue-review", "0001", "--author", "Sol", "--body", "回看初次比较",
                        "--request-id", "old-reference-review", "--reference", "r1")
    assert second_review["reference_id"] == "r1" and second_review["comment_id"] == "c2"
    ledger.release("Sol", checkout["checkout_id"])
    shutil.copyfile(samples / "V2_renamed.3dm", working)
    ledger.record(working, "Sol", "version-test-3", "第三版备注")
    assert cli("model-versions", model_id)["head_version"] == "v3"
    current = cli("issue-show", "0001")
    assert current["comments"]["items"] == [comments[0], second_review]
    assert current["references"]["items"] == [r1, r2]
    print("模型定位、活动签出、不可变引用与 12 次并发审阅重试通过")

    assert cli("issue-diff", "0001")["required"] == "layer"
    assert cli("issue-diff", "0001", "--reference", "r1", expected=1)["code"] == "rhino_offline"
    assert cli("issue-diff", "0001", "--reference", "r9", expected=1)["code"] == "invalid_reference"
    if port:
        changed = cli("issue-diff", "0001", "--reference", "r1", use_port=port)
        assert changed["status"] == "changed" and changed["diff"]["counts"]["modified"] == 1
        unchanged = cli("issue-diff", "0001", "--layer", "立面", use_port=port)
        assert unchanged["status"] == "no_difference"
        bad_selector = cli("issue-diff", "0001", "--layer", "无此图层", expected=1, use_port=port)
        assert bad_selector["code"] == "invalid_reference"
        print("真实 Rhino 单层差异、无差异与无效图层通过")
    else:
        sample = {"source_units": "mm", "target_units": "mm", "block_dependencies": [],
                  "layer": {"old": {"name": "立面"}, "new": {"name": "立面"}},
                  "counts": {"unchanged": 2}}
        with patch.object(AgentWorkspace, "_online"), patch.object(RhinoAdapter, "workbench") as compare:
            api = AgentWorkspace(root)
            compare.return_value = sample
            result = api.issue_diff("0001", "r2", "立面")
            assert result["status"] == "no_difference" and result["scope"] == "single_layer"
            assert compare.call_args.kwargs["report_invalid_layer"] is True
            compare.return_value = {**sample, "counts": {"modified": 1}}
            assert api.issue_diff("0001", "r1", None)["status"] == "changed"
            compare.return_value = {"invalid_layer": "无此图层"}
            try:
                api.issue_diff("0001", "r2", "无此图层")
            except WorkspaceError as exc:
                assert exc.code == "INVALID_REFERENCE"
            else:
                raise AssertionError("无效图层应报错")
        print("使用模拟宿主响应验证单层差异状态、无差异与无效图层")
    snapshot = Path(versions["versions"]["items"][0]["snapshot"])
    with snapshot.open("ab") as stream:
        stream.write(b"tampered")
    assert cli("issue-diff", "0001", "--reference", "r1", expected=1)["code"] == "invalid_reference"
    print("离线、错误引用和快照摘要校验通过")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rhino-port", type=int)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    verify(args.rhino_port, keep=args.keep_temp)
