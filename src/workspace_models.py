"""Rhino model histories, checkout, and layer restore."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

if __package__:
    from .workspace_issues import WorkspaceIssues
    from .ledger_core import Ledger, LedgerBlocked, LedgerConflict, LedgerError, sha256, timestamp
    from .modelledger_rhino import execute as execute_restore
    from .rhino_adapter import RhinoAdapter
    from .rhino_host import RhinoConnectionError
    from .rhino_layer_changes import compare_layer_caches, compare_layer_indexes
    from .rhino_preview import (VERSION_ID, RhinoOpenError, cache_path, probe_rhino, read_layer_index,
                                read_version_cache, rebuild_layer_index)
    from .storage_backend import remove_tree
    from .workspace_common import (
        IMAGES, MODEL_ID, RESTORE_ID, WorkspaceError, checked_path, file_info, head_record,
        info_at, kind_of, path_key, read_json, write_json,
    )
else:
    from workspace_issues import WorkspaceIssues
    from ledger_core import Ledger, LedgerBlocked, LedgerConflict, LedgerError, sha256, timestamp
    from modelledger_rhino import execute as execute_restore
    from rhino_adapter import RhinoAdapter
    from rhino_host import RhinoConnectionError
    from rhino_layer_changes import compare_layer_caches, compare_layer_indexes
    from rhino_preview import (VERSION_ID, RhinoOpenError, cache_path, probe_rhino, read_layer_index,
                               read_version_cache, rebuild_layer_index)
    from storage_backend import remove_tree
    from workspace_common import (
        IMAGES, MODEL_ID, RESTORE_ID, WorkspaceError, checked_path, file_info, head_record,
        info_at, kind_of, path_key, read_json, write_json,
    )


MODEL_STATUS_ERRORS = (LedgerError, OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration)


def model_status_error(exc):
    reason = str(exc) or "找不到当前位置的版本记录"
    return f"无法读取模型状态，当前版本和签出情况未知。{reason}"


class WorkspaceModelsMixin:
    def _ledger(self, model_id, adapter=None, *, cache=False):
        if not isinstance(model_id, str) or not MODEL_ID.fullmatch(model_id):
            raise WorkspaceError(404, "找不到所选模型")
        root = self._internal("models", model_id)
        for name in ("state.json", "transaction.lock", "snapshots", "work", "previews", "meta", "staged"):
            checked_path(root, (name,), hidden=True)
        return Ledger(root, adapter, version_cache=adapter.version_cache if cache else None)

    def _model_states(self, project):
        return {model_id: self._model_state(model) for model_id, model in project["models"].items()}

    def _model_status(self, model, ledger):
        state = ledger.status()
        head = head_record(state)
        if not all(isinstance(head[key], str) for key in ("version_id", "message", "sha256")):
            raise ValueError("当前版本记录无效")
        return state, head, self._checkout_summary(model, state)

    def _model_state(self, model):
        try:
            path = self._path(model["rel_path"])
        except WorkspaceError:
            path = None
        ledger = self._ledger(model["model_id"])
        state, head, checkouts = self._model_status(model, ledger)
        info = info_at(path) if path else None
        exists = info is not None and stat.S_ISREG(info.st_mode)
        try:
            dirty = exists and sha256(path) != head["sha256"]
        except FileNotFoundError:
            exists = dirty = False
        return {**model, "ledger": ledger, "state": state, "head": head, "exists": exists, "dirty": dirty,
                "workspace_checkouts": checkouts}

    def _version_view(self, ledger, record, *, summary=False):
        meta = read_version_cache(ledger.root, record, require_preview=not summary)
        url = None
        if meta and meta["preview_file"]:
            query = urlencode({"ws": str(self.root), "model_id": ledger.root.name,
                               "version": record["version_id"], "token": record["sha256"]})
            url = f"/api/ws/model/preview?{query}"
        view = {**record, "meta": meta, "has_preview": url is not None, "preview_url": url,
                "preview_kind": meta["preview_kind"] if meta else None}
        if summary:
            view["has_layer_index"] = read_layer_index(ledger.root, record) is not None
            if meta is not None:
                if not view["has_layer_index"] and meta.get("layer_index_deferred"):
                    view["layer_index_deferred"] = True
                counts = ("units", "layer_count", "object_count", "file_object_count", "block_definition_count")
                view["meta"] = {key: meta.get(key) for key in counts}
        return view

    def _detail(self, project, relative, model=None, *, isolate_unreadable=False):
        path = self._path(relative)
        info = info_at(path)
        zone, milestone = self._zone(project, relative)
        if model is None:
            model = self._registered(project["models"], relative)
        if path.suffix.lower() != ".3dm" or (info is not None and kind_of(path, info) != "model"):
            raise WorkspaceError(400, "请选择 .3dm 模型文件")
        if info is None and model is None:
            raise WorkspaceError(404, "找不到所选模型")
        result = {"rel_path": relative, "name": path.name, "abs_path": str(path),
                  "zone": zone, "trackable": zone == "models", "tracked": model is not None,
                  "in_milestone": milestone is not None, **file_info(info),
                  "rename_candidates": [], "pending_restores": []}
        if model:
            result["model_id"] = model["model_id"]
            try:
                # Read the marker first. A later write then shows up as a newer revision.
                result.update(self.model_revision(model["model_id"]))
                ledger = self._ledger(model["model_id"])
                state, current, _ = self._model_status(model, ledger)
                versions = [self._version_view(ledger, row, summary=True) for row in state["versions"]]
                head = next(row for row in versions if row["version_id"] == current["version_id"])
                dirty = info is not None and sha256(path) != current["sha256"]
                result.update(pending_restores=self._pending(ledger), preview_url=head["preview_url"], meta=head["meta"],
                              status={**state, "ok": True, "repo": str(ledger.root), "name": path.name,
                                      "working_file": str(path), "working_file_exists": info is not None,
                                      "working_file_dirty": dirty, "versions": versions})
            except MODEL_STATUS_ERRORS as exc:
                if not isolate_unreadable:
                    raise
                result["status_error"] = model_status_error(exc)
                result.pop("pending_restores")
        elif milestone:
            result.update(self._archived_view(project, milestone, relative))
        elif zone == "models":
            directory = relative.rpartition("/")[0]
            neighbors = {model_id: row for model_id, row in project["models"].items()
                         if path_key(row["rel_path"].rpartition("/")[0]) == path_key(directory)}
            missing = self._missing(self._catalog_models(neighbors), directory)
            result["rename_candidates"] = self._rename_candidates(path, missing)
        else:
            result["hint"] = "该模型不在「模型」工作分区内，未纳入版本管理"
        return result

    def model_detail(self, rel_path):
        with self._locked() as project:
            return self._detail(project, rel_path, isolate_unreadable=True)

    def model_revision(self, model_id):
        """Cheap change marker for an open page. Takes no lock and never reads the model."""
        stamp = (self._ledger(model_id).root / "state.json").stat()
        return {"model_id": model_id, "revision": f"{stamp.st_mtime_ns}-{stamp.st_size}"}

    def _registered_ledger(self, project, model_id):
        if model_id not in project["models"]:
            raise WorkspaceError(404, "找不到所选模型")
        return self._ledger(model_id)

    def model_version_layers(self, model_id, version):
        with self._locked(recover=False) as project:
            ledger = self._registered_ledger(project, model_id)
            record = self._version(ledger.status(), version)
            cache = read_version_cache(ledger.root, record, require_preview=False)
            layers = cache["layers"] if cache is not None else None
            if layers is None:
                index = read_layer_index(ledger.root, record)
                if index is not None:
                    layers = [{field: row[field] for field in ("name", "full_path", "parent_layer_id", "object_count")}
                              | {"id": key} for key, row in index["layers"].items()]
            return {"version": version, "sha256": record["sha256"], "layers": layers}

    def model_layer_changes(self, model_id, old, new):
        with self._locked(recover=False) as project:
            ledger = self._registered_ledger(project, model_id)
            state = ledger.status()
            before, after = (self._version(state, version) for version in (old, new))
            a, b = (read_layer_index(ledger.root, record) for record in (before, after))
            if a is not None and b is not None:
                result = compare_layer_indexes(a, b)
            else:
                cache_a, cache_b = (read_version_cache(ledger.root, record, require_preview=False)
                                    for record in (before, after))
                result = compare_layer_caches(cache_a, cache_b, a, b)
            return {"old": old, "new": new, **result}

    def model_layer_index_plan(self, model_id):
        with self._locked(recover=False) as project:
            ledger = self._registered_ledger(project, model_id)
            missing = [row["version_id"] for row in ledger.status()["versions"]
                       if not row.get("expired") and read_layer_index(ledger.root, row) is None]
            # Use the v27 File3dm backfill sample as a rough per-version estimate.
            return {"versions": missing, "estimated_seconds": 15 * len(missing)}

    def model_rebuild_layer_index(self, model_id, version):
        with self._locked() as project:
            ledger = self._registered_ledger(project, model_id)
            record = self._version(ledger.status(), version)
            if read_layer_index(ledger.root, record) is not None:
                return {"version": version, "has_layer_index": True, "already_indexed": True}
            self._online()
            snapshot = ledger._version_path(record)
            meta = read_version_cache(ledger.root, record, require_preview=False)
            deferred = meta and meta.get("layer_index_deferred")
        action = "preview_layer_index" if deferred else "layer_index"
        captured = RhinoAdapter(self.rhino_port).workbench(action, snapshot=snapshot)
        with self._locked() as project:
            current = self._registered_ledger(project, model_id)
            with current._locked():
                row = current._read()["versions"].get(version)
                if (current.root != ledger.root or not row or row.get("expired")
                        or row["sha256"] != record["sha256"]
                        or current._repo_path(row["snapshot"], "snapshots") != snapshot):
                    raise LedgerConflict("补建期间快照已变化或被清理，请刷新后重试")
                if read_layer_index(current.root, row) is not None:
                    return {"version": version, "has_layer_index": True, "already_indexed": True}
                rebuild_layer_index(current.root, snapshot, row, lambda _: captured)
                return {"version": version, "has_layer_index": True, "already_indexed": False}

    def model_preview(self, model_id, version, token=None):
        with self._locked() as project:
            ledger = self._registered_ledger(project, model_id)
            record = self._version(ledger.status(), version)
            if token is not None and token != record["sha256"]:
                raise WorkspaceError(404, "预览标识已失效")
            meta = read_version_cache(ledger.root, record)
            if meta is None:
                raise WorkspaceError(404, "这个版本还没有可用的预览")
            path = cache_path(ledger.root, "previews", meta["preview_file"])
            return path.read_bytes(), IMAGES[path.suffix]

    def _online(self):
        health = probe_rhino(self.rhino_port)
        if not health["online"]:
            raise WorkspaceError(503, "Rhino 未连接，请开启 Rhino 本机连接后重试")
        return health

    def _require_tracked(self, project, relative, *, exists=True):
        path = self._path(relative)
        if self._zone(project, relative)[0] != "models" or path.suffix.lower() != ".3dm":
            raise WorkspaceError(400, "仅「模型」工作分区内的 .3dm 可进行版本操作")
        registered = self._registered(project["models"], relative)
        if not registered:
            raise WorkspaceError(404, "此模型尚未纳入版本管理")
        if exists:
            self._file(relative, "model")
        return path, registered

    def track_model(self, rel_path, owner, message, request_id=None):
        with self._locked() as project:
            path = self._file(rel_path, "model")
            if self._zone(project, rel_path)[0] != "models":
                raise WorkspaceError(400, "仅「模型」工作分区内的 .3dm 可纳入版本管理")
            row = self._registered(project["models"], rel_path)
            if row and request_id is None:
                raise WorkspaceError(409, "此模型已纳入版本管理")
            self._online()
            model_id = row["model_id"] if row else f"m_{uuid4().hex}"
            ledger = self._ledger(model_id, RhinoAdapter(self.rhino_port, defer_dense_index=True), cache=True)
            if row:
                ledger.init(path, owner, message, request_id=request_id, name=path.name)
            else:
                try:
                    ledger.init(path, owner, message, request_id=request_id, name=path.name)
                    ledger.root.joinpath("staged").mkdir()
                    project["models"][model_id] = {"model_id": model_id, "rel_path": rel_path}
                    self._save(project)
                except Exception:
                    stored = read_json(self._internal("project.json"))
                    if model_id not in stored["models"] and ledger.root.is_dir():
                        remove_tree(ledger.root)
                    raise
            return {"model_id": model_id, "detail": self._detail(project, rel_path)}

    def record_model(self, rel_path, owner, message, request_id=None):
        request_id = request_id or uuid4().hex

        def response(project, result):
            return {**result, "warnings": self._after_commit(project, ledger),
                    "detail": self._detail(project, rel_path)}

        with self._locked() as project:
            path, row = self._require_tracked(project, rel_path)
            self._guard_unsaved(path, self._online())
            ledger = self._ledger(row["model_id"], RhinoAdapter(self.rhino_port, defer_dense_index=True), cache=True)
            self._finish_pending_edit(ledger)
            source = path.resolve()
            with ledger._locked():
                state, replay = ledger._record_state(source, owner, request_id, message)
                head = state["versions"][state["head"]]
            if replay is not None:
                return response(project, replay)

        # No project or ledger lock while copying the file and waiting for Rhino.
        # The capture belongs to this private candidate, never to a predicted version ID.
        with ledger._prepare_record(source, head) as prepared:
            with self._locked() as project:
                current, model = self._require_tracked(project, rel_path)
                if model["model_id"] != row["model_id"] or current.resolve() != source:
                    raise LedgerConflict("提交期间模型登记已变化，请刷新后重试")
                self._guard_unsaved(current, self._online())
                self._finish_pending_edit(ledger)
                with ledger._locked():
                    fresh, result = ledger._record_state(source, owner, request_id, message)
                    if result is None:
                        current_head = fresh["versions"][fresh["head"]]
                        # The save watcher can have archived this exact save in the meantime.
                        same_save = (fresh["head"] not in state["versions"]
                                     and current_head["kind"] == "checkpoint"
                                     and current_head.get("source") == "manual-save"
                                     and current_head["parent_id"] == state["head"]
                                     and current_head["sha256"] == prepared.digest)
                        if (fresh["versions"].get(state["head"]) != head
                                or fresh.get("working_file") != state.get("working_file")
                                or (fresh["head"] != state["head"] and not same_save)):
                            raise LedgerConflict("提交期间所在版本已变化，请刷新后重试")
                        ledger._version_path(current_head)
                        result = ledger._publish_record(fresh, prepared, source, owner, request_id, message)
                return response(project, result)

    @staticmethod
    def _guard_unsaved(path, health):
        active = health.get("active_document")
        if health.get("modified") and active and path_key(Path(active).resolve()) == path_key(path):
            raise LedgerConflict(f"Rhino 中的 {path.name} 有未保存修改，提交只读取磁盘文件。请先保存再提交")

    def _finish_pending_edit(self, ledger):
        """Called under project lock, before changing HEAD outside the router."""
        current = self._internal("recovery", "current.json")
        if not current.exists():
            return
        group_id = read_json(current)["id"]
        group = read_json(self._internal("recovery", group_id + ".json"))
        if group.get("model") != ledger.root.name:
            return
        if group["status"] in ("interrupted", "archive_failed"):
            raise LedgerBlocked("请先核对中断的 Agent 编辑并用 ledger_finish 处理")
        if group["status"] != "pending":
            return
        if not group.get("after", {}).get("checkpoint"):
            raise LedgerBlocked("请先用 ledger_finish 结算待处理的恢复组")
        if __package__:
            from .rhino_recovery import Recovery
        else:
            from rhino_recovery import Recovery
        recovery = Recovery(self.root, self.rhino_port, group["owner"], group["session"], locked_store=self)
        recovery._settle(group)

    def _history_references(self, project, ledger, *, include_completed=False):
        model = ledger.root.name
        keep = {r["version_id"] for m in project["milestones"] for r in m.get("models", [])
                if r["model_id"] == model}
        for path in (ledger.root / "staged").glob("rst_*.json"):
            row = read_json(checked_path(ledger.root, ("staged", path.name), hidden=True))
            keep.update((row["source_version"], row["target_version"]))
        for path in self._internal("recovery").glob("*.json"):
            group = read_json(self._internal("recovery", path.name))
            if group.get("model") != model or (not include_completed and
                    group.get("status") in ("recorded", "unchanged", "boundary")):
                continue
            keep.update((group.get("head"), group.get("version")))
            for item in [group, *group.get("edits", [])]:
                for field in ("before", "after"):
                    ref = item.get(field)
                    keep.add(ref.get("checkpoint") if isinstance(ref, dict) else ref)
        issues = WorkspaceIssues(self.root)
        legacy = self._internal("issues.json")
        refs = []
        if legacy.exists():
            items = read_json(legacy)["issues"]
            for issue in items.values() if isinstance(items, dict) else items:
                refs.extend(issue.get("references", []))
        for doc in issues.documents():
            refs.extend(doc.model_data()["references"])
        for ref in refs:
            if ref["model_id"] == model:
                keep.update((ref["old_version"], ref["new_version"]))
        return keep

    def _clean_history(self, project, ledger):
        return ledger.clean_checkpoints(self._history_references(project, ledger))

    def _after_commit(self, project, ledger):
        try:
            self._clean_history(project, ledger)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            # Never report an already committed version as failed.
            return ["检查点清理暂缓：" + str(exc)]
        return []

    def _switch(self, path, model, ledger, key, owner):
        status = ledger.status()
        target = self._version(status, key)
        snapshot = ledger._version_path(target)
        if status["checkouts"]:
            raise LedgerBlocked("有活动签出，无法切换分支")
        self._guard_restore(path, snapshot)
        previous = head_record(status)
        if sha256(path) != previous["sha256"]:
            previous = ledger.checkpoint(path, owner, uuid4().hex, "切换分支前自动备份",
                                         source="switch-backup", expected_head=status["head"])["version"]
        journal = self._internal("project-transaction.json")
        opened = False
        holding = ledger.root / "staged" / f"switch-{uuid4().hex}.3dm"

        def guard():
            nonlocal opened
            if self._guard_restore(path, snapshot) == path_key(path):
                # Rhino may hold this document open if switching back fails.
                # Never expose the immutable snapshot as the editable document.
                self._replace_copy(snapshot, holding, target["sha256"], holding.parent)
                ledger.adapter.open_in_rhino(holding)
                opened = True
            if sha256(self._file(model["rel_path"], "model")) != previous["sha256"]:
                raise LedgerConflict("切换期间工作文件已变化，请重试")

        with ledger._locked():
            state = ledger._read()
            if state["head"] != previous["version_id"] or state["checkouts"]:
                raise LedgerConflict("当前位置或签出已变化")
            ledger._version_path(state["versions"][key])
            write_json(journal, dict(operation="switch", model_id=model["model_id"], target=key,
                                     previous=state["head"], digest=target["sha256"]))
            self._replace_copy(snapshot, path, target["sha256"], ledger.root / "staged", guard=guard)
            state["head"] = key
            state["watch_baseline"] = ledger.file_stamp(path)
            state.pop("draft", None)
            ledger._save(state)
            journal.unlink()
        if opened:
            try:
                ledger.adapter.open_in_rhino(path)
            except (RhinoConnectionError, RhinoOpenError) as exc:
                raise LedgerConflict("已切换工作文件，Rhino 重开失败，请手动打开工作文件") from exc
            try:
                if sha256(holding) == target["sha256"]:
                    holding.unlink()
            except OSError:
                pass

    def model_history(self, rel_path, data):
        action, key = data.get("action"), data.get("version")
        owner = data.get("owner") or "本机设计师"
        if not isinstance(owner, str):
            raise WorkspaceError(400, "操作人无效")
        with self._locked() as project:
            path, model = self._require_tracked(project, rel_path, exists=action == "switch")
            adapter = RhinoAdapter(self.rhino_port, defer_dense_index=action == "promote")
            ledger = self._ledger(model["model_id"], adapter, cache=True)
            extra = {}
            if action in ("switch", "promote"):
                self._finish_pending_edit(ledger)
            if action == "settings":
                with ledger._locked():
                    state = ledger._read()
                    enabled = data.get("enabled", state.get("manual_save", True))
                    days = data.get("days", state.get("retention_days", 7))
                    if type(enabled) is not bool or type(days) is not int or not 1 <= days <= 36500:
                        raise WorkspaceError(400, "开关或保留天数无效")
                    if enabled != state.get("manual_save", True):
                        state["watch_baseline"] = ledger.file_stamp(path)
                    state.update(manual_save=enabled, retention_days=days)
                    ledger._save(state)
            elif action == "clean":
                extra["cleaned"] = self._clean_history(project, ledger)
            elif action == "switch":
                self._switch(path, model, ledger, key, owner)
            elif action == "edit":
                fields = ("message", "branch_label", "pinned", "parent_id")
                ledger.edit_node(key, owner, {k: data[k] for k in fields if k in data})
            elif action == "promote":
                self._online()
                message = data.get("message") or "提交检查点"
                if not isinstance(message, str):
                    raise WorkspaceError(400, "提交说明无效")
                extra["version"] = ledger.promote(key, owner, message)
                extra["warnings"] = self._after_commit(project, ledger)
            elif action == "preview":
                self._online()
                row = self._version(ledger.status(), key)
                if not read_version_cache(ledger.root, row):
                    with ledger.adapter.version_cache(ledger.root, ledger._version_path(row), row):
                        pass
            else:
                raise WorkspaceError(400, "未知版本树操作")
            return {**extra, "detail": self._detail(project, rel_path)}

    def relink_model(self, model_id, new_path):
        with self._locked() as project:
            if model_id not in project["models"]:
                raise WorkspaceError(404, "找不到所选受管模型")
            row = project["models"][model_id]
            old_path = self._path(row["rel_path"])
            new = self._file(new_path, "model")
            if (self._zone(project, new_path)[0] != "models"
                    or path_key(old_path.parent) != path_key(new.parent)):
                raise WorkspaceError(400, "只能接续原目录中的同目录改名")
            if os.path.lexists(old_path):
                raise WorkspaceError(409, "原工作文件仍存在，无法接续改名")
            if self._registered(project["models"], new_path):
                raise WorkspaceError(409, "新工作文件已由另一个模型登记")
            journal = self._internal("project-transaction.json")
            write_json(journal, {"operation": "relink", "model_id": model_id, "new_path": new_path})
            self._recover(project)
            return {"model_id": model_id, "detail": self._detail(project, new_path)}

    @staticmethod
    def _version(state, version):
        if isinstance(version, str) and VERSION_ID.fullmatch(version):
            for row in state["versions"]:
                if row["version_id"] == version:
                    return row
        raise WorkspaceError(404, "找不到所选版本")

    def _compare(self, project, action, relative, old, new, layer=None, output=None):
        working, row = self._require_tracked(project, relative, exists="working" in (old, new))
        self._online()
        adapter = RhinoAdapter(self.rhino_port)
        ledger = self._ledger(row["model_id"], adapter)
        state = ledger.status()
        before, after = (working if version == "working" else ledger._version_path(self._version(state, version))
                         for version in (old, new))
        hashes = {path: sha256(path) for path in (before, after)}
        if action in ("layers", "diff"):
            result = adapter.workbench(action, old=before, new=after, layer=layer, interactive=True)
        else:
            args = SimpleNamespace(action="restore", port=adapter.port, old=before, new=after, layer=layer,
                                   output=output, expected_hashes=hashes)
            result = execute_restore(args, source=adapter.interactive_source)
            if output is None:
                binding = [str(ledger.root), layer, [[str(path), digest] for path, digest in hashes.items()]]
                # Keep the same comparison envelope as the standalone workbench.
                result["preview_token"] = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
        if any(sha256(path) != digest for path, digest in hashes.items()):
            raise WorkspaceError(409, "读取期间模型发生变化，请保存完成后重试")
        return result

    def model_layers(self, rel_path, old, new):
        with self._locked() as project:
            return self._compare(project, "layers", rel_path, old, new)

    def model_diff(self, rel_path, old, new, layer):
        with self._locked() as project:
            return self._compare(project, "diff", rel_path, old, new, layer)

    def restore_preview(self, rel_path, old, new, layer):
        with self._locked() as project:
            return self._compare(project, "restore", rel_path, old, new, layer)

    @staticmethod
    def _restore_paths(ledger, restore_id):
        if not isinstance(restore_id, str) or not RESTORE_ID.fullmatch(restore_id):
            raise WorkspaceError(404, "找不到所选恢复确认副本")
        return tuple(cache_path(ledger.root, "staged", f"{restore_id}.{ext}") for ext in ("3dm", "json"))

    @staticmethod
    def _restore_view(row):
        return {key: value for key, value in row.items() if key != "sha256"}

    def _pending(self, ledger):
        staged = ledger.root / "staged"
        for marker in staged.glob("rst_*.cleanup"):
            if RESTORE_ID.fullmatch(marker.stem):
                output = self._restore_paths(ledger, marker.stem)[0]
                try:
                    output.unlink(missing_ok=True)
                    marker.unlink(missing_ok=True)
                except PermissionError:
                    # Windows may keep the file open in a different Rhino instance.
                    pass
        pending = []
        for path in staged.glob("rst_*.json"):
            if not RESTORE_ID.fullmatch(path.stem):
                continue
            try:
                model, meta = self._restore_paths(ledger, path.stem)
                row = read_json(meta)
                if model.is_file() and row["restore_id"] == path.stem and row["staged_path"] == str(model):
                    pending.append(self._restore_view(row))
            except (ValueError, TypeError, KeyError, FileNotFoundError):
                continue
        return sorted(pending, key=lambda row: row["created_at"], reverse=True)

    def restore_stage(self, rel_path, old, new, layer):
        with self._locked() as project:
            _, model = self._require_tracked(project, rel_path, exists="working" in (old, new))
            ledger = self._ledger(model["model_id"])
            restore_id = f"rst_{uuid4().hex}"
            output, meta = self._restore_paths(ledger, restore_id)
            try:
                result = self._compare(project, "restore", rel_path, old, new, layer, output)
                counts = result["counts"]
                layer_data = result["layer"]["new"] or result["layer"]["old"]
                row = {"restore_id": restore_id, "staged_path": str(output), "source_version": old,
                       "target_version": new, "layer_name": layer_data["full_path"],
                       "created_at": timestamp(), "sha256": sha256(output),
                       "summary": {"counts": counts, "changed_count": sum(
                           value for key, value in counts.items() if key != "skip"),
                           "verified": result.get("verified")}}
                write_json(meta, row)
            except Exception:
                output.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
                raise
            return {"restore": self._restore_view(row), "detail": self._detail(project, rel_path)}

    def _guard_restore(self, path, output):
        health = self._online()
        name = health.get("active_document")
        active = path_key(Path(name).resolve()) if name else None
        if health.get("modified"):
            if active == path_key(path):
                raise LedgerConflict("Rhino 中的工作文件有未保存修改，请先保存或关闭，再应用恢复")
            if active == path_key(output):
                raise LedgerConflict("Rhino 中的恢复确认副本有未保存修改，请先关闭或另存，再应用恢复")
        return active

    @staticmethod
    def _replace_copy(source, target, expected, scratch, *, guard=None):
        temp = scratch / f".replace-{uuid4().hex}.tmp"
        try:
            with temp.open("xb") as target_stream, source.open("rb") as source_stream:
                shutil.copyfileobj(source_stream, target_stream)
                target_stream.flush()
                os.fsync(target_stream.fileno())
            if sha256(temp) != expected:
                raise LedgerConflict("复制期间模型发生变化，请重试")
            if guard:
                guard()
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)

    def restore_apply(self, rel_path, restore_id, owner):
        with self._locked() as project:
            path, model = self._require_tracked(project, rel_path)
            ledger = self._ledger(model["model_id"], RhinoAdapter(self.rhino_port), cache=True)
            state = ledger.status()
            if state["checkouts"]:
                raise LedgerBlocked("还有图层正在签出，请先完成或撤销，再应用恢复")
            output, meta = self._restore_paths(ledger, restore_id)
            applied = next((row for row in state["versions"] if row["request_id"] == f"restore:{restore_id}"), None)
            if applied and applied["committer"] == owner:
                prior = next((row for row in state["versions"] if row["version_id"] == applied["parent_id"]), None)
                backup = prior and (prior["request_id"] or "").startswith(f"backup:{restore_id}:")
                return {"applied": True, "backup_version": prior["version_id"] if backup else None,
                        "new_version": applied["version_id"], "detail": self._detail(project, rel_path)}
            if not output.is_file() or not meta.is_file():
                raise WorkspaceError(404, "找不到所选恢复确认副本")
            row = read_json(meta)
            digest = sha256(output)
            if row["restore_id"] != restore_id or row["staged_path"] != str(output) or row["sha256"] != digest:
                raise LedgerConflict("恢复确认副本的内容已改变，请重新生成确认副本")
            self._guard_restore(path, output)
            self._finish_pending_edit(ledger)
            previous = head_record(state)
            working_digest = sha256(path)
            if working_digest == digest:
                raise LedgerConflict("当前工作文件与恢复确认副本完全一致")
            backup = None
            if working_digest != previous["sha256"]:
                result = ledger.checkpoint(path, owner, f"backup:{restore_id}:{uuid4().hex}",
                                           "自动备份：应用局部恢复前", source="restore-backup",
                                           expected_head=state["head"])
                previous = result["version"]
                backup = previous["version_id"]

            def before_replace():
                if self._guard_restore(path, output) == path_key(path):
                    # Rhino holds the working file open on Windows. Switch via
                    # the existing safe-open path while the document is clean.
                    ledger.adapter.open_in_rhino(output)
                if sha256(self._file(rel_path, "model")) != previous["sha256"]:
                    raise LedgerConflict("确认期间工作文件发生变化，请重新应用恢复")

            def cache_restored_version(root, candidate, record):
                if record["sha256"] != digest:
                    raise LedgerConflict("应用期间工作文件发生变化，未发布恢复版本")
                return ledger.adapter.version_cache(root, candidate, record)

            journal = self._internal("project-transaction.json")
            write_json(journal, {"operation": "restore", "model_id": model["model_id"],
                                 "restore_id": restore_id, "digest": digest, "previous": previous["version_id"]})
            try:
                self._replace_copy(output, path, digest, output.parent, guard=before_replace)
                ledger.version_cache = cache_restored_version
                result = ledger.record(path, owner, f"restore:{restore_id}",
                                       f'局部恢复「{row["layer_name"]}」图层（自 {row["source_version"]}）')
            finally:
                cleanup_pending = self._recover(project, adapter=ledger.adapter)
            warnings = self._after_commit(project, ledger)
            if cleanup_pending:
                warnings.append("恢复已应用，Rhino 释放确认副本后将清理该文件")
            return {"applied": True, "backup_version": backup, "new_version": result["version"]["version_id"],
                    "detail": self._detail(project, rel_path),
                    "warnings": warnings}

    def restore_discard(self, rel_path, restore_id):
        with self._locked() as project:
            working, model = self._require_tracked(project, rel_path, exists=False)
            output, meta = self._restore_paths(self._ledger(model["model_id"]), restore_id)
            if not meta.is_file():
                raise WorkspaceError(404, "找不到所选恢复确认副本")
            cleanup_pending = self._cleanup_review(working, output, meta, RhinoAdapter(self.rhino_port))
            return {"discarded": True, "detail": self._detail(project, rel_path),
                    **({"warnings": ["Rhino 释放确认副本后将清理该文件"]} if cleanup_pending else {})}

    def checkout_model(self, rel_path, owner, container=None, *, containers=None, include_structure=False):
        selectors = containers if containers is not None else container
        with self._locked() as project:
            _, model = self._require_tracked(project, rel_path, exists=False)
            self._online()
            ledger = self._ledger(model["model_id"], RhinoAdapter(self.rhino_port))
            self._finish_pending_edit(ledger)
            checkout = ledger.checkout(owner, [] if selectors is None else selectors,
                                       include_structure=bool(include_structure))
            return {"checkout": checkout, "detail": self._detail(project, rel_path)}

    def expand_checkout_model(self, rel_path, checkout_id, owner, containers=None, *, include_structure=False):
        with self._locked() as project:
            _, model = self._require_tracked(project, rel_path, exists=False)
            self._online()
            ledger = self._ledger(model["model_id"], RhinoAdapter(self.rhino_port))
            checkout = ledger.expand_checkout(owner, checkout_id, containers or [],
                                              include_structure=bool(include_structure))
            return {"checkout": checkout, "detail": self._detail(project, rel_path)}

    def checkin_model(self, rel_path, checkout_id, owner, message, request_id=None):
        with self._locked() as project:
            _, model = self._require_tracked(project, rel_path, exists=False)
            self._online()
            ledger = self._ledger(model["model_id"], RhinoAdapter(self.rhino_port), cache=True)
            result = ledger.checkin(owner, checkout_id, request_id or uuid4().hex, message)
            return {**result, "warnings": self._after_commit(project, ledger),
                    "detail": self._detail(project, rel_path)}

    def release_model(self, rel_path, checkout_id, owner):
        with self._locked() as project:
            _, model = self._require_tracked(project, rel_path, exists=False)
            released = self._ledger(model["model_id"]).release(owner, checkout_id)
            return {"released": released, "detail": self._detail(project, rel_path)}

    def _cleanup_review(self, working, output, meta, adapter):
        try:
            output.unlink(missing_ok=True)
        except PermissionError:
            if adapter is not None:
                try:
                    if self._guard_restore(working, output) == path_key(output):
                        adapter.open_in_rhino(working)
                except (WorkspaceError, LedgerConflict, RhinoOpenError, RhinoConnectionError, OSError):
                    # Leave unsaved documents intact and retry file deletion later.
                    pass
            try:
                output.unlink(missing_ok=True)
            except PermissionError:
                if meta.exists():
                    os.replace(meta, meta.with_suffix(".cleanup"))
                return True
        meta.unlink(missing_ok=True)
        return False
