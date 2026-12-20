"""Offline workbench smoke test for recovery warnings in real Chromium DOM."""
import os
from pathlib import Path
import shutil
import subprocess
from threading import Thread
from unittest.mock import patch

from contract_suite import MappingAdapter
from ledger_core import Ledger
from modelledger_ui import Handler, ThreadingHTTPServer, Workbench
from test_temp import managed_temp_dir
from workspace_store import WorkspaceStore


class Adapter(MappingAdapter):
    def containers(self, path):
        return []


# Exercise the normal bootstrap, routes and renderers. Never open a real workspace.
CHECK = """
import {renderModelDetailOnlineState} from "./js/model-detail.js";
import {loadDirectory} from "./js/workspace-tree.js";
import {openFileDetail} from "./js/file-detail.js";
const visible = id => document.getElementById(id).getClientRects().length > 0;
const check = (condition, step) => { if (!condition) throw Error(step); };
try {
  await bootstrap();
  check(visible("dirModelWarnings") && dirModelWarnings.textContent.includes("a.3dm"), "overview");
  await loadDirectory("模型");
  check(document.body.innerText.includes("提交恢复待核对"), "directory");
  await openFileDetail("模型/a.3dm", "model");
  check(visible("tmRecoveryWarning") && tmRecoveryWarning.textContent.includes("Git"), "pending");
  state.health.rhino_online = true;
  renderModelDetailOnlineState();
  check(dom.tmRecordBtn.disabled, "pending publish blocked");
  state.health.rhino_online = false;
  await openFileDetail("模型/b.3dm", "model");
  check(visible("detailTrackedModel") && !visible("tmRecoveryWarning"), "healthy");
  state.health.rhino_online = true;
  renderModelDetailOnlineState();
  check(!dom.tmRecordBtn.disabled, "healthy publish available");
  state.health.rhino_online = false;
  await openFileDetail("模型/c.3dm", "model");
  check(visible("detailUnavailableModel") && !visible("detailTrackedModel"), "unreadable");
  await openFileDetail("模型/b.3dm", "model");
  check(visible("detailTrackedModel") && !visible("detailUnavailableModel"), "return");
  document.body.dataset.result = "pass";
} catch (e) { document.body.dataset.result = String(e); }
"""


class TestHandler(Handler):
    def reply(self, status, content, content_type):
        if self.path == "/app.js":
            assert content.count(b"  bootstrap();") == 1
            content = content.replace(b"  bootstrap();", CHECK.encode())
        super().reply(status, content, content_type)

    def log_message(self, *args):
        pass


def verify(root):
    store = WorkspaceStore(root)
    store.init_workspace("Warning demo")
    with store._locked() as project:
        for letter in "abc":
            name = f"模型/{letter}.3dm"
            source = root / name
            source.write_bytes(letter.encode())
            mid = "m_" + letter * 32
            ledger = Ledger(store._ledger(mid).root, Adapter(), storage="git")
            row = ledger.init(source, "tester", "initial")
            project["models"][mid] = dict(model_id=mid, rel_path=name)
            if letter == "a":
                ledger._git_store()._run(["update-ref", "refs/modelledger/pending/v2-" + "0" * 64, row["git_commit"]])
            if letter == "c":
                ledger.state_path.write_bytes(b"{")
        store._save(project)

    browser = os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome") or (
        "C:/Program Files/Google/Chrome/Application/chrome.exe")
    with ThreadingHTTPServer(("127.0.0.1", 0), TestHandler) as server:
        server.workbench = Workbench(1, root / "recent.json", None, str(root))
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run([browser, "--headless", "--disable-gpu", "--no-first-run",
                                     "--disable-background-networking", "--user-data-dir=" + str(root / "profile"),
                                     "--virtual-time-budget=15000", "--dump-dom", f"http://127.0.0.1:{server.server_port}/"],
                                    capture_output=True, timeout=60, check=True)
            body = result.stdout.decode("utf8").partition("<body")[2]
            assert 'data-result="pass"' in body[:200], (body[:250], body[-450:])
        finally:
            server.shutdown()
            thread.join()
            server.workbench.watcher.close()


if __name__ == "__main__":
    with managed_temp_dir("pending-browser") as temp, patch("modelledger_ui.probe_rhino", return_value={"online": False}):
        verify(temp)
    print("PASS overview, directory, pending, healthy, unreadable, return")
