"""Run the official Rhino stdio router with ModelLedger protection per slot."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

if __package__:
    from .rhino_mcp import READ, EXTRA, NOTE, add_note, content
    from .rhino_recovery import ARCHIVE, Recovery, HOST, run, recovery_enabled
else:
    from rhino_mcp import READ, EXTRA, NOTE, add_note, content
    from rhino_recovery import ARCHIVE, Recovery, HOST, run, recovery_enabled

PASS = READ | {"list_slots", "spawn_slot", "ask_user", "zoom_to_layer", "zoom_to_object",
               "set_selection", "set_camera"}
POLICY = ("接管开启时 ModelLedger 为已登记模型建立临时检查点，正式提交须用户明确要求。禁止隐藏旧图层或对象来备份版本。"
          "替换前核实范围，保留无关对象。正常显隐请单独操作。"
          "ledger_status 的 since 传上次核对版本，review_required=false 时免查该段检查点差异。")
HIDE = re.compile(r"\b(?:IsVisible|Visible)\s*=\s*(?:false|0)\b|"
                  r"\b(?:Hide(?:Objects?|Layer)?|SetPersistentVisibility|LayerVisible|"
                  r"SetVisible)\s*\([^)\n]*(?:false|0)\b|\bHide(?:Objects?|Layer)?\s*\("
                  r"|(?:^|[\s\"'])[-_]*Hide\b|[-_]*Layer\s+[-_]*Off\b", re.I)
CREATE = re.compile(r"\.(?:Add\w*|Duplicate\w*|Copy\w*|Replace|ModifyAttributes)\s*\("
                    r"|\b(?:AddLayer|CopyObjects?|AddMesh|Bake|Import)\b", re.I)


def check_script(name, args):
    if name not in {"run_python", "run_csharp", "run_command"}:
        return
    code = "\n".join(str(v) for k, v in args.items() if k != "slot")
    if HIDE.search(code) and (CREATE.search(code) or ARCHIVE.search(code)):
        raise ValueError("已拦截隐藏与建模混用或隐藏旧版的请求。"+POLICY)


def project_for(filename):
    if not filename:
        return None
    path = Path(filename).resolve()
    if ".modelledger" in (part.casefold() for part in path.parts):
        raise ValueError("禁止编辑 ModelLedger 内部存档")
    for parent in path.parents:
        if (parent / ".modelledger" / "project.json").is_file():
            return parent
    return None


def send(message):
    print(json.dumps(message, ensure_ascii=True), flush=True)


class Upstream:
    def __init__(self, exe):
        self.proc = subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def __call__(self, msg):
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        self.proc.stdin.flush()
        if "id" not in msg:
            return
        for line in self.proc.stdout:
            reply = json.loads(line)
            if "method" in reply:
                if "id" in reply:
                    raise RuntimeError("Unsupported router callback")
                send(reply)
            elif reply.get("id") == msg["id"]:
                return reply
        raise RuntimeError("Rhino Router 已断开，写操作不会自动重试")

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            if self.proc.poll() is None:
                raise
        self.proc.wait(timeout=10)


class Router:
    def __init__(self, upstream, owner):
        self.upstream = upstream
        self.owner = owner
        self.session = uuid4().hex
        self.sent = set()

    def slot(self, requested):
        reply = self.upstream({"jsonrpc": "2.0", "id": "slots-"+uuid4().hex, "method": "tools/call",
                               "params": {"name": "list_slots", "arguments": {}}})
        rows = json.loads(reply["result"]["content"][0]["text"])["payload"]
        matches = [row for row in rows if requested is None or row["slotId"] == requested]
        if len(matches) != 1:
            raise ValueError("请用 list_slots 确认并指定唯一的 Rhino slot")
        row = matches[0]
        port = int(row["port"])
        if not 1 <= port <= 65535:
            raise ValueError("invalid Rhino port")
        doc = run(port, HOST, {})
        if doc[0] != row["pid"]:
            raise ValueError("Rhino 进程已变更，拒绝转发")
        return row["slotId"], port, doc

    def handle(self, msg):
        method = msg["method"]
        if method == "tools/list":
            reply = self.upstream(msg)
            tools = reply["result"]["tools"]
            for i, tool in enumerate(tools):
                if tool["name"] not in PASS:
                    tools[i] = tool = add_note(tool)
                    tool["description"] = POLICY + " " + tool.get("description", "")
            for tool in deepcopy(EXTRA):
                tool["inputSchema"]["properties"]["slot"] = {"type": "string"}
                tools.append(tool)
            return reply
        if method != "tools/call":
            if method not in {"initialize", "ping", "logging/setLevel", "resources/list", "prompts/list",
                              "resources/templates/list"} and not method.startswith("notifications/"):
                raise ValueError("Unknown method")
            return self.upstream(msg)
        name = msg["params"]["name"]
        args = msg["params"]["arguments"] = msg["params"].get("arguments") or {}
        note = args.pop(NOTE, None)  # never forwarded, and not part of the script check
        if name in PASS:
            return self.upstream(msg)
        slot, port, doc = self.slot(args.get("slot"))
        args["slot"] = slot
        root = project_for(doc[2])
        guard = Recovery(root, port, self.owner, self.session, idle=0) if root else None
        base = {"jsonrpc": "2.0", "id": msg["id"]}
        if name in ("ledger_status", "ledger_finish"):
            data = {"slot": slot, "enabled": recovery_enabled(), "registered": False,
                    "document": doc[2], "policy": POLICY}
            if guard:
                with guard.store._locked() as project:
                    rel = Path(doc[2]).resolve().relative_to(root).as_posix()
                    row = guard.store._registered(project["models"], rel)
                    data["registered"] = bool(row)
                    if row and name == "ledger_status" and not args.get("id"):
                        data.update(guard._ledger(row["model_id"]).display_summary(args.get("since")))
                        return dict(base, result={"content": [content(guard.checked_status(data))]})
                if name == "ledger_finish":
                    group = guard.finish(confirm=args.get("confirm"), park=args.get("park"))
                else:
                    group = guard.status(args.get("id"))
                data["workspace_group"] = {k: group[k] for k in
                    ("id", "status", "owner", "version", "error", "doc") if k in group}
            return dict(base, result={"content": [content(data)]})
        if name == "save_doc":
            target = Path(args["path"]).resolve()
            if project_for(target) and (not doc[2] or target != Path(doc[2]).resolve()):
                raise ValueError("请从对应工作文件保存，禁止跨文档写入受管目录")
        if msg["id"] in self.sent:
            raise ValueError("重复写请求，未重新执行")
        if guard and recovery_enabled():
            check_script(name, args)

        def invoke():
            if run(port, HOST, {}) != doc:
                raise ValueError("Rhino 文档已切换")
            self.sent.add(msg["id"])
            return self.upstream(msg)
        if guard:
            reply, report = guard.edit(name, msg["id"], invoke, expected_doc=doc, note=note)
            if report.get("more_hidden") and (len(report["layers"]) > 1 or
                    any(ARCHIVE.search(k) for k in report["more_hidden"])):
                report["error"] = "调用已执行，疑似隐藏备份，请核对并处理后再保存。不要重复执行。"
        else:
            reply, report = invoke(), {"status": "unmanaged"}
        reply = reply or base
        if "error" in reply:
            error = reply["error"]
            error["data"] = {"modelledger": report, "upstream": error.get("data")}
        else:
            result = reply.setdefault("result", {})
            result.setdefault("content", []).append(content({"modelledger": report}))
            if "error" in report or report.get("edit") == "error":
                result["isError"] = True
        return reply


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--router", type=Path)
    parser.add_argument("--owner", default="MCP")
    args = parser.parse_args()
    exe = args.router or Path(os.environ["APPDATA"]) / "McNeel/Rhinoceros/ai/bin/rhino-mcp-router.exe"
    upstream = Upstream(exe)
    server = Router(upstream, args.owner)
    try:
        for line in sys.stdin.buffer:
            msg = {}
            try:
                msg = json.loads(line)
                reply = server.handle(msg)
                if "id" in msg:
                    send(reply)
            except Exception as exc:
                if isinstance(msg, dict) and "id" in msg:
                    send({"jsonrpc": "2.0", "id": msg["id"],
                          "error": {"code": -32603, "message": str(exc)}})
                else:
                    print(str(exc), file=sys.stderr)
    finally:
        upstream.close()


if __name__ == "__main__":
    main()
