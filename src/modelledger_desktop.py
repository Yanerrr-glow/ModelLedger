"""Windowless desktop launcher for ModelLedger bound to the app browser window."""

import argparse
import ctypes
from ctypes import wintypes
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import webbrowser

if __package__:
    from .modelledger_paths import SOURCE_CHECKOUT, state_directory
    from .modelledger_ui import Handler, Workbench
else:
    from modelledger_paths import SOURCE_CHECKOUT, state_directory
    from modelledger_ui import Handler, Workbench


STATE_DIR = state_directory()
INSTANCE_FILE = STATE_DIR / "desktop_instance.json"
PROFILE_DIR = STATE_DIR / "app_browser_profile"
LOG_FILE = STATE_DIR / "desktop_launcher.log"
WINDOWS_LAUNCHER = SOURCE_CHECKOUT / "ModelLedger.exe" if SOURCE_CHECKOUT else None
APP_STARTUP_TIMEOUT = 8.0
TAB_STARTUP_TIMEOUT = 5.0
EXPLORER_DISPATCH_TIMEOUT = 3.0
TOKEN_QUERY = 0x0008
TOKEN_INTEGRITY_LEVEL = 25
MEDIUM_INTEGRITY_RID = 0x2000
LOW_INTEGRITY_HELP = (
    "当前启动器以低完整性运行（可能继承了目录的 Low Mandatory Level）。"
    + ("请在宿主机的项目根目录运行 icacls ModelLedger.exe /setintegritylevel Medium，然后重新启动。"
       if WINDOWS_LAUNCHER else "请从普通用户会话重新启动 ModelLedger。")
)
BROWSER_PATHS = {
    "chrome": Path("Google/Chrome/Application/chrome.exe"),
    "edge": Path("Microsoft/Edge/Application/msedge.exe"),
}


def log_line(message):
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def get_current_integrity_rid():
    if os.name != "nt":
        return None

    try:
        kernel = ctypes.WinDLL("kernel32")
        security = ctypes.WinDLL("advapi32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        security.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        security.GetTokenInformation.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
        )
        security.GetSidSubAuthorityCount.argtypes = (ctypes.c_void_p,)
        security.GetSidSubAuthorityCount.restype = ctypes.POINTER(wintypes.BYTE)
        security.GetSidSubAuthority.argtypes = (ctypes.c_void_p, wintypes.DWORD)
        security.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

        token = wintypes.HANDLE()
        if not security.OpenProcessToken(kernel.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            size = wintypes.DWORD()
            security.GetTokenInformation(token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
            if size.value < ctypes.sizeof(ctypes.c_void_p):
                return None
            buffer = ctypes.create_string_buffer(size.value)
            if not security.GetTokenInformation(token, TOKEN_INTEGRITY_LEVEL, buffer, size.value, ctypes.byref(size)):
                return None

            # TOKEN_MANDATORY_LABEL starts with the SID pointer.
            sid = ctypes.c_void_p.from_buffer(buffer).value
            if not sid:
                return None
            count = security.GetSidSubAuthorityCount(sid)
            if not count or not count[0]:
                return None
            rid = security.GetSidSubAuthority(sid, count[0] - 1)
            return rid[0] if rid else None
        finally:
            kernel.CloseHandle(token)
    except (AttributeError, OSError, ValueError):
        return None


def show_error_dialog(message):
    log_line(f"ERROR: {message}")
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(None, str(message), "ModelLedger 启动失败", 0x10)
        except Exception:
            pass


def find_free_port(start_port=18765, max_attempts=50):
    for offset in range(max_attempts):
        port = start_port + offset
        if port > 65535:
            break
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"未能从端口 {start_port} 起找到可用的本地监听端口。")


def probe_server_health(url, timeout=1.5):
    req = Request(f"{url.rstrip('/')}/api/health", method="GET")
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=timeout) as resp:
            data = json.load(resp)
            return bool(data and data.get("ok"))
    except Exception:
        return False


def find_app_browsers():
    roots = [Path(os.environ[key]) for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
             if os.environ.get(key)]
    for name, relative_path in BROWSER_PATHS.items():
        for root in roots:
            path = root / relative_path
            if path.is_file():
                yield name, path
                break


def read_running_instance():
    try:
        data = json.loads(INSTANCE_FILE.read_text(encoding="utf-8"))
        url = data.get("url")
        if isinstance(url, str) and url.startswith("http://127.0.0.1:") and probe_server_health(url, timeout=1.0):
            return data
    except Exception:
        pass
    return None


def write_instance(port, url, browser=None):
    INSTANCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": os.getpid(), "port": port, "url": url, "browser": browser, "started_at": time.time()}
    tmp = INSTANCE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, INSTANCE_FILE)


def clear_instance():
    try:
        if INSTANCE_FILE.is_file():
            data = json.loads(INSTANCE_FILE.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid():
                INSTANCE_FILE.unlink(missing_ok=True)
    except Exception:
        pass


class LifecycleTracker:
    """Tracks browser window pings/unload so the server exits cleanly when closed."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active_clients = {}
        self.seen_client = False
        self.last_bye_at = None
        self.last_activity_at = time.monotonic()

    def ping(self, client_id):
        now = time.monotonic()
        with self.lock:
            self.seen_client = True
            self.last_bye_at = None
            self.last_activity_at = now
            self.active_clients[client_id or "default"] = now

    def bye(self, client_id):
        now = time.monotonic()
        with self.lock:
            self.active_clients.pop(client_id or "default", None)
            if not self.active_clients:
                self.last_bye_at = now

    def has_seen_client(self):
        with self.lock:
            return self.seen_client

    def should_exit(self, *, browser_process_alive=False):
        now = time.monotonic()
        with self.lock:
            if not self.seen_client:
                return False
            if self.active_clients:
                # While the dedicated Chrome/Edge app process is still alive, NEVER
                # kill the server due to background tab timer throttling (Chrome
                # throttles setInterval after ~5 min in background).
                if browser_process_alive:
                    return False
                # Only in fallback (system default browser) mode, drop truly dead tabs
                # after a generous 10-minute inactivity window.
                stale = [cid for cid, ts in self.active_clients.items() if now - ts > 600.0]
                for cid in stale:
                    self.active_clients.pop(cid, None)
                if self.active_clients:
                    return False
            # Explicit window-close beacon (pagehide/beforeunload) with 2.5s grace
            # so F5 / Ctrl+R reloads seamlessly without killing the server.
            if self.last_bye_at is not None and (now - self.last_bye_at) >= 2.5:
                return True
            if not browser_process_alive and (now - self.last_activity_at) >= 600.0:
                return True
            return False


class DesktopHandler(Handler):
    def do_GET(self):
        if urlsplit(self.path).path == "/api/health":
            payload = self.server.workbench.health()
            payload["desktop_managed"] = True
            self.json_response(200, payload)
            return
        super().do_GET()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path in ("/api/desktop/ping", "/api/desktop/bye"):
            size = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(min(size, 4096)) if size > 0 else b""
            client_id = "default"
            if body:
                try:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("client_id"), str):
                        client_id = data["client_id"][:64]
                except Exception:
                    pass
            tracker = getattr(self.server, "lifecycle", None)
            if tracker is not None:
                if path == "/api/desktop/ping":
                    tracker.ping(client_id)
                else:
                    tracker.bye(client_id)
            self.json_response(200, {"ok": True})
            return
        super().do_POST()


def open_from_explorer(target, arguments=()):
    if os.name != "nt" or WINDOWS_LAUNCHER is None or not WINDOWS_LAUNCHER.is_file():
        return False

    command = [
        str(WINDOWS_LAUNCHER),
        "--desktop-open",
        str(target),
        subprocess.list2cmdline(arguments),
    ]
    try:
        result = subprocess.run(command, close_fds=True, timeout=EXPLORER_DISPATCH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log_line(f"Explorer dispatch failed: {exc}")
        return False
    if result.returncode != 0:
        log_line(f"Explorer dispatch failed (exit=0x{result.returncode & 0xffffffff:08X}): {target}")
        return False
    log_line(f"Explorer accepted browser dispatch: {target}")
    return True


def launch_browser(args):
    if open_from_explorer(args[0], args[1:]):
        return None
    log_line(f"Opening browser directly: {args[0]}")
    return subprocess.Popen(args, close_fds=True)


def launch_browser_app(browser_name, browser_exe, url):
    profile = PROFILE_DIR if browser_name == "chrome" else PROFILE_DIR.with_name("app_browser_profile_edge")
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        str(browser_exe),
        f"--user-data-dir={profile}",
        f"--app={url}",
        "--window-size=1360,860",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-background-timer-throttling",
        "--no-service-autorun",
        "--disable-extensions",
    ]
    return launch_browser(args)


def wait_for_browser(lifecycle, proc, timeout):
    if lifecycle is None:
        if proc is None:
            return True
        try:
            return proc.wait(timeout=1.0) == 0
        except subprocess.TimeoutExpired:
            return True

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lifecycle.has_seen_client():
            return True
        # A successful process exit can mean an existing browser received the URL.
        if proc is not None and proc.poll() not in (None, 0):
            break
        time.sleep(0.1)
    return lifecycle.has_seen_client()


def open_app_window(url, *, lifecycle=None, preferred=None):
    browsers = dict(find_app_browsers())
    modes = [*browsers, *(f"{name}-tab" for name in browsers), "default"]
    if preferred in modes:
        modes.remove(preferred)
        modes.insert(0, preferred)

    for mode in modes:
        app_window = mode in browsers
        proc = None
        try:
            log_line(f"Opening workbench via {mode}: {url}")
            if app_window:
                proc = launch_browser_app(mode, browsers[mode], url)
            elif mode == "default":
                if not open_from_explorer(url) and not webbrowser.open(url):
                    log_line("The system default browser rejected the launch request.")
                    continue
            else:
                exe = browsers[mode.removesuffix("-tab")]
                proc = launch_browser([str(exe), url])
        except (OSError, webbrowser.Error) as exc:
            log_line(f"{mode} launch failed: {exc}")
            continue

        timeout = APP_STARTUP_TIMEOUT if app_window else TAB_STARTUP_TIMEOUT
        if wait_for_browser(lifecycle, proc, timeout):
            return proc if app_window else None, mode

        code = proc.poll() if proc is not None else None
        exit_text = f"{code} (0x{code & 0xffffffff:08X})" if code is not None else "unobserved"
        log_line(f"No workbench heartbeat via {mode} (process exit={exit_text}).")
        if app_window and proc is not None and code is None:
            # Only stop the dedicated process created for ModelLedger. A regular browser
            # may contain other tabs or have forwarded the request to an existing process.
            try:
                proc.terminate()
            except OSError as exc:
                log_line(f"Could not close the failed {mode} app window: {exc}")

    return None, None


def show_manual_browser_window(url, lifecycle, *, integrity_rid=None):
    log_line(f"Browser launch did not reach the workbench. Waiting for manual access at {url}")
    low_integrity = integrity_rid is not None and integrity_rid < MEDIUM_INTEGRITY_RID
    if low_integrity:
        log_line(LOW_INTEGRITY_HELP)

    try:
        import tkinter as tk
        from tkinter import ttk

        window = tk.Tk()
    except Exception as exc:
        log_line(f"Could not create the browser recovery window: {exc}")
        if os.name == "nt":
            message = f"工作台服务已启动。请在浏览器打开以下地址，加载完成后再关闭此提示。\n\n{url}"
            if low_integrity:
                message += f"\n\n{LOW_INTEGRITY_HELP}"
            ctypes.windll.user32.MessageBoxW(
                None, message, "打开 ModelLedger 工作台", 0x40,
            )
        return

    window.title("打开 ModelLedger 工作台")
    window.resizable(False, False)
    content = ttk.Frame(window, padding=20)
    content.pack(fill="both", expand=True)
    ttk.Label(content, text="工作台服务已启动。请复制地址，在已打开的浏览器中访问。").pack(anchor="w")
    if low_integrity:
        ttk.Label(content, text=LOW_INTEGRITY_HELP, wraplength=350).pack(anchor="w", pady=(8, 0))
    address = ttk.Entry(content, width=52)
    address.insert(0, url)
    address.configure(state="readonly")
    address.pack(fill="x", pady=(10, 14))
    buttons = ttk.Frame(content)
    buttons.pack(anchor="e")

    def copy_address():
        window.clipboard_clear()
        window.clipboard_append(url)
        copy_button.configure(text="已复制")

    def close_when_ready():
        if lifecycle.has_seen_client():
            window.destroy()
        else:
            window.after(250, close_when_ready)

    copy_button = ttk.Button(buttons, text="复制地址", command=copy_address)
    copy_button.pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="关闭工作台", command=window.destroy).pack(side="left")
    window.after(250, close_when_ready)
    window.mainloop()


def run_desktop(port=18765, rhino_port=10500, workspace=None, state_file=None):
    integrity_rid = get_current_integrity_rid()
    if integrity_rid is not None:
        log_line(f"ModelLedger Python integrity RID=0x{integrity_rid:04X} (pid={os.getpid()}).")
    existing = read_running_instance()
    if existing is not None:
        log_line(f"Reusing running instance at {existing['url']}")
        if existing.get("browser") not in (None, "manual"):
            open_app_window(existing["url"], preferred=existing["browser"])
        return 0

    chosen_port = find_free_port(port)
    url = f"http://127.0.0.1:{chosen_port}"
    resolved_state = (Path(state_file) if state_file else (STATE_DIR / "ui_recent_repos.json")).resolve()
    resolved_ws = str(Path(workspace).resolve()) if workspace else None

    workbench = Workbench(rhino_port, resolved_state, None, resolved_ws)
    server = ThreadingHTTPServer(("127.0.0.1", chosen_port), DesktopHandler)
    server.workbench = workbench
    lifecycle = LifecycleTracker()
    server.lifecycle = lifecycle

    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
    server_thread.start()

    try:
        write_instance(chosen_port, url)
        log_line(f"Started ModelLedger desktop server at {url} (pid={os.getpid()})")
        proc, browser = open_app_window(url, lifecycle=lifecycle)
        write_instance(chosen_port, url, browser or "manual")
        if browser is None:
            show_manual_browser_window(url, lifecycle, integrity_rid=integrity_rid)
            if not lifecycle.has_seen_client():
                return 0
            write_instance(chosen_port, url, "default")
        log_line(f"Workbench page connected via {browser or 'manual'}: {url}")

        while server_thread.is_alive():
            browser_alive = proc is not None and proc.poll() is None
            if lifecycle.should_exit(browser_process_alive=browser_alive):
                log_line("Browser window closed (lifecycle signal), shutting down server.")
                break
            time.sleep(0.4)
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        clear_instance()
        log_line("Server stopped cleanly.")
    return 0


def main():
    parser = argparse.ArgumentParser(description="ModelLedger 无命令行桌面启动器")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--rhino-port", type=int, default=10500)
    parser.add_argument("--workspace", help="默认打开的项目工作空间目录")
    parser.add_argument("--state-file", help="最近打开记录文件路径")
    args = parser.parse_args()
    try:
        sys.exit(run_desktop(args.port, args.rhino_port, args.workspace, args.state_file))
    except Exception as exc:
        show_error_dialog(f"无法启动 ModelLedger：\n\n{exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
