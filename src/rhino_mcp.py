"""Single-port stdio MCP front end for a local Rhino workspace."""

import argparse
import json
from pathlib import Path
import sys
from threading import Event, Thread
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

if __package__:
    from .rhino_recovery import Recovery
else:
    from rhino_recovery import Recovery

READ = {"get_commands", "get_context", "get_selection", "get_viewport_image", "list_objects",
        "g1_describe_component", "g1_get_canvas_graph", "g1_search_components"}
EXTRA = [
    {"name": "ledger_status", "description": "查询本工作空间最近一组或指定组的恢复点与存档结果",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"},
         "since": {"type": "string", "description": "上次已核对的版本号。review_required=false 时仅显隐或排序，无需再查图层差异。"}}}},
    {"name": "ledger_finish", "description": "结算检查点或重试存档。仅在人工确认中断现场后传 confirm 组 ID 重新捕获。",
     "inputSchema": {"type": "object", "properties": {"confirm": {"type": "string"},
         "park": {"type": "string", "description": "经人工核对后搁置失败组，保留副本，不再自动提交。传组 ID。"}}}},
]

NOTE = "ledger_note"
NOTE_SCHEMA = {"type": "string", "description":
               "用一句话告诉人这次改了什么，存为检查点说明。简明扼要，30 字以内，写“对象：动作与结果”，"
               "例如“P09 酒店：屋顶改为两级退台”。不写图层路径、编号、工具名，不写“修改模型”这类空话。"}


def add_note(tool):
    """Ask for a readable note on calls that can change the model."""
    name = tool["name"]
    if name in READ or name.startswith("g1_") or name in ("save_doc", "close_doc", "close_slot"):
        return tool
    schema = dict(tool.get("inputSchema") or {"type": "object"})
    schema["properties"] = {**schema.get("properties", {}), NOTE: NOTE_SCHEMA}
    schema["required"] = [*schema.get("required", []), NOTE]
    return dict(tool, inputSchema=schema)


def call(port, message):
    request = Request(f"http://127.0.0.1:{port}/", data=json.dumps(message).encode(),
                      headers={"Content-Type": "application/json", "Accept": "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=180) as response:
        return json.load(response)


def content(value):
    return {"type": "text", "text": json.dumps(value, ensure_ascii=False)}


class Server:
    def __init__(self, recovery):
        self.guard = recovery
        self.tools = {}
        self.dispatched = set()

    def list_tools(self):
        result = call(self.guard.port, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.tools = {t["name"]: t for t in result["result"]["tools"] if not t["name"].startswith("_")}
        return [*map(add_note, self.tools.values()), *EXTRA]

    def handle(self, message):
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        method = message["method"]
        params = message.get("params", {})
        if method == "initialize":
            version = params.get("protocolVersion")
            if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                version = "2025-06-18"
            return dict(reply, result={"protocolVersion": version, "capabilities": {"tools": {}},
                                       "serverInfo": {"name": "modelledger-rhino", "version": "0.1.0a2"}})
        if method == "ping":
            return dict(reply, result={})
        if method == "tools/list":
            return dict(reply, result={"tools": self.list_tools()})
        if method != "tools/call":
            return dict(reply, error={"code": -32601, "message": "Unknown method"})
        name = params["name"]
        args = params.get("arguments") or {}
        note = args.pop(NOTE, None)  # never forwarded to Rhino
        if name in ("ledger_status", "ledger_finish"):
            if name == "ledger_status" and args.get("since") and not args.get("id"):
                data = self.guard.display_status(args["since"])
                return dict(reply, result={"content": [content(data)]})
            data = (self.guard.status(args.get("id")) if name == "ledger_status"
                    else self.guard.finish(confirm=args.get("confirm"), park=args.get("park")))
            return dict(reply, result={"content": [content(data)]})
        if not self.tools:
            self.list_tools()
        if name not in self.tools:
            raise ValueError("Unknown Rhino tool")
        if name in READ:
            return call(self.guard.port, message)
        request_id = message["id"]
        if request_id in self.dispatched:
            raise ValueError("重复写请求，未重新执行。请用 ledger_status 核对结果")

        def invoke():
            self.dispatched.add(request_id)
            return call(self.guard.port, message)

        response, report = self.guard.edit(name, request_id, invoke, note=note)
        response = response or reply
        if "error" in response:
            response["error"]["data"] = {"modelledger": report, "upstream": response["error"].get("data")}
        else:
            result = response.setdefault("result", {})
            result.setdefault("content", []).append(content({"modelledger": report}))
            if "error" in report or report.get("edit") == "error":
                result["isError"] = True
        return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--port", default=10500, type=int)
    parser.add_argument("--owner", default="未知")
    parser.add_argument("--idle", default=90, type=int)
    args = parser.parse_args()
    if args.idle < 0 or not 1 <= args.port <= 65535:
        parser.error("invalid idle or port")
    guard = Recovery(args.workspace.resolve(), args.port, args.owner.strip() or "未知", uuid4().hex, args.idle)
    server = Server(guard)
    stop = Event()

    def settle_idle():
        while not stop.wait(2):
            try:
                guard.finish(idle=True, own=True)
            except Exception as exc:
                print(f"ModelLedger pending: {exc}", file=sys.stderr)
                stop.wait(30)

    worker = Thread(target=settle_idle, daemon=True)
    worker.start()
    try:
        for line in sys.stdin.buffer:
            message = None
            try:
                message = json.loads(line)
                if "id" not in message:
                    continue
                response = server.handle(message)
            except Exception as exc:
                response = {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                            "error": {"code": -32603, "message": str(exc)}}
            print(json.dumps(response, ensure_ascii=True), flush=True)
    finally:
        stop.set()
        worker.join()
        guard.finish(own=True)


if __name__ == "__main__":
    main()
