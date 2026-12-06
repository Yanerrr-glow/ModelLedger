"""Run a local script in the Rhino 8 process listening on the given port."""

import json
from threading import Lock
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener


RESULT_PREFIX = "MODELLEDGER_JSON "
_PORT_LOCKS_GUARD = Lock()
_PORT_LOCKS = {}


def _lock_for_port(port):
    with _PORT_LOCKS_GUARD:
        lock = _PORT_LOCKS.get(port)
        if lock is None:
            lock = Lock()
            _PORT_LOCKS[port] = lock
        return lock


class RhinoConnectionError(RuntimeError):
    pass


def run(port, source, request, *, timeout=120):
    script = source + f"""
import json as _json
import traceback as _traceback
try:
    _result = {{"ok": True, "result": run_request(_json.loads({json.dumps(request, ensure_ascii=True)!r}))}}
except Exception:
    _result = {{"ok": False, "error": _traceback.format_exc()}}
print({RESULT_PREFIX!r} + _json.dumps(_result, ensure_ascii=True, allow_nan=False))
"""
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "run_python", "arguments": {"script": script}},
    }
    http_request = Request(
        f"http://127.0.0.1:{port}/",
        data=json.dumps(message).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with _lock_for_port(port):
            with build_opener(ProxyHandler({})).open(http_request, timeout=timeout) as response:
                reply = json.load(response)
    except (URLError, OSError, ValueError) as exc:
        raise RhinoConnectionError(f"Rhino MCP localhost:{port}: {exc}") from exc

    result = reply.get("result", {})
    for item in result.get("content", []):
        raw = item.get("text")
        if not raw:
            continue
        try:
            envelope = json.loads(raw)
            payload = envelope.get("payload", envelope.get("message"))
        except (ValueError, AttributeError):
            payload = raw
        if isinstance(payload, str):
            for line in payload.splitlines():
                if line.startswith(RESULT_PREFIX):
                    envelope = json.loads(line[len(RESULT_PREFIX):])
                    if not envelope["ok"]:
                        raise RuntimeError(envelope["error"].rstrip())
                    return envelope["result"]
    raise RuntimeError(f"Rhino MCP returned no experiment result: {reply}")
