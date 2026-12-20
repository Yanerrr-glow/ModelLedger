"""Run a local script in the Rhino 8 process listening on the given port."""

import json
import logging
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


# This code runs on Rhino's executing thread, not in the HTTP client. A client
# timeout must not end the scope before Rhino actually finishes the request.
_INTERACTIVE_SCOPE = """
_ml_operation = run_request

def _ml_thread_policy():
    import sys
    if sys.platform != "win32":
        return None
    import ctypes as ct
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentThread.restype = ct.c_void_p
    thread = kernel.GetCurrentThread()
    policy = ct.c_uint32 * 3  # Version, ControlMask, StateMask
    get, set_info = kernel.GetThreadInformation, kernel.SetThreadInformation
    for function in (get, set_info):
        function.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_uint32]
        function.restype = ct.c_int
    def apply(function, state):
        # ThreadPowerThrottling = 3, EXECUTION_SPEED = 1.
        if not function(thread, 3, ct.byref(state), ct.sizeof(state)):
            raise ct.WinError(ct.get_last_error())
    previous = policy(1, 0, 0)
    apply(get, previous)
    if tuple(previous) != (1, 0, 0):
        return None  # Preserve any explicit or unrecognized host policy.
    def restore():
        apply(set_info, previous)
    apply(set_info, policy(1, 1, 0))
    return restore

def run_request(request):
    global _ml_qos_warning
    try:
        restore = _ml_thread_policy()
    except Exception as exc:
        _ml_qos_warning = "unavailable: " + str(exc)
        restore = None
    try:
        return _ml_operation(request)
    finally:
        if restore is not None:
            try:
                restore()
            except Exception as exc:
                _ml_qos_warning = "restore failed: " + str(exc)
                print("ModelLedger thread policy " + _ml_qos_warning)
"""


def interactive_source(source):
    return source + "\n" + _INTERACTIVE_SCOPE


def run(port, source, request, *, timeout=120):
    script = source + f"""
import json as _json
import traceback as _traceback
_ml_qos_warning = None
try:
    _result = {{"ok": True, "result": run_request(_json.loads({json.dumps(request, ensure_ascii=True)!r}))}}
except Exception:
    _result = {{"ok": False, "error": _traceback.format_exc()}}
if _ml_qos_warning:
    _result["thread_policy_warning"] = _ml_qos_warning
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
                    if envelope.get("thread_policy_warning"):
                        logging.getLogger(__name__).warning("Rhino thread policy %s", envelope["thread_policy_warning"])
                    if not envelope["ok"]:
                        raise RuntimeError(envelope["error"].rstrip())
                    return envelope["result"]
    raise RuntimeError(f"Rhino MCP returned no experiment result: {reply}")
