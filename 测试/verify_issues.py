"""Exercise the native workbench API and optional workspace issue.py interop."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import sys
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from test_temp import managed_temp_dir


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from modelledger_agent import AgentWorkspace
from modelledger_ui import Handler, Workbench
from workspace_common import write_json


def verify(root, tool):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.workbench = Workbench(1, root / "recent.json", None)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scenarios(root, server.server_port, tool)
        finally:
            server.shutdown()
            thread.join()


def scenarios(root, port, tool):
    base = f"http://127.0.0.1:{port}"

    def request(path, body=None, *, query=None, expected=200):
        url = base + path + ("?" + urlencode(query) if query else "")
        headers = {"Content-Type": "application/json"} if body is not None else {}
        payload = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        try:
            response = urlopen(Request(url, data=payload, headers=headers), timeout=12)
        except HTTPError as error:
            response = error
        with response:
            assert response.status == expected, (path, response.status, response.read())
            content = response.read()
            return json.loads(content) if path.startswith("/api/") else content.decode()

    def get(route, **extra):
        return request(f"/api/ws/issues/{route}", query={"ws": str(root), **extra})

    def post(route, expected=200, **extra):
        return request(f"/api/ws/issues/{route}", {"ws": str(root), **extra}, expected=expected)

    def workflow(action, *, expected=200, **fields):
        return post("workflow", expected, id="0001", action=action, fields=fields)

    def workspace_cli(*args):
        result = subprocess.run([sys.executable, "-B", str(tool), "-p", str(root), "--json", *args],
                                encoding="utf-8", capture_output=True, timeout=30)
        assert result.returncode == 0, (args, result.stderr, result.stdout)
        return json.loads(result.stdout)

    assert 'data-tab="issues"' in request("/") and "issueCreateForm" in request("/")
    assert "bindIssueEvents" in request("/js/issues.js")
    if tool:
        assert workspace_cli("new", "外部创建", "--by", "CLI")['id'] == "0001"
    else:
        assert post("create", title="只安装 ModelLedger", author="Tester", body="独立项目")['issue_id'] == "0001"
    assert request("/api/ws/open", {"root": str(root)})["workspace"]["issues_only"]
    assert get("list")["items"][0]["issue_id"] == "0001"
    assert "review-state" in get("list")["workflow"]

    current = workflow("hash")["hash"]
    workflow("revise", by="Tester", expect=current, body="#### 实施范围\r\n正文\r\n```md\n## 示例\n```")
    assert "#### 实施范围" in workflow("show", current=True)["text"]
    workflow("summary", expected=409, by="Tester", expect=current, body="过期提交")
    workflow("summary", by="Tester", expect=workflow("hash")["hash"], body="当前摘要")
    assert workflow("review-context")["summary_state"] == "有效"
    if tool:
        assert "摘要：最新" in workspace_cli("review-context", "0001")["text"]
        workspace_cli("comment", "0001", "P1-7 原审阅\n\n问题与验收两段", "--type", "review", "--basis", "方案", "--by", "CLI")
    else:
        workflow("comment", by="Tester", type="review", basis="方案", body="P1-7 原审阅\n\n问题与验收两段")
    workflow("review-state", by="Tester", entry="P1-7", state="已解决", basis="原验证通过")
    hidden = workflow("review-context")
    assert hidden["total_rows"] == 0 and hidden["terminal_rows"] == 1
    if tool:
        assert "P1-7" not in workspace_cli("review-context", "0001")["text"]
    workflow("comment", by="Tester", type="review", basis="新版本", body="P1-7 新审阅\n\n保留全文")
    assert "待回应" in workflow("review-context")["text"]
    assert "问题与验收两段" in workflow("history", entry="P1-7")["text"]

    long_review = "\n".join(f"P2-{i} 意见 {i}" for i in range(1, 35))
    workflow("comment", by="Tester", type="review", basis="新版本", body=long_review)
    first = workflow("review-context")
    pages = [first] + [workflow("review-context", page=str(page)) for page in range(2, first["total_pages"] + 1)]
    assert all(len(page["text"]) <= 3000 for page in pages)
    assert sum(len(re.findall(r"(?m)^- P2-\d+｜", page["text"])) for page in pages) == 34

    expect = workflow("hash")["hash"]
    assert workflow("compact", by="Tester", expect=expect, **{"dry-run": True})["changed"]
    assert workflow("hash")["hash"] == expect
    workflow("compact", by="Tester", expect=expect)
    assert "保留全文" in workflow("review-context", entry="P1-7")["text"]
    assert not workflow("compact", by="Tester", expect=workflow("hash")["hash"])["changed"]
    if tool:
        assert "保留全文" in workspace_cli("review-context", "0001", "--entry", "P1-7")["text"]

    workflow("revise", by="Tester", expect=workflow("hash")["hash"], body="#### 第二版\n正文")
    assert "实施范围" in workflow("history")["text"]
    workflow("revise", by="Tester", expect=workflow("hash")["hash"], body="#### 0. 布局\n正文", append=True)
    workflow("archive", by="Tester", keep="v4")
    current_issue = next((root / "issues" / "open").glob("0001-*.md"))
    raw = current_issue.read_text(encoding="utf-8")
    current_issue.write_text(raw.replace("## 方案", "## 0. 布局\n正文\n\n## 方案", 1), encoding="utf-8")
    expect = workflow("hash")["hash"]
    assert workflow("repair-layout", by="Tester", expect=expect, **{"dry-run": True})["changed"]
    assert workflow("hash")["hash"] == expect
    workflow("repair-layout", by="Tester", expect=expect)
    assert "\n## 0. 布局\n正文" not in current_issue.read_text(encoding="utf-8")
    assert "布局修复" in workflow("history")["text"]
    assert list((root / "temp" / "issue-backups" / "0001").glob("repair-layout-*/issue.md"))
    if tool:
        workspace_cli("decide", "0001", "维护者决定", "--by", "CLI")
    else:
        workflow("decide", by="Tester", body="维护者决定")
    workflow("close", expected=409, by="Tester")
    workflow("implement", by="Tester", decision="D1", files="fixture.md", body="记录改动")
    workflow("verify", by="Tester", impl="I1", cmd="验收命令", result="pass")
    workflow("verify", by="Tester", impl="I1", cmd="回归失败", result="fail")
    workflow("close", expected=409, by="Tester")
    workflow("verify", by="Tester", impl="I1", cmd="重跑通过", result="pass")
    workflow("decide", by="Tester", body="新的决定")
    workflow("close", expected=409, by="Tester")
    workflow("implement", by="Tester", decision="D2", files="fixture.md")
    workflow("verify", by="Tester", impl="I2", cmd="新决定通过", result="pass")
    if tool:
        workspace_cli("close", "0001", "--by", "CLI")
    else:
        workflow("close", by="Tester")
    assert get("list")["total"] == 0 and get("list", closed=1)["items"][0]["status"] == "closed"
    workflow("summary", by="Tester", expect=workflow("hash")["hash"], body="关闭后更新摘要")
    workflow("decide", expected=409, by="Tester", body="已关闭不可决定")
    assert workflow("reopen", by="Tester")["status"] == "implemented"
    if tool:
        assert workspace_cli("list")["items"][0]["id"] == "0001"
    print("工作台 HTTP、生命周期、分页、历史和双向互通通过" if tool else "工作台 HTTP、生命周期、分页和历史通过")

    AgentWorkspace(root).init_workspace("测试项目", False)
    old_file = root / ".modelledger" / "issues.json"
    created = "2026-12-01T01:00:00Z"
    reference = {"reference_id": "r1", "model_id": "旧模型", "old_version": "v1", "new_version": "v2",
                 "container": "立面", "created_at": created, "old_sha256": "a", "new_sha256": "b"}
    comment = {"comment_id": "c1", "author": "Old Author", "created_at": created, "body": "P1-1 原审阅",
               "reference_id": "r1", "requested_reference_id": "r1", "request_id": "old-review"}
    legacy = {"issue_id": "0001", "status": "open", "title": "旧议题", "body": "旧内容", "author": "Old Author",
              "created_at": created, "references": [reference], "comments": [comment]}
    write_json(old_file, {"schema": 1, "issues": {"0001": legacy}})
    original = old_file.read_bytes()
    assert get("list")["legacy_count"] == 1
    assert post("import")["mapping"] == post("import")["mapping"] == {"0001": "0002"}
    assert old_file.read_bytes() == original and get("list")["legacy_count"] == 0
    imported = get("show", id="0002")
    assert imported["created_at"] == created and imported["body"] == legacy["body"]
    assert imported["references"]["items"] == [reference] and imported["comments"]["items"] == [comment]

    def create_concurrently(n):
        title = f"并发创建 {n}"
        if tool and n % 2:
            return workspace_cli("new", title, "--by", "CLI")["id"]
        return post("create", title=title, author="测试", body="检查编号")["issue_id"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(pool.map(create_concurrently, range(10)))
    assert len(set(ids)) == 10 and min(ids) == "0003"
    print("旧议题导入可重试，模型引用与原审阅保全，并发编号通过")

    workspace = root / "registry"
    project = workspace / "项目" / "分类" / "样例"
    project.mkdir(parents=True)
    shared = {"ws": str(workspace)}
    seed = {"title": "测试后端访问", "author": "Tester", "body": "临时夹具"}
    central = post("create", **shared, **seed)
    selected = post("create", **shared, project="样例", **seed)
    assert central["path"].startswith("issues/_工作区/open/")
    assert selected["path"].startswith("项目/分类/样例/issues/open/")
    assert request("/api/ws/open", {"root": str(workspace)})["workspace"]["issues_only"]
    assert get("list", **shared)["project"] == "_工作区"
    assert get("show", **shared, project="分类/样例", id="1")["path"] == selected["path"]
    assert [row["project"] for row in get("projects", **shared)["items"]] == ["样例", "_工作区"]
    assert post("workflow", **shared, project="样例", id="0001", action="hash")["hash"] == selected["hash"]
    print("工作区与项目选择的 HTTP 列表、详情和工作流通过")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-issue", type=Path, help="可选的工作区 issue.py 路径，开启双向互通验收")
    args = parser.parse_args()
    with managed_temp_dir("verify_issues") as directory:
        verify(directory, args.workspace_issue.resolve() if args.workspace_issue else None)
