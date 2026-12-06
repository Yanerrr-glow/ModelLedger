"""Grasshopper script histories, previews, and parameter restore."""

import os
import re
import shutil
from urllib.parse import urlencode
from uuid import uuid4

if __package__:
    from . import gh_archive
    from .ledger_core import LedgerConflict, sha256, timestamp
    from .rhino_host import run as run_rhino
    from .workspace_common import (
        INTERNAL, RESTORE_ID, SCRIPT_ID, WorkspaceError, checked_path, file_info, head_record,
        info_at, kind_of, milestone_summary, path_key, read_json, write_json,
    )
else:
    import gh_archive
    from ledger_core import LedgerConflict, sha256, timestamp
    from rhino_host import run as run_rhino
    from workspace_common import (
        INTERNAL, RESTORE_ID, SCRIPT_ID, WorkspaceError, checked_path, file_info, head_record,
        info_at, kind_of, milestone_summary, path_key, read_json, write_json,
    )


class WorkspaceScriptsMixin:
    def _script_root(self, script_id):
        if not isinstance(script_id, str) or not SCRIPT_ID.fullmatch(script_id):
            raise WorkspaceError(404, "找不到所选受管脚本")
        return self._internal("scripts", script_id)

    def _script_file(self, script_id, *parts):
        return checked_path(self._script_root(script_id), parts, hidden=True)

    def _script_state(self, script_id):
        return read_json(self._script_file(script_id, "state.json"))

    def _script_states(self, project):
        result = {}
        for script_id, row in project["scripts"].items():
            state = self._script_state(script_id)
            try:
                path = self._path(row["rel_path"])
            except WorkspaceError:
                path = None
            exists = path is not None and path.is_file()
            try:
                dirty = exists and sha256(path) != head_record(state)["sha256"]
            except FileNotFoundError:
                exists = dirty = False
            result[script_id] = {**row, "state": state, "exists": exists, "dirty": dirty}
        return result

    def _script_preview_url(self, token, **params):
        return "/api/ws/script/preview?" + urlencode({"ws": str(self.root), **params, "token": token})

    def _script_version_view(self, script_id, record):
        vid = record["version_id"]
        meta = read_json(self._script_file(script_id, "meta", f"{vid}.json"))
        if meta["sha256"] != record["sha256"] or meta["version_id"] != vid:
            raise LedgerConflict("脚本版本的缓存与快照记录不一致")
        url = self._script_preview_url(record["sha256"], script_id=script_id, version=vid)
        return {**record, "meta": meta, "preview_url": url, "has_preview": True, "preview_kind": "svg"}

    def _archive_script_cache(self, archive_root, digest, extension):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise gh_archive.ArchiveError("阶段脚本的校验值无效")
        return checked_path(archive_root, (INTERNAL, "script-previews", digest + extension), hidden=True)

    def _archived_script_view(self, milestone, relative):
        original = relative.partition("/")[2]
        row = next((item for name, item in milestone.get("scripts", {}).items()
                    if path_key(name) == path_key(original)), None)
        if row and not row["dirty_at_archive"]:
            version = self._script_version_view(row["script_id"], row)
            meta, preview = version["meta"], version["preview_url"]
        else:
            digest = row["sha256"] if row else None
            if not digest:
                path = self._path(relative)
                digest = sha256(path) if path.is_file() else None
            cache = self._archive_script_cache(self._path(milestone["folder"]), digest, ".json") if digest else None
            meta = read_json(cache) if cache and cache.is_file() else None
            preview = self._script_preview_url(digest, path=relative, version="archived") if meta else None
        return {"milestone": milestone_summary(milestone), "source_script_rel_path": original,
                "archived_version_id": row["version_id"] if row else None,
                "archived_message": row["message"] if row else None,
                "archived_created_at": milestone["created_at"],
                "archived_preview_url": preview, "archived_meta": meta, "archived_script": row}

    def _script_entry(self, relative, path, zone, milestone, scripts, missing):
        row = self._registered(scripts, relative) if zone == "scripts" else None
        details = {"trackable": zone == "scripts", "tracked": row is not None,
                   "in_milestone": milestone is not None, "rename_candidates": []}
        if row:
            state = row["state"]
            head = self._script_version_view(row["script_id"], head_record(state))
            details.update(script_id=row["script_id"], head=state["head"], head_message=head["message"],
                           version_count=len(state["versions"]), dirty=row["dirty"],
                           param_count=head["meta"]["param_count"], named_param_count=head["meta"]["named_param_count"],
                           pending_restore_count=len(state["pending_restores"]))
            return details, head["preview_url"]
        if milestone:
            details.update(self._archived_script_view(milestone, relative))
            return details, details["archived_preview_url"]
        if zone == "scripts":
            details["rename_candidates"] = self._rename_candidates(path, missing, "script_id")
        return details, None

    def _working_script_summary(self, relative, path):
        summary = gh_archive.working_summary(path)
        return {**summary, "preview_url": self._script_preview_url(summary["sha256"], path=relative, version="working")}

    def _script_detail(self, project, relative):
        path = self._path(relative)
        info = info_at(path)
        zone, milestone = self._zone(project, relative)
        row = self._registered(project["scripts"], relative) if zone == "scripts" else None
        if path.suffix.lower() not in gh_archive.FORMATS or (info and kind_of(path, info) != "script"):
            raise WorkspaceError(400, "请选择 .gh 或 .ghx 脚本")
        if info is None and row is None:
            raise WorkspaceError(404, "找不到所选脚本")
        result = {"rel_path": relative, "name": path.name, "abs_path": str(path),
                  "zone": zone, "format": path.suffix[1:].lower(), **file_info(info),
                  "trackable": zone == "scripts", "tracked": row is not None, "in_milestone": milestone is not None,
                  "rename_candidates": [], "pending_restores": [], "working_summary": None}
        if info is not None:
            try:
                result["working_summary"] = self._working_script_summary(relative, path)
            except gh_archive.ArchiveError as exc:
                result["working_summary_error"] = str(exc)
        if row:
            script_id = row["script_id"]
            state = self._script_state(script_id)
            versions = [self._script_version_view(script_id, version) for version in reversed(state["versions"])]
            summary = result["working_summary"]
            digest = summary["sha256"] if summary else sha256(path) if info else None
            result.update(script_id=script_id, preview_url=versions[0]["preview_url"], meta=versions[0]["meta"],
                          status={"working_file": str(path), "working_file_exists": info is not None,
                                  "working_file_dirty": digest is not None and digest != versions[0]["sha256"],
                                  "head": state["head"], "versions": versions},
                          pending_restores=list(state["pending_restores"].values()))
        elif milestone:
            result.update(self._archived_script_view(milestone, relative))
            result["preview_url"] = result["archived_preview_url"]
            result["hint"] = "阶段归档脚本为只读"
        elif zone == "scripts":
            missing = self._missing(self._script_states(project), relative.rpartition("/")[0])
            result["rename_candidates"] = self._rename_candidates(path, missing, "script_id")
        else:
            result["hint"] = "移入「脚本」工作分区后可纳入版本管理"
        if not result.get("preview_url") and result["working_summary"]:
            result["preview_url"] = result["working_summary"]["preview_url"]
        return result

    def script_detail(self, relative):
        with self._locked() as project:
            return self._script_detail(project, relative)

    def script_preview(self, script_id, version, token, relative=None):
        with self._locked() as project:
            if relative is not None:
                path = self._file(relative, "script")
                zone, milestone = self._zone(project, relative)
                if version == "archived" and zone == "milestone" and token == sha256(path):
                    cache = self._archive_script_cache(self._path(milestone["folder"]), token, ".svg")
                    return cache.read_bytes(), "image/svg+xml"
                if version == "working":
                    summary = gh_archive.working_summary(path)
                    if token == summary["sha256"]:
                        return gh_archive.canvas_svg(summary), "image/svg+xml"
                raise WorkspaceError(404, "找不到脚本预览，工作文件可能已更新")
            if script_id not in project["scripts"]:
                raise WorkspaceError(404, "找不到所选受管脚本")
            record = self._version(self._script_state(script_id), version)
            if token != record["sha256"]:
                raise WorkspaceError(404, "找不到脚本版本预览")
            return self._script_file(script_id, "previews", f"{version}.svg").read_bytes(), "image/svg+xml"

    def _require_script(self, project, relative, *, exists=True, tracked=True):
        path = self._path(relative)
        zone, _ = self._zone(project, relative)
        if zone == "milestone":
            raise WorkspaceError(409, "里程碑归档为只读")
        if zone != "scripts" or path.suffix.lower() not in gh_archive.FORMATS:
            raise WorkspaceError(400, "仅「脚本」工作分区内的 .gh 或 .ghx 可进行版本操作")
        row = self._registered(project["scripts"], relative)
        if tracked and row is None:
            raise WorkspaceError(404, "此脚本尚未纳入版本管理")
        if exists:
            self._file(relative, "script")
        return path, row

    def _script_snapshot(self, script_id, record):
        path = self._script_file(script_id, "snapshots", f"{record['version_id']}.{record['format']}")
        if sha256(path) != record["sha256"]:
            raise LedgerConflict("脚本快照的 SHA-256 校验失败")
        return path

    def _prepare_script_version(self, script_id, state, source, owner, message, request_id, operation, digest):
        vid = f"v{len(state['versions']) + 1}"
        format = source.suffix[1:].lower()
        snapshot = self._script_file(script_id, "snapshots", f"{vid}.{format}")
        self._replace_copy(source, snapshot, digest, snapshot.parent)
        summary = gh_archive.working_summary(snapshot)
        svg = self._script_file(script_id, "previews", f"{vid}.svg")
        gh_archive.write_canvas_svg(summary, svg)
        meta = {**summary, "version_id": vid, "preview_file": svg.name}
        write_json(self._script_file(script_id, "meta", f"{vid}.json"), meta)
        return {"version_id": vid, "parent_id": state["head"], "owner": owner, "message": message,
                "created_at": timestamp(), "sha256": digest, "format": format,
                "request_id": request_id, "operation": operation}

    def _publish_script_version(self, script_id, state, record):
        state["head"] = record["version_id"]
        state["versions"].append(record)
        write_json(self._script_file(script_id, "state.json"), state)

    @staticmethod
    def _script_replay(state, request_id, operation, owner, message):
        if request_id is not None:
            for version in state["versions"]:
                if version["request_id"] == request_id and version["operation"] != "restore":
                    if (version["operation"], version["owner"], version["message"]) != (operation, owner, message):
                        raise LedgerConflict("此提交编号已用于其他版本请求")
                    return version
        return None

    def track_script(self, relative, owner, message, request_id=None):
        with self._locked() as project:
            path, row = self._require_script(project, relative, tracked=False)
            if row:
                script_id = row["script_id"]
                if not self._script_replay(self._script_state(script_id), request_id, "track", owner, message):
                    raise LedgerConflict("此脚本已纳入版本管理")
            else:
                script_id = f"s_{uuid4().hex}"
                root = self._script_root(script_id)
                root.parent.mkdir(exist_ok=True)
                root.mkdir()
                state = {"head": None, "versions": [], "pending_restores": {}}
                try:
                    for name in ("snapshots", "previews", "meta", "staged"):
                        (root / name).mkdir()
                    digest = sha256(path)
                    record = self._prepare_script_version(script_id, state, path, owner, message, request_id,
                                                          "track", digest)
                    if sha256(path) != digest:
                        raise LedgerConflict("纳管期间脚本发生变化，请保存完成后重试")
                    self._publish_script_version(script_id, state, record)
                    project["scripts"][script_id] = {"script_id": script_id, "rel_path": relative}
                    self._save(project)
                except Exception:
                    stored = read_json(self._internal("project.json"))
                    if script_id not in stored.get("scripts", {}):
                        shutil.rmtree(root)
                    raise
            return {"script_id": script_id, "detail": self._script_detail(project, relative)}

    def _record_script(self, script_id, state, path, owner, message, request_id=None):
        replay = self._script_replay(state, request_id, "record", owner, message)
        if replay:
            return replay
        digest = sha256(path)
        if digest == head_record(state)["sha256"]:
            raise LedgerConflict("脚本相对 HEAD 没有变化")
        record = self._prepare_script_version(script_id, state, path, owner, message, request_id, "record", digest)
        if sha256(path) != digest:
            raise LedgerConflict("提交期间脚本发生变化，请保存完成后重试")
        self._publish_script_version(script_id, state, record)
        return record

    def record_script(self, relative, owner, message, request_id=None):
        with self._locked() as project:
            path, row = self._require_script(project, relative)
            script_id = row["script_id"]
            record = self._record_script(script_id, self._script_state(script_id), path, owner, message, request_id)
            return {"version": self._script_version_view(script_id, record),
                    "detail": self._script_detail(project, relative)}

    def relink_script(self, script_id, new_path):
        with self._locked() as project:
            row = project["scripts"].get(script_id)
            if row is None:
                raise WorkspaceError(404, "找不到所选受管脚本")
            old_path = self._path(row["rel_path"])
            new, registered = self._require_script(project, new_path, tracked=False)
            if path_key(old_path.parent) != path_key(new.parent):
                raise WorkspaceError(400, "只能接续原目录中的同目录改名")
            if os.path.lexists(old_path) or registered:
                raise LedgerConflict("原工作文件仍存在或新工作文件已被登记")
            gh_archive.parse_script(new)
            row["rel_path"] = new_path
            self._save(project)
            return {"script_id": script_id, "detail": self._script_detail(project, new_path)}

    def _script_compare_paths(self, project, relative, old, new):
        path, row = self._require_script(project, relative, exists=new == "working")
        script_id = row["script_id"]
        state = self._script_state(script_id)
        source = self._script_snapshot(script_id, self._version(state, old))
        target = path if new == "working" else self._script_snapshot(script_id, self._version(state, new))
        return script_id, state, path, source, target

    def script_diff(self, relative, old, new):
        with self._locked() as project:
            _, _, _, source, target = self._script_compare_paths(project, relative, old, new)
            return {"old_version": old, "new_version": new, **gh_archive.compare_scripts(source, target)}

    def _script_restore_plan(self, path, source, target, old, new, mode, param_guids):
        if mode not in ("params", "full"):
            raise WorkspaceError(400, "请选择仅恢复参数值或整版回滚")
        if mode == "params":
            plan = gh_archive.preview_param_restore(source, target, param_guids)
            expected_suffix = target.suffix
        else:
            blockers = ["来源与目标档案内容相同"] if sha256(source) == sha256(target) else []
            plan = {"mode": mode, "blockers": blockers, "warnings": [], "param_changes": [],
                    "skipped_params": [], "summary": {"changed_param_count": 0, "skipped_count": 0}}
            expected_suffix = source.suffix
        if expected_suffix.lower() != path.suffix.lower():
            plan["blockers"].append("恢复副本的档案格式必须与当前脚本扩展名一致")
        return {**plan, "old_version": old, "new_version": new, "can_execute": not plan["blockers"]}

    def script_restore_preview(self, relative, old, new, mode, param_guids=None):
        with self._locked() as project:
            _, _, path, source, target = self._script_compare_paths(project, relative, old, new)
            return self._script_restore_plan(path, source, target, old, new, mode, param_guids)

    def _script_staged_path(self, script_id, restore_id, format):
        if not isinstance(restore_id, str) or not RESTORE_ID.fullmatch(restore_id):
            raise WorkspaceError(404, "找不到脚本恢复确认副本")
        return self._script_file(script_id, "staged", f"{restore_id}.{format}")

    def script_restore_stage(self, relative, old, new, mode, param_guids=None):
        with self._locked() as project:
            script_id, state, path, source, target = self._script_compare_paths(project, relative, old, new)
            target_digest = sha256(target)
            plan = self._script_restore_plan(path, source, target, old, new, mode, param_guids)
            if not plan["can_execute"]:
                raise WorkspaceError(409, "无法生成脚本恢复副本", blockers=plan["blockers"])
            restore_id = f"rst_{uuid4().hex}"
            format = path.suffix[1:].lower()
            staged = self._script_staged_path(script_id, restore_id, format)
            try:
                if mode == "params":
                    summary = gh_archive.apply_param_restore(source, target, staged, param_guids)["summary"]
                    label = f"仅恢复参数值（{summary['changed_param_count']} 项参数）"
                else:
                    self._replace_copy(source, staged, sha256(source), staged.parent)
                    gh_archive.parse_script(staged)
                    summary, label = plan["summary"], f"整版回滚至 {old}"
                if sha256(target) != target_digest:
                    raise LedgerConflict("准备恢复期间目标脚本发生变化，请重试")
                restore = {"restore_id": restore_id, "mode": mode, "source_version": old, "target_version": new,
                           "staged_path": str(staged), "created_at": timestamp(), "format": format,
                           "sha256": sha256(staged), "summary": {**summary, "label": label}}
                state["pending_restores"][restore_id] = restore
                write_json(self._script_file(script_id, "state.json"), state)
            except Exception:
                staged.unlink(missing_ok=True)
                raise
            return {"restore": restore, "detail": self._script_detail(project, relative)}

    @staticmethod
    def _script_pending(state, restore_id):
        restore = state["pending_restores"].get(restore_id)
        if restore is None:
            raise WorkspaceError(404, "找不到脚本恢复确认副本")
        return restore

    def script_restore_apply(self, relative, restore_id, owner):
        with self._locked() as project:
            path, row = self._require_script(project, relative)
            script_id = row["script_id"]
            state = self._script_state(script_id)
            restore = self._script_pending(state, restore_id)
            staged = self._script_staged_path(script_id, restore_id, restore["format"])
            if staged.suffix.lower() != path.suffix.lower():
                raise LedgerConflict("当前脚本已换用其他档案格式，请重新准备恢复副本")
            if sha256(staged) != restore["sha256"]:
                raise LedgerConflict("脚本恢复副本的 SHA-256 校验失败")
            current = sha256(path)
            backup = None
            if current != head_record(state)["sha256"]:
                backup = self._record_script(script_id, state, path, owner, "自动备份：应用脚本恢复前")
                if backup["sha256"] != current:
                    raise LedgerConflict("备份期间脚本发生变化，请重试")
            old = restore["source_version"]
            message = f"仅恢复参数值（自 {old}）" if restore["mode"] == "params" else f"整版回滚至 {old}"
            version = self._prepare_script_version(script_id, state, staged, owner, message, restore_id,
                                                   "restore", restore["sha256"])
            journal = self._internal("project-transaction.json")
            write_json(journal, {"operation": "script_restore", "script_id": script_id, "restore_id": restore_id,
                                 "record": version})

            def recheck_working():
                if sha256(self._file(relative, "script")) != current:
                    raise LedgerConflict("应用期间脚本发生变化，请重试")

            self._replace_copy(staged, path, restore["sha256"], staged.parent, guard=recheck_working)
            self._recover(project)
            if restore_id in self._script_state(script_id)["pending_restores"]:
                raise LedgerConflict("工作文件在发布脚本恢复时再次发生变化")
            backup_view = self._script_version_view(script_id, backup) if backup else None
            return {"applied": True, "backup_version": backup_view,
                    "new_version": self._script_version_view(script_id, version),
                    "detail": self._script_detail(project, relative)}

    def script_restore_discard(self, relative, restore_id):
        with self._locked() as project:
            _, row = self._require_script(project, relative, exists=False)
            script_id = row["script_id"]
            state = self._script_state(script_id)
            restore = self._script_pending(state, restore_id)
            staged = self._script_staged_path(script_id, restore_id, restore["format"])
            staged.unlink(missing_ok=True)
            del state["pending_restores"][restore_id]
            write_json(self._script_file(script_id, "state.json"), state)
            return {"discarded": True, "detail": self._script_detail(project, relative)}

    def open_script(self, relative):
        with self._locked():
            path = self._file(relative, "script")
            self._online()
            source = """
import Rhino
def run_request(request):
    gh = Rhino.RhinoApp.GetPlugInObject("Grasshopper")
    if gh is None:
        raise ValueError("无法加载 Grasshopper")
    gh.ShowEditor()
    return bool(gh.OpenDocument(request["path"]))
"""
            if not run_rhino(self.rhino_port, source, {"path": str(path)}):
                raise WorkspaceError(409, "Grasshopper 无法打开所选脚本")
            return {"opened": True, "path": str(path), "rel_path": relative}
