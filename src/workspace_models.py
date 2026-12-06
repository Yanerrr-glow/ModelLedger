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
    from .ledger_core import Ledger, LedgerBlocked, LedgerConflict, sha256, timestamp
    from .modelledger_rhino import execute as execute_restore
    from .rhino_adapter import RhinoAdapter
    from .rhino_host import RhinoConnectionError
    from .rhino_preview import VERSION_ID, RhinoOpenError, cache_path, probe_rhino, read_version_cache
    from .storage_backend import remove_tree
    from .workspace_common import (
        IMAGES, MODEL_ID, RESTORE_ID, WorkspaceError, checked_path, file_info, head_record,
        info_at, kind_of, path_key, read_json, write_json,
    )
else:
    from ledger_core import Ledger, LedgerBlocked, LedgerConflict, sha256, timestamp
    from modelledger_rhino import execute as execute_restore
    from rhino_adapter import RhinoAdapter
    from rhino_host import RhinoConnectionError
    from rhino_preview import VERSION_ID, RhinoOpenError, cache_path, probe_rhino, read_version_cache
    from storage_backend import remove_tree
    from workspace_common import (
        IMAGES, MODEL_ID, RESTORE_ID, WorkspaceError, checked_path, file_info, head_record,
        info_at, kind_of, path_key, read_json, write_json,
    )


class WorkspaceModelsMixin:
    def _ledger(self, model_id, adapter=None, *, cache=False):
        if not isinstance(model_id, str) or not MODEL_ID.fullmatch(model_id):
            raise WorkspaceError(404, "找不到所选模型")
        root = self._internal("models", model_id)
        for name in ("state.json", "transaction.lock", "snapshots", "work", "previews", "meta", "staged"):
            checked_path(root, (name,), hidden=True)
        return Ledger(root, adapter, version_cache=adapter.version_cache if cache else None)

    def _model_states(self, project):
        models = {}
        for model_id, model in project["models"].items():
            try:
                path = self._path(model["rel_path"])
            except WorkspaceError:
                path = None
            ledger = self._ledger(model_id)
            state = ledger.status()
            info = info_at(path) if path else None
            exists = info is not None and stat.S_ISREG(info.st_mode)
            try:
                dirty = exists and sha256(path) != head_record(state)["sha256"]
            except FileNotFoundError:
                exists = dirty = False
            models[model_id] = {**model, "ledger": ledger, "state": state, "exists": exists, "dirty": dirty}
        return models

    def _version_view(self, ledger, record):
        meta = read_version_cache(ledger.root, record)
        url = None
        if meta:
            query = urlencode({"ws": str(self.root), "model_id": ledger.root.name,
                               "version": record["version_id"], "token": record["sha256"]})
            url = f"/api/ws/model/preview?{query}"
        return {**record, "meta": meta, "has_preview": meta is not None, "preview_url": url,
                "preview_kind": meta["preview_kind"] if meta else None}

    def _detail(self, project, relative, model=None):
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
            ledger = self._ledger(model["model_id"])
            state = ledger.status()
            head = self._version_view(ledger, head_record(state))
            dirty = info is not None and sha256(path) != head["sha256"]
            result.update(model_id=model["model_id"], pending_restores=self._pending(ledger),
                          preview_url=head["preview_url"], meta=head["meta"],
                          status={**state, "ok": True, "repo": str(ledger.root), "name": path.name,
                                  "working_file": str(path), "working_file_exists": info is not None,
                                  "working_file_dirty": dirty,
                                  "versions": [self._version_view(ledger, row) for row in state["versions"]]})
        elif milestone:
            result.update(self._archived_view(project, milestone, relative))
        elif zone == "models":
            directory = relative.rpartition("/")[0]
            neighbors = {model_id: row for model_id, row in project["models"].items()
                         if path_key(row["rel_path"].rpartition("/")[0]) == path_key(directory)}
            missing = self._missing(self._model_states({"models": neighbors}), directory)
            result["rename_candidates"] = self._rename_candidates(path, missing)
        else:
            result["hint"] = "该模型不在「模型」工作分区内，未纳入版本管理"
        return result

    def model_detail(self, rel_path):
        with self._locked() as project:
            return self._detail(project, rel_path)

    def model_preview(self, model_id, version, token=None):
        with self._locked() as project:
            if model_id not in project["models"]:
                raise WorkspaceError(404, "找不到所选模型")
            ledger = self._ledger(model_id)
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
            ledger = self._ledger(model_id, RhinoAdapter(self.rhino_port), cache=True)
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
        with self._locked() as project:
            path, row = self._require_tracked(project, rel_path)
            self._online()
            ledger = self._ledger(row["model_id"], RhinoAdapter(self.rhino_port), cache=True)
            result = ledger.record(path, owner, request_id or uuid4().hex, message)
            return {**result, "detail": self._detail(project, rel_path)}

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
            result = adapter.workbench(action, old=before, new=after, layer=layer)
        else:
            args = SimpleNamespace(action="restore", port=adapter.port, old=before, new=after, layer=layer,
                                   output=output, expected_hashes=hashes)
            result = execute_restore(args, source=adapter.workbench_source)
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
            previous = head_record(state)
            working_digest = sha256(path)
            if working_digest == digest:
                raise LedgerConflict("当前工作文件与恢复确认副本完全一致")
            backup = None
            if working_digest != previous["sha256"]:
                result = ledger.record(path, owner, f"backup:{restore_id}:{uuid4().hex}", "自动备份：应用局部恢复前")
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
            return {"applied": True, "backup_version": backup, "new_version": result["version"]["version_id"],
                    "detail": self._detail(project, rel_path),
                    **({"warnings": ["恢复已应用，Rhino 释放确认副本后将清理该文件"]} if cleanup_pending else {})}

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
            return {**result, "detail": self._detail(project, rel_path)}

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
