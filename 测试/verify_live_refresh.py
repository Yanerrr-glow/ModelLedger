"""Automatic reconnection and automatic display of new checkpoints in real Chromium DOM."""
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import subprocess
from threading import Thread
from unittest.mock import patch

from verify_pending_browser import Adapter
from ledger_core import Ledger
from modelledger_ui import Handler, Workbench
from rhino_preview import probe_rhino
from test_temp import managed_temp_dir
from workspace_store import WorkspaceStore


MODEL = "m_" + "a" * 32
CHECK = """
import {openFileDetail} from "./js/file-detail.js";
const visible = id => document.getElementById(id).getClientRects().length > 0;
const check = (condition, step) => { if (!condition) throw Error(step); };
const sleep = ms => new Promise(done => setTimeout(done, ms));
const until = async (condition, step) => {
  for (let i = 0; i < 100; i++) { if (condition()) return; await sleep(100); }
  throw Error(step);
};
// Consecutive checkpoints can be folded in the tree, so count versions behind it.
const rows = () => state.detailData.status.versions.length;
try {
  await bootstrap();
  check(visible("filesBannerOffline") && !visible("filesBannerStarting"), "offline first");
  const probes = async () => (await fetch("/test/probes")).text();
  const settled = await probes();
  await sleep(4000);
  check(await probes() === settled, "closed port is not polled");
  await fetch("/test/start-rhino");
  filesBannerRetryBtn.click();
  await until(() => visible("filesBannerStarting"), "starting notice");
  check(filesBannerRetryBtn.disabled, "busy button");
  await until(() => state.health.rhino_online, "one click connects");
  check(!visible("filesOfflineBanner") && rhinoStatusBtn.innerText.includes("已连接"), "connected");

  await fetch("/test/stall");
  filesBannerRetryBtn.click();
  await until(() => visible("filesBannerStarting"), "wait again");
  await sleep(40000);
  check(visible("filesBannerTimeout") && !visible("filesBannerStarting") && !visible("filesBannerOffline")
    && rhinoStatusBtn.innerText.includes("超时") && !filesBannerRetryBtn.disabled, "bounded retry timeout");
  const stopped = await probes();
  await sleep(5000);
  check(await probes() === stopped, "no further probes after timeout");
  await fetch("/test/start-rhino");
  filesBannerRetryBtn.click();
  await until(() => visible("filesBannerStarting") && !visible("filesBannerTimeout"), "manual retry resets timeout");
  await until(() => state.health.rhino_online && !visible("filesOfflineBanner"), "manual retry connects");

  await openFileDetail("模型/a.3dm", "model");
  check(rows() === 1 && state.selectedVersionId === "v1", "one version");
  const before = state.detailData;
  await sleep(6000);
  check(state.detailData === before, "unchanged page is left alone");
  await fetch("/test/save");
  await until(() => rows() === 2, "new checkpoint appears");
  check(dom.tmVersionList.innerText.includes("v1.1"), "checkpoint is visible in the tree");
  check(state.selectedVersionId === "v1", "selection kept");

  const note = document.createElement("input");
  dom.detailTrackedModel.append(note);
  note.focus();
  note.value = "typing";
  await fetch("/test/save");
  await sleep(6000);
  check(rows() === 2 && document.activeElement === note && note.value === "typing", "typing is not interrupted");
  note.blur();
  await until(() => rows() === 3, "refresh resumes");
  mkdirModal.classList.remove("hidden");
  await fetch("/test/save");
  await sleep(6000);
  check(rows() === 3, "dialogs pause refresh");
  mkdirModal.classList.add("hidden");
  await until(() => rows() === 4, "refresh after dialog");
  document.body.dataset.result = "pass";
} catch (e) { document.body.dataset.result = String(e); }
"""


class TestHandler(Handler):
    def do_GET(self):
        if self.path == "/test/probes":
            return self.reply(200, str(self.server.probes).encode(), "text/plain")
        if self.path in ("/test/start-rhino", "/test/stall"):
            self.server.started = self.server.probes if self.path == "/test/start-rhino" else float("inf")
            return self.reply(200, b"ok", "text/plain")
        if self.path == "/test/save":
            self.server.save()
            return self.reply(200, b"ok", "text/plain")
        super().do_GET()

    def reply(self, status, content, content_type):
        if self.path == "/app.js":
            assert content.count(b"  bootstrap();") == 1
            content = content.replace(b"  bootstrap();", CHECK.encode())
        super().reply(status, content, content_type)

    def log_message(self, *args):
        pass


def verify_probe():
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        port = busy.getsockname()[1]
        assert probe_rhino(port) == {"online": False}
        busy.listen()
        with patch("rhino_preview.run", side_effect=RuntimeError("empty")):
            assert probe_rhino(port) == {"online": False, "listening": True}


def verify(root):
    store = WorkspaceStore(root)
    store.init_workspace("Live demo")
    source = root / "模型/a.3dm"
    source.write_bytes(b"0")
    with store._locked() as project:
        ledger = Ledger(store._ledger(MODEL).root, Adapter(), storage="git")
        ledger.init(source, "tester", "initial")
        project["models"][MODEL] = dict(model_id=MODEL, rel_path="模型/a.3dm")
        store._save(project)

    def save():
        server.saves += 1
        source.write_bytes(str(server.saves).encode())
        ledger.checkpoint(source, "tester", f"request-{server.saves}", "手动保存", source="manual-save")

    def probe(port):
        server.probes += 1
        if server.started is None:
            return {"online": False}
        if server.probes - server.started < 4:
            return {"online": False, "listening": True}
        return {"online": True, "version": "8.36", "active_document": None, "modified": False}

    browser = os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome") or (
        "C:/Program Files/Google/Chrome/Application/chrome.exe")
    with ThreadingHTTPServer(("127.0.0.1", 0), TestHandler) as server, patch("modelledger_ui.probe_rhino", probe):
        server.probes = server.saves = 0
        server.started = None
        server.save = save
        server.workbench = Workbench(1, root / "recent.json", None, str(root))
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run([browser, "--headless", "--disable-gpu", "--no-first-run",
                                     "--disable-background-networking", "--user-data-dir=" + str(root / "profile"),
                                     "--virtual-time-budget=150000", "--dump-dom", f"http://127.0.0.1:{server.server_port}/"],
                                    capture_output=True, timeout=60, check=True)
            body = result.stdout.decode("utf8").partition("<body")[2]
            assert 'data-result="pass"' in body[:200], body[:250]
        finally:
            server.shutdown()
            thread.join()
            server.workbench.watcher.close()


if __name__ == "__main__":
    verify_probe()
    with managed_temp_dir("live-refresh") as temp, patch.object(Workbench, "remember_workspace", lambda *a, **k: None):
        verify(temp)
    print("PASS one-click connect, timeout, manual retry, live checkpoints, selection and typing kept")
