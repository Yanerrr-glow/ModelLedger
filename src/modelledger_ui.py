"""ModelLedger Workbench, a loopback-only local application."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
from queue import Queue
import shutil
import stat
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
from uuid import uuid4
import webbrowser

if __package__:
    from .modelledger_agent import AgentWorkspace
    from .workspace_issues import WORKFLOW, WorkspaceIssues
    from .ledger_core import Ledger, LedgerBlocked, LedgerConflict, LedgerError, sha256, timestamp
    from .modelledger_paths import SAMPLES_DIR, UI_DIR, state_directory
    from .modelledger_rhino import RestoreBlocked, execute as execute_restore
    from .rhino_adapter import RhinoAdapter
    from .rhino_recovery import recovery_enabled, set_recovery_enabled
    from .rhino_host import RhinoConnectionError
    from .rhino_preview import (VERSION_ID, RhinoOpenError, cache_path, capture_version_cache, run_workbench,
                                probe_rhino, read_version_cache)
    from .workspace_store import WorkspaceError, WorkspaceStore, ZONES, file_lock, read_json, write_json
else:
    from modelledger_agent import AgentWorkspace
    from workspace_issues import WORKFLOW, WorkspaceIssues
    from ledger_core import Ledger, LedgerBlocked, LedgerConflict, LedgerError, sha256, timestamp
    from modelledger_paths import SAMPLES_DIR, UI_DIR, state_directory
    from modelledger_rhino import RestoreBlocked, execute as execute_restore
    from rhino_adapter import RhinoAdapter
    from rhino_recovery import recovery_enabled, set_recovery_enabled
    from rhino_host import RhinoConnectionError
    from rhino_preview import (VERSION_ID, RhinoOpenError, cache_path, capture_version_cache, run_workbench,
                               probe_rhino, read_version_cache)
    from workspace_store import WorkspaceError, WorkspaceStore, ZONES, file_lock, read_json, write_json


UI = UI_DIR
DEMO_SAMPLES = [("普通几何双图层示例", "exp01_local_layer_restore"),
                ("共用图块依赖示例", "exp02_shared_block")]
OFFLINE = "Rhino 未连接 · 当前为离线预览模式。请开启 Rhino 和本机连接，然后点击重连。"
TOKEN = re.compile(r"[0-9a-f]{32}\Z")
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                ".ico": "image/x-icon"}
HTML_INCLUDE = re.compile(rb"(?m)^[ \t]*<!-- include:([^\r\n]*?) -->[ \t]*(?:\r?\n|$)")
HTML_PARTIAL = re.compile(rb"partials/([A-Za-z0-9_-]+\.html)")
LOGGER = logging.getLogger(__name__)


class ApiError(RuntimeError):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or {404: "NOT_FOUND", 409: "CONFLICT", 500: "INTERNAL",
                             503: "RHINO_OFFLINE"}.get(status, "INVALID")


def field(data, key, default=None, *, required=True):
    value = data.get(key, default)
    if not isinstance(value, str) or (required and not value.strip()) or "\0" in value:
        raise ApiError(400, f"请填写有效的{FIELD_LABELS.get(key, '选项')}")
    return value.strip()


FIELD_LABELS = {"repo": "项目目录", "source": "模型路径", "owner": "姓名",
                "message": "版本备注", "layer": "图层", "request_id": "提交编号",
                "version": "版本", "old_version": "来源旧版", "new_version": "目标新版",
                "container": "签出图层", "checkout_id": "签出编号", "name": "项目名称",
                "path": "模型路径", "output": "输出路径"}


def checkout_scope(data):
    include_structure = data.get("include_structure", False)
    if not isinstance(include_structure, bool):
        raise ApiError(400, "include_structure 必须是布尔值")
    containers = data.get("containers", [])
    if not isinstance(containers, list) or any(
            not isinstance(value, str) or not value.strip() or "\0" in value for value in containers):
        raise ApiError(400, "containers 必须是有效签出图层的字符串列表")
    if containers:
        containers = [value.strip() for value in containers]
    elif "container" in data:
        containers = [field(data, "container")]
    elif "layer" in data:
        containers = [field(data, "layer")]
    if not containers and not include_structure:
        raise ApiError(400, "请选择一个或多个签出图层，或勾选图层结构权限")
    return containers, include_structure


def local_path(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or (os.name == "nt" and (
            not re.fullmatch(r"[A-Za-z]:", path.drive)
            or any(":" in part or part.endswith((".", " ")) or Path(part).is_reserved()
                   for part in path.parts[1:]))):
        raise ApiError(400, "请选择本机的完整路径")
    path = path.resolve()
    if os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise ApiError(400, "请选择本机磁盘上的路径")
    return path


def model_path(value, *, exists=True):
    path = local_path(value)
    if path.suffix.lower() != ".3dm":
        raise ApiError(400, "请选择 .3dm 模型文件")
    if exists:
        try:
            is_file = stat.S_ISREG(path.stat().st_mode)
        except FileNotFoundError:
            is_file = False
        if not is_file:
            raise ApiError(404, "找不到这份模型，请检查路径或先在 Rhino 中保存")
    return path


def verify_working_file(path):
    if path.parent.name.casefold() == "snapshots" and (path.parent.parent / "state.json").is_file():
        raise ApiError(400, "请选择日常保存的工作模型。历史版本可从时间线打开副本")
    return path


class SaveWatcher:
    """Monitor only model work files registered in workspaces opened in this server."""
    def __init__(self):
        self.stores = {}
        self.seen = {}
        self.errors = {}
        self.lock = Lock()
        self.stop = Event()
        self.worker = None
        self.display_jobs = Queue()
        self.classifier = None

    def watch(self, store):
        with self.lock:
            self.stores[store.root] = store
            if self.worker is None:
                self.classifier = Thread(target=self._classify, daemon=True, name="model-display-check")
                self.classifier.start()
                self.worker = Thread(target=self.run, daemon=True, name="model-save-watch")
                self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=5)
            self.display_jobs.put(None)
            self.classifier.join(timeout=5)

    def _classify(self):
        while (job := self.display_jobs.get()) is not None:
            if self.stop.is_set():
                return
            try:
                self.classify(*job)
            except Exception:
                # The regular checkpoint has already been published.
                logging.warning("显示状态无法核实，保留完整检查点", exc_info=True)

    @staticmethod
    def classify(store, mid, key):
        ledger = store._ledger(mid)
        with ledger._locked():
            rows = ledger._read()["versions"]
            current = rows.get(key)
            if not current or current.get("display_proof") or current["parent_id"] not in rows:
                return
            parent = rows[current["parent_id"]]
        # No workspace or ledger lock while Rhino reads immutable files.
        evidence = {}
        for row in (parent, current):
            proof = row.get("display_proof")
            if not proof:
                path = ledger._version_path(row)
                proof = run_workbench(store.rhino_port, "display_proof", snapshot=path)
            if not all(re.fullmatch("[a-f0-9]{64}", proof.get(k, "")) for k in ("model", "view", "document")):
                return
            evidence[row["sha256"]] = proof
        with store._locked(recover=False) as project:
            if mid not in project["models"] or store._internal("project-transaction.json").exists():
                return
            protected = store._history_references(project, ledger, include_completed=True)
            ledger.fold_display(key, evidence, protected)

    def run(self):
        while not self.stop.wait(0.75):
            with self.lock:
                stores = list(self.stores.values())
            for store in stores:
                try:
                    self.scan(store)
                except Exception:
                    logging.exception("工作文件监听失败 %s", store.root)

    def scan(self, store):
        # Sample cheap file metadata first. Never parse a 3dm on this thread.
        with store._locked(recover=False) as project:
            if store._internal("project-transaction.json").exists():
                return
            for mid, model in project["models"].items():
                key, stamp = (store.root, mid), None
                try:
                    path = store._path(model["rel_path"])
                    ledger = store._ledger(mid)
                    stamp = ledger.file_stamp(path)
                    if not stamp or not stamp[0]:
                        self.errors.pop(key, None)
                        continue
                    if key not in self.seen:
                        for warning in store._after_commit(project, ledger):
                            logging.warning("%s", warning)
                    old, since = self.seen.get(key, (None, None))
                    if stamp != old:
                        self.seen[key] = (stamp, monotonic())
                        continue
                    if since is None or monotonic() - since < 1.25:
                        continue
                    with ledger._locked():
                        state = ledger._read()
                    if state["checkouts"]:
                        continue
                    if state.get("manual_save", True) and stamp != state.get("watch_baseline"):
                        head = state["versions"][state["head"]]
                        digest = sha256(store._file(model["rel_path"], "model"))
                        if digest != head["sha256"]:
                            if ledger.file_stamp(path) != stamp:
                                continue
                            store._finish_pending_edit(ledger)
                            saved = ledger.checkpoint(path, "本机设计师", uuid4().hex, "手动保存",
                                                      source="manual-save", expected_head=state["head"],
                                                      expected_digest=digest)
                            if not saved.get("reused"):
                                self.display_jobs.put((store, mid, saved["version"]["version_id"]))
                    self.seen[key] = (stamp, None)
                    self.errors.pop(key, None)
                except (ValueError, KeyError, OSError, RuntimeError) as exc:
                    # Hashing a large model on every tick is expensive. Retry later,
                    # sooner when the file was merely changing during the copy.
                    delay = 3 if isinstance(exc, LedgerConflict) else 30
                    self.seen[key] = (stamp, monotonic() + delay)
                    if self.errors.get(key) != str(exc):
                        logging.exception("无法为 %s 建立检查点", mid)
                    self.errors[key] = str(exc)

    def annotate(self, root, result):
        """Show why the last manual save has no checkpoint yet."""
        detail = result.get("detail", result) if isinstance(result, dict) else None
        if isinstance(detail, dict) and detail.get("model_id"):
            detail["save_watch_error"] = self.errors.get((root, detail["model_id"]))
        return result


class Workbench:
    def __init__(self, rhino_port, recent_path, default_repo, default_workspace=None):
        self.rhino_port = rhino_port
        self.recent_path = recent_path
        self.default_repo = default_repo
        self.default_workspace = default_workspace
        self.workspace_recent_path = recent_path.with_name(f"{recent_path.stem}-workspaces.json")
        self.recent_lock = Lock()
        self.picker_lock = Lock()
        self.watcher = SaveWatcher()

    def recent(self):
        try:
            entries = json.loads(self.recent_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(entries, list):
            return []
        recent = []
        for row in entries[:12]:
            if isinstance(row, str):
                recent.append({"path": row, "name": Path(row).name, "working_file": None, "last_opened": None})
            elif isinstance(row, dict) and isinstance(row.get("path"), str):
                recent.append(row)
        return recent

    def remember(self, status):
        path = os.path.normcase(status["repo"])
        entry = {"path": status["repo"], "name": status["name"], "working_file": status["working_file"],
                 "last_opened": timestamp()}
        with self.recent_lock:
            recent = [entry, *(row for row in self.recent() if os.path.normcase(row["path"]) != path)]
            self.recent_path.parent.mkdir(parents=True, exist_ok=True)
            draft = self.recent_path.with_name(f"recent-{uuid4().hex}.json")
            try:
                draft.write_text(json.dumps(recent[:12], ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(draft, self.recent_path)
            finally:
                draft.unlink(missing_ok=True)

    def health(self, port=None):
        port = self.rhino_port if port is None else port
        rhino = probe_rhino(port)
        samples = [{"label": label, "source": str(path)} for label, folder in DEMO_SAMPLES
                   if (path := SAMPLES_DIR / folder / "V1.3dm").is_file()]
        return {"ok": True, "rhino_online": rhino["online"], "rhino_port": port,
                "rhino_version": rhino.get("version"), "active_doc": rhino.get("active_document"),
                "recent_repos": self.recent(), "demo_samples": samples,
                "rhino": rhino, "default_repo": self.default_repo,
                "recent_workspaces": self.recent_workspaces(), "default_workspace": self.default_workspace}

    def recent_workspaces(self):
        try:
            entries = read_json(self.workspace_recent_path)
        except (OSError, ValueError):
            return []
        return [row for row in entries[:12] if isinstance(row, dict) and isinstance(row.get("path"), str)
                ] if isinstance(entries, list) else []

    def remember_workspace(self, summary, *, opened=True):
        path = summary["root"]
        target = self.workspace_recent_path
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with file_lock(target.with_suffix(".lock")):
                recent = self.recent_workspaces()
                entry = {"path": path, "name": summary["name"], "last_opened": timestamp(),
                         "model_count": summary["tracked_model_count"], "milestone_count": summary["milestone_count"]}
                if opened:
                    recent = [entry, *(row for row in recent if os.path.normcase(row["path"]) != os.path.normcase(path))]
                else:
                    for row in recent:
                        if os.path.normcase(row["path"]) == os.path.normcase(path):
                            entry["last_opened"] = row["last_opened"]
                            row.update(entry)
                            break
                write_json(target, recent[:12])
        except (OSError, ValueError):
            LOGGER.exception("无法登记最近的工作空间 %s", path)

    def workspace_get(self, route, data):
        if route.startswith("/api/ws/issues/"):
            return self.issue_get(route, data)
        store = WorkspaceStore(field(data, "ws"), self.rhino_port)
        if route == "/api/ws/tree":
            return store.list_tree(data.get("path", ""))
        if route == "/api/ws/milestones":
            return store.list_milestones()
        if route == "/api/ws/model/preview":
            return store.model_preview(field(data, "model_id"), field(data, "version"), data.get("token"))
        if route == "/api/ws/model/revision":
            return self.watcher.annotate(store.root, store.model_revision(field(data, "model_id")))
        if route == "/api/ws/model/version-layers":
            return store.model_version_layers(field(data, "model_id"), field(data, "version"))
        if route == "/api/ws/model/layer-changes":
            return store.model_layer_changes(field(data, "model_id"), field(data, "old"), field(data, "new"))
        if route == "/api/ws/model/layer-index-plan":
            return store.model_layer_index_plan(field(data, "model_id"))
        relative = data.get("path")
        if route == "/api/ws/script/preview":
            return store.script_preview(None if relative is not None else field(data, "script_id"),
                                        field(data, "version"), data.get("token"), relative)
        if route == "/api/ws/script/detail":
            return store.script_detail(relative)
        if route == "/api/ws/file/raw":
            return store.read_raw_image(relative)
        if route == "/api/ws/file/text":
            return store.read_text_file(relative)
        if route == "/api/ws/model/detail":
            return self.watcher.annotate(store.root, store.model_detail(relative))
        raise ApiError(404, "找不到这个操作")

    def workspace_post(self, route, data):
        if route.startswith("/api/ws/issues/"):
            return self.issue_post(route, data)
        if route in ("/api/ws/init", "/api/ws/open"):
            store = WorkspaceStore(field(data, "root"), self.rhino_port)
            if route == "/api/ws/init":
                summary = store.init_workspace(field(data, "name"), data.get("create_zones", True))
            else:
                try:
                    summary = store.open_workspace()
                except WorkspaceError as exc:
                    if exc.status != 404 or not WorkspaceIssues(store.root).available():
                        raise
                    summary = {"root": str(store.root), "name": store.root.name, "issues_only": True,
                               "tracked_model_count": 0, "milestone_count": 0}
            if not summary.get("issues_only"):
                self.watcher.watch(store)
            self.remember_workspace(summary)
            return {"workspace": summary}
        store = WorkspaceStore(field(data, "ws"), self.rhino_port)
        if route == "/api/ws/mkdir":
            return store.mkdir(data.get("parent", ""), data.get("name"))
        if route == "/api/ws/milestones/create":
            result = store.create_milestone(data.get("name"), field(data, "note", "", required=False),
                                            data.get("zones", list(ZONES.values())),
                                            data.get("auto_record_dirty", True), field(data, "owner", "本机设计师"))
            self.remember_workspace(result["workspace"], opened=False)
            return result
        if route == "/api/ws/model/history":
            return self.watcher.annotate(store.root, store.model_history(field(data, "rel_path"), data))
        if route == "/api/ws/model/checkpoint":
            return AgentWorkspace(store.root, self.rhino_port).checkpoint(
                field(data, "model_id"), field(data, "owner"), field(data, "request_id"),
                field(data, "message"), data.get("session"), data.get("draft"))
        if route == "/api/ws/model/relink":
            return store.relink_model(field(data, "model_id"), data.get("new_path"))
        if route == "/api/ws/model/layer-index":
            return store.model_rebuild_layer_index(field(data, "model_id"), field(data, "version"))
        if route == "/api/ws/script/relink":
            return store.relink_script(field(data, "script_id"), data.get("new_path"))
        script_routes = {
            "track": (store.track_script, ("owner", "message", "request_id")),
            "record": (store.record_script, ("owner", "message", "request_id")),
            "diff": (store.script_diff, ("old", "new")),
            "restore/preview": (store.script_restore_preview, ("old", "new", "mode", "param_guids")),
            "restore/stage": (store.script_restore_stage, ("old", "new", "mode", "param_guids")),
            "restore/apply": (store.script_restore_apply, ("restore_id", "owner")),
            "restore/discard": (store.script_restore_discard, ("restore_id",)),
            "open": (store.open_script, ()),
        }
        model_routes = {
            "track": (store.track_model, ("owner", "message", "request_id")),
            "record": (store.record_model, ("owner", "message", "request_id")),
            "layers": (store.model_layers, ("old", "new")),
            "diff": (store.model_diff, ("old", "new", "layer")),
            "restore/preview": (store.restore_preview, ("old", "new", "layer")),
            "restore/stage": (store.restore_stage, ("old", "new", "layer")),
            "restore/apply": (store.restore_apply, ("restore_id", "owner")),
            "restore/discard": (store.restore_discard, ("restore_id",)),
            "checkout": (store.checkout_model, ("owner",)),
            "expand-checkout": (store.expand_checkout_model, ("checkout_id", "owner")),
            "checkin": (store.checkin_model, ("checkout_id", "owner", "message", "request_id")),
            "release": (store.release_model, ("checkout_id", "owner")),
        }
        prefix, _, action = route.removeprefix("/api/ws/").partition("/")
        routes = {"script": script_routes, "model": model_routes}.get(prefix, {})
        if action not in routes:
            raise ApiError(404, "找不到这个操作")
        handler, keys = routes[action]
        values = {}
        for key in keys:
            if key == "request_id" and key not in data:
                values[key] = None
            elif key == "param_guids":
                values[key] = data.get(key)
            elif key == "message":
                values[key] = field(data, key, "初始化主版本" if action == "track" else "", required=False)
            elif key == "owner" and action in ("track", "record", "restore/apply"):
                values[key] = field(data, key, "本机设计师")
            else:
                values[key] = field(data, key)
        if action in ("checkout", "expand-checkout"):
            values["containers"], values["include_structure"] = checkout_scope(data)
        result = handler(data.get("path"), **values)
        if action == "track":
            self.remember_workspace(store.workspace_summary(), opened=False)
        return self.watcher.annotate(store.root, result)

    def issue_get(self, route, data):
        root = field(data, "ws")
        if route == "/api/ws/issues/projects":
            return AgentWorkspace(root, self.rhino_port).issue_projects()
        store = AgentWorkspace(root, self.rhino_port, project=data.get("project"))
        if route == "/api/ws/issues/list":
            result = store.issue_list(int(data.get("offset", "0")), 20, data.get("closed") == "1")
            return {**result, "workflow": WORKFLOW}
        if route == "/api/ws/issues/show":
            return store.issue_show(field(data, "id"), 0, 20)
        if route == "/api/ws/issues/models":
            model_id = data.get("model_id")
            offset = int(data.get("offset", "0"))
            if model_id:
                return store.model_versions(model_id, offset, 100)["versions"]
            return store.context(offset, 100)["models"]
        raise ApiError(404, "找不到这个议题操作")

    def issue_post(self, route, data):
        store = AgentWorkspace(field(data, "ws"), self.rhino_port, project=data.get("project"))
        if route == "/api/ws/issues/create":
            return store.issue_create(field(data, "title"), field(data, "body"), field(data, "author"))
        if route == "/api/ws/issues/workflow":
            return store.issue_workflow(field(data, "action"), field(data, "id"), data.get("fields", {}))
        if route == "/api/ws/issues/import":
            return store.issue_import_legacy()
        if route == "/api/ws/issues/reference":
            return store.issue_reference(field(data, "id"), field(data, "model_id"), field(data, "old"),
                                         field(data, "new"), field(data, "layer", "", required=False) or None)
        if route == "/api/ws/issues/review":
            return store.issue_review(field(data, "id"), field(data, "author"), field(data, "body"),
                                      field(data, "request_id"), field(data, "reference", "", required=False) or None)
        if route == "/api/ws/issues/diff":
            return store.issue_diff(field(data, "id"), field(data, "reference", "", required=False) or None,
                                    field(data, "layer", "", required=False) or None)
        raise ApiError(404, "找不到这个议题操作")

    def configure(self, data):
        port = data.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ApiError(400, "Rhino 端口必须是 1 到 65535 的整数")
        self.rhino_port = port
        return self.health(port)

    @staticmethod
    def require_rhino(rhino):
        if not probe_rhino(rhino.port)["online"]:
            raise ApiError(503, OFFLINE)

    def ledger(self, data, *, rhino=None, initializing=False):
        path = local_path(field(data, "repo"))
        ledger = Ledger(path, rhino)
        if not initializing and not ledger.state_path.is_file():
            raise ApiError(404, "此目录找不到 ModelLedger 项目，请选择含有 state.json 的项目目录")
        if initializing and path.exists() and not path.is_dir():
            raise ApiError(400, "请选择一个项目目录")
        return ledger

    def status(self, ledger):
        state = ledger.status()
        versions = []
        head_hash = None
        for record in state["versions"]:
            summary = read_version_cache(ledger.root, record)
            query = urlencode({"repo": str(ledger.root), "version": record["version_id"]})
            versions.append({**record, "meta": summary, "has_preview": summary is not None,
                             "preview_kind": summary["preview_kind"] if summary else None,
                             "preview_url": f"/api/repo/preview?{query}" if summary else None})
            if record["version_id"] == state["head"]:
                head_hash = record["sha256"]
        working_exists = working_dirty = False
        try:
            if state["working_file"]:
                working = model_path(state["working_file"])
                working_exists = True
                working_dirty = sha256(working) != head_hash
        except (ApiError, OSError):
            pass
        return {**state, "ok": True, "versions": versions, "repo": str(ledger.root),
                "name": state.get("name") or ledger.root.name, "working_file_exists": working_exists,
                "working_file_dirty": working_dirty}

    def repo_reply(self, ledger, **result):
        state = self.status(ledger)
        return {"repo": str(ledger.root), "status": state, **result}

    def open_repo(self, ledger, warnings=None):
        warnings = [] if warnings is None else warnings
        result = self.repo_reply(ledger)
        try:
            self.remember(result["status"])
        except OSError:
            LOGGER.exception("无法登记最近项目 %s", ledger.root)
            warnings.append("无法写入最近项目列表")
        return {**result, **({"warnings": warnings} if warnings else {})}

    def cache(self, ledger, record):
        version = record["version_id"]
        try:
            if read_version_cache(ledger.root, record) is None:
                snapshot = self.snapshot(ledger, record)
                cache = capture_version_cache(ledger.adapter.port, snapshot, ledger.root, version)
                if not cache or cache["sha256"] != record["sha256"]:
                    raise ValueError("预览缓存未通过读回检查")
        except Exception:
            LOGGER.exception("无法为 %s 的 %s 生成预览", ledger.root, version)
            return {"warnings": [f"{version} 已提交，预览暂时无法生成"]}
        return {}

    @staticmethod
    def find_version(state, version):
        if VERSION_ID.fullmatch(version):
            for row in state["versions"]:
                if row["version_id"] == version:
                    return row
        raise ApiError(404, "找不到所选版本")

    @staticmethod
    def snapshot(ledger, record):
        path = ledger._version_path(record)
        return model_path(str(path))

    def preview(self, ledger, version):
        record = self.find_version(ledger.status(), version)
        summary = read_version_cache(ledger.root, record)
        if summary is None:
            raise ApiError(404, "这个版本还没有可用的预览")
        path = cache_path(ledger.root, "previews", summary["preview_file"])
        content_type = "image/png" if path.suffix == ".png" else "image/svg+xml"
        return path.read_bytes(), content_type

    def working_file(self, state, data):
        value = data.get("source", state["working_file"])
        if not value:
            raise ApiError(400, "请先选择日常保存的 .3dm 工作文件")
        return verify_working_file(model_path(field({"source": value}, "source"), exists=False))

    def inputs(self, ledger, data):
        state = ledger.status()
        old = field(data, "old_version", data.get("old"))
        new = field(data, "new_version", data.get("new"))
        before = self.snapshot(ledger, self.find_version(state, old))
        if new == "__working__":
            after = model_path(str(self.working_file(state, {})))
        elif "new_version" not in data and new == "working":
            after = model_path(str(self.working_file(state, data)))
        else:
            after = self.snapshot(ledger, self.find_version(state, new))
        return state, old, new, before, after

    def compare(self, action, ledger, data):
        state, old_version, new_version, old, new = self.inputs(ledger, data)
        rhino = ledger.adapter
        layer = field(data, "layer") if action != "layers" else None
        hashes = {path: sha256(path) for path in (old, new)}
        if action in ("layers", "diff"):
            result = rhino.workbench(action, old=old, new=new, layer=layer, interactive=True)
        else:
            binding = [str(ledger.root), layer, [[str(path), digest] for path, digest in hashes.items()]]
            token = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
            args = SimpleNamespace(action="restore", port=rhino.port, old=old, new=new,
                                   layer=layer, output=None, expected_hashes=hashes)
            if action == "restore/execute":
                if "preview_token" in data and field(data, "preview_token") != token:
                    raise ApiError(409, "模型或图层选择在预览后有变化，请重新预览恢复")
                extra = {}
                if "output" in data:
                    output = field(data, "output")
                    args.output = model_path(output, exists=False)
                    working = state["working_file"]
                    if (args.output in hashes or (working and args.output == Path(working).resolve())
                            or any(args.output.is_relative_to(ledger.root / folder)
                                   for folder in ("snapshots", "work", "meta", "previews"))):
                        raise ApiError(409, "请选择新的恢复副本路径，不能写入工作文件或仓库历史")
                    verify_working_file(args.output)
                    if os.path.lexists(output):
                        raise ApiError(409, "输出文件已存在，请选择新的 .3dm 路径")
                else:
                    restore_id = uuid4().hex
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                    slug = re.sub(r'[^\w-]+', '_', layer).strip('_')[:48] or "layer"
                    target = "working" if new_version in ("__working__", "working") else new_version
                    filename = f"{old_version}_to_{target}_{slug}_{stamp}-{restore_id}.3dm"
                    args.output = cache_path(ledger.root, "restored", filename)
                    extra["restore_id"] = restore_id
                return {**execute_restore(args, source=rhino.interactive_source), **extra}
            result = {**execute_restore(args, source=rhino.interactive_source), "preview_token": token}
        if any(sha256(path) != digest for path, digest in hashes.items()):
            raise ApiError(409, "读取期间模型发生变化，请保存完成后重试")
        return result

    def open_model(self, ledger, data):
        state = ledger.status()
        kind = field(data, "kind")
        if kind == "version":
            version = self.find_version(state, field(data, "version"))
            snapshot = self.snapshot(ledger, version)
            path = cache_path(ledger.root, "views", f'{version["version_id"]}-{uuid4().hex}.3dm')
            path.parent.mkdir(exist_ok=True)
            # The editable copy protects the ledger if the user later presses Save.
            try:
                shutil.copyfile(snapshot, path)
                if sha256(path) != version["sha256"]:
                    raise LedgerError("浏览副本未通过完整性校验")
            except Exception:
                path.unlink(missing_ok=True)
                raise
        elif kind == "checkout":
            row = next((row for row in state["checkouts"] if row["checkout_id"] == data.get("checkout_id")), None)
            if row is None:
                raise ApiError(404, "找不到有效的工作副本")
            path = ledger._repo_path(row["work_copy"], "work")
        elif kind == "restore":
            restore_id = field(data, "restore_id")
            if not TOKEN.fullmatch(restore_id):
                raise ApiError(404, "找不到恢复副本")
            folder = ledger.root / "restored"
            if folder.resolve() != folder or folder.is_symlink():
                raise ApiError(404, "找不到恢复副本")
            path = next(folder.glob(f"*-{restore_id}.3dm"), None)
            if path is None:
                raise ApiError(404, "找不到恢复副本")
            path = cache_path(ledger.root, "restored", path.name)
        elif kind == "working":
            path = self.working_file(state, {})
        else:
            raise ApiError(400, "请选择要在 Rhino 中打开的模型")
        return ledger.adapter.open_in_rhino(model_path(str(path)))

    def pick(self, data):
        kind = field(data, "kind")
        if kind not in ("model", "folder"):
            raise ApiError(400, "请选择文件或文件夹")
        if not self.picker_lock.acquire(blocking=False):
            raise ApiError(409, "请先关闭已打开的文件选择窗口")
        try:
            entry = ["-m", f"{__package__}.modelledger_ui"] if __package__ else [__file__]
            result = subprocess.run([sys.executable, "-B", *entry, "--pick", kind],
                                    encoding="utf-8", capture_output=True, timeout=300,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ApiError(409, "文件选择窗口无法打开，请粘贴本机完整路径") from exc
        finally:
            self.picker_lock.release()
        if result.returncode:
            raise ApiError(409, "文件选择窗口无法打开，请粘贴本机完整路径")
        return json.loads(result.stdout)

    def post(self, route, data):
        if route.startswith("/api/ws/"):
            return self.workspace_post(route, data)
        if route == "/api/rhino/open":
            return self.post("/api/repo/open-in-rhino", data)
        if route == "/api/pick":
            return self.pick(data)
        if route == "/api/config/rhino-port":
            return self.configure(data)
        if route == "/api/config/rhino-auto-record":
            set_recovery_enabled(data.get("enabled"))
            return {"enabled": recovery_enabled()}
        if route == "/api/repos/open":
            return self.open_repo(self.ledger(data))
        if route == "/api/repos/init":
            rhino = RhinoAdapter(self.rhino_port)
            ledger = self.ledger(data, rhino=rhino, initializing=True)
            self.require_rhino(rhino)
            source = verify_working_file(model_path(field(data, "source")))
            request_id = field(data, "request_id") if "request_id" in data else None
            name = field(data, "name", "", required=False) or None
            version = ledger.init(source, field(data, "owner", "本机设计师"),
                                  field(data, "message", "初始化主版本", required=False),
                                  request_id=request_id, name=name)
            return self.open_repo(ledger, self.cache(ledger, version).get("warnings"))
        actions = {"record", "layers", "diff", "restore/preview", "restore/execute",
                   "open-in-rhino", "checkout", "expand-checkout", "release", "checkin"}
        action = route.removeprefix("/api/repo/")
        if action not in actions or route == action:
            raise ApiError(404, "找不到这个操作")
        if action == "release":
            ledger = self.ledger(data)
            released = ledger.release(field(data, "owner"), field(data, "checkout_id"))
            return self.repo_reply(ledger, released=released)
        scope = checkout_scope(data) if action in ("checkout", "expand-checkout") else None
        rhino = RhinoAdapter(self.rhino_port)
        if action == "open-in-rhino" and "path" in data:
            return rhino.open_in_rhino(model_path(field(data, "path")))
        self.require_rhino(rhino)
        ledger = self.ledger(data, rhino=rhino)
        if action == "open-in-rhino":
            return self.open_model(ledger, data)
        if action in ("layers", "diff", "restore/preview", "restore/execute"):
            return self.compare(action, ledger, data)
        owner = field(data, "owner", "本机设计师") if action == "record" else field(data, "owner")
        if scope is not None:
            containers, include_structure = scope
            if action == "checkout":
                row = ledger.checkout(owner, containers, include_structure=include_structure)
            else:
                row = ledger.expand_checkout(owner, field(data, "checkout_id"), containers,
                                             include_structure=include_structure)
            return self.repo_reply(ledger, checkout=row)
        request_id = field(data, "request_id", uuid4().hex)
        message = field(data, "message", "", required=False)
        if action == "checkin":
            result = ledger.checkin(owner, field(data, "checkout_id"), request_id, message)
        else:
            source = self.working_file(ledger.status(), data)
            remember = data.get("remember_source", False)
            if not isinstance(remember, bool):
                raise ApiError(400, "请确认是否记住工作文件路径")
            result = ledger.record(source, owner, request_id, message, remember_source=remember)
        return self.repo_reply(ledger, **result, **self.cache(ledger, result["version"]))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, content, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        policy = "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        if content_type == "image/svg+xml":
            policy = "default-src 'none'; sandbox; frame-ancestors 'none'"
        self.send_header("Content-Security-Policy", policy)
        self.end_headers()
        self.wfile.write(content)

    def json_response(self, status, data):
        self.reply(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def fail(self, error, **details):
        try:
            self.json_response(error.status, {"ok": False, "error": str(error), "code": error.code, **details})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_error(self, code, message=None, explain=None):
        self.fail(ApiError(code, "不支持的 HTTP 请求"))

    def guard(self):
        host = self.headers.get("Host")
        expected = f"127.0.0.1:{self.server.server_port}"
        hosts = {expected, "127.0.0.1"} if self.server.server_port == 80 else {expected}
        origin = self.headers.get("Origin")
        if (host not in hosts or (origin and origin not in {f"http://{value}" for value in hosts})
                or self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")):
            raise ApiError(403, "请从本机 ModelLedger 工作台访问")

    @contextmanager
    def errors(self):
        try:
            self.guard()
            self.connection.settimeout(15)
            yield
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ApiError as exc:
            self.fail(exc)
        except WorkspaceError as exc:
            self.fail(exc, **exc.details)
        except RhinoConnectionError:
            self.fail(ApiError(503, OFFLINE))
        except (RestoreBlocked, LedgerBlocked) as exc:
            expand_route = urlsplit(self.path).path in (
                "/api/ws/model/expand-checkout", "/api/repo/expand-checkout")
            status = 422 if expand_route and isinstance(exc, LedgerBlocked) else 409
            self.fail(ApiError(status, str(exc), "BLOCKED"))
        except (LedgerConflict, RhinoOpenError, FileExistsError) as exc:
            self.fail(ApiError(409, str(exc)))
        except FileNotFoundError:
            self.fail(ApiError(404, "找不到所选文件或项目目录，请检查路径"))
        except PermissionError:
            self.fail(ApiError(403, "无法访问所选文件或目录，请检查读写权限"))
        except (LedgerError, ValueError) as exc:
            self.fail(ApiError(400, str(exc)))
        except RuntimeError as exc:
            # Rhino-side Python exceptions arrive as a traceback from the local bridge.
            reason = str(exc).rpartition("\n")[2]
            if reason.startswith("ValueError: "):
                self.fail(ApiError(400, reason.removeprefix("ValueError: ")))
            else:
                LOGGER.exception("本地工作台操作失败")
                self.fail(ApiError(500, "本地工作台操作失败，请查看服务日志"))
        except Exception:
            LOGGER.exception("本地工作台操作失败")
            self.fail(ApiError(500, "本地工作台操作失败，请查看服务日志"))

    def static(self, url_path):
        decoded = unquote(url_path[1:])
        relative = Path(decoded or "index.html")
        if relative.anchor or ".." in relative.parts or "\\" in decoded or ":" in decoded:
            raise ApiError(404, "找不到这个页面")
        path = (UI / relative).resolve()
        mime = STATIC_TYPES.get(path.suffix.lower())
        if not mime or not path.is_relative_to(UI) or not path.is_file():
            raise ApiError(404, "找不到这个页面")
        content = path.read_bytes()
        if path == (UI / "index.html").resolve():
            partial_dir = (UI / "partials").resolve()

            def include(match):
                name = HTML_PARTIAL.fullmatch(match[1])
                if not name:
                    raise ApiError(404, "找不到这个页面")
                partial = (partial_dir / name[1].decode("ascii")).resolve()
                if not partial.is_relative_to(UI) or partial.parent != partial_dir or not partial.is_file():
                    raise ApiError(404, "找不到这个页面")
                return partial.read_bytes()

            # Expand each include line once, preserving the partial's HTML and whitespace.
            content = HTML_INCLUDE.sub(include, content)
        self.reply(200, content, mime)

    def do_GET(self):
        with self.errors():
            url = urlsplit(self.path)
            app = self.server.workbench
            if not url.path.startswith("/api/"):
                self.static(url.path)
                return
            if url.path == "/api/health":
                self.json_response(200, app.health())
                return
            if url.path == "/api/config/rhino-auto-record":
                self.json_response(200, {"ok": True, "enabled": recovery_enabled()})
                return
            if url.path.startswith("/api/ws/"):
                data = {key: values[0] for key, values in parse_qs(
                    url.query, keep_blank_values=True, max_num_fields=8).items()}
                result = app.workspace_get(url.path, data)
                if isinstance(result, tuple):
                    self.reply(200, *result)
                else:
                    self.json_response(200, {"ok": True, **result})
                return
            if url.path not in ("/api/repo/status", "/api/repo/preview"):
                raise ApiError(404, "找不到这个页面")
            data = {key: values[0] for key, values in parse_qs(url.query, max_num_fields=8).items()}
            ledger = app.ledger(data)
            if url.path == "/api/repo/status":
                self.json_response(200, app.status(ledger))
            else:
                content, mime = app.preview(ledger, field(data, "version"))
                self.reply(200, content, mime)

    def do_POST(self):
        with self.errors():
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                raise ApiError(415, "请求必须是 JSON")
            length = self.headers.get("Content-Length", "0")
            if not length.isascii() or not length.isdecimal() or len(length) > 5:
                raise ApiError(400, "请求长度无效")
            size = int(length)
            if not 0 < size <= 65536:
                raise ApiError(400, "请求内容为空或过长")
            try:
                data = json.loads(self.rfile.read(size))
            except (ValueError, UnicodeError) as exc:
                raise ApiError(400, "请求内容无法读取") from exc
            if not isinstance(data, dict):
                raise ApiError(400, "请求内容必须是 JSON 对象")
            result = self.server.workbench.post(urlsplit(self.path).path, data)
            self.json_response(200, {"ok": True, **result})


def select_local_path(kind):
    from tkinter import Tk, filedialog

    window = Tk()
    window.withdraw()
    window.attributes("-topmost", True)
    try:
        if kind == "folder":
            path = filedialog.askdirectory(parent=window, title="选择 ModelLedger 项目目录", mustexist=True)
        else:
            path = filedialog.askopenfilename(parent=window, title="选择 Rhino 模型",
                                              filetypes=[("Rhino 模型", "*.3dm")])
        sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps({"path": path or None}, ensure_ascii=False))
    finally:
        window.destroy()


def main():
    parser = argparse.ArgumentParser(description="ModelLedger 本地工作台")
    parser.add_argument("--port", type=int, default=18765, help="设为 0 时自动分配空闲端口")
    parser.add_argument("--rhino-port", type=int, default=10500)
    parser.add_argument("--repo", help="默认打开的项目目录")
    parser.add_argument("--workspace", help="默认打开的项目工作空间")
    parser.add_argument("--state-file", type=Path, default=state_directory() / "ui_recent_repos.json")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--pick", choices=("model", "folder"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.pick:
        select_local_path(args.pick)
        return
    if not 0 <= args.port <= 65535 or not 1 <= args.rhino_port <= 65535:
        parser.error("端口超出范围")
    try:
        default_workspace = str(WorkspaceStore(args.workspace).root) if args.workspace else None
    except WorkspaceError as exc:
        parser.error(str(exc))
    workbench = Workbench(args.rhino_port, args.state_file.resolve(),
                          str(Path(args.repo).resolve()) if args.repo else None, default_workspace)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.workbench = workbench
        url = f"http://127.0.0.1:{server.server_port}"
        print(url, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            workbench.watcher.close()


if __name__ == "__main__":
    main()
