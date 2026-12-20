"""Read-only milestone archives and their publication."""

import json
import os
from pathlib import Path
import shutil
import stat
from uuid import uuid4

if __package__:
    from . import gh_archive
    from .ledger_core import LedgerBlocked, LedgerConflict, sha256, timestamp
    from .rhino_adapter import RhinoAdapter
    from .rhino_preview import probe_rhino
    from .workspace_common import (
        WorkspaceError, ZONES, folder_name, head_record, info_at, known_link, milestone_summary,
        path_key, publish_directory, visible_entries, write_json,
    )
else:
    import gh_archive
    from ledger_core import LedgerBlocked, LedgerConflict, sha256, timestamp
    from rhino_adapter import RhinoAdapter
    from rhino_preview import probe_rhino
    from workspace_common import (
        WorkspaceError, ZONES, folder_name, head_record, info_at, known_link, milestone_summary,
        path_key, publish_directory, visible_entries, write_json,
    )


class WorkspaceArchivesMixin:
    def _archived_view(self, project, milestone, relative):
        original = relative.partition("/")[2]
        row = next((item for item in milestone["models"]
                    if path_key(item["source_model_rel_path"]) == path_key(original)), None)
        view = None
        if row and row["model_id"] in project["models"]:
            view = self._version_view(self._ledger(row["model_id"]),
                                      {"version_id": row["version_id"], "sha256": row["head_sha256"]})
        return {"source_model_rel_path": original, "archived_version_id": row["version_id"] if row else None,
                "archived_preview_url": view["preview_url"] if view else None,
                "archived_meta": view["meta"] if view else None, "archived_model": row,
                "milestone": milestone_summary(milestone)}

    def _copy_zone(self, source, destination):
        destination.mkdir()
        count = 0
        info = info_at(source)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise LedgerConflict(f"工作分区已不是目录，无法打包 {source.name}")
        if info is not None:
            for item, info in visible_entries(source):
                output = destination / item.name
                if stat.S_ISDIR(info.st_mode):
                    count += self._copy_zone(item, output)
                else:
                    shutil.copy2(item, output)
                    after = info_at(item)
                    if (after is None or known_link(after) or
                            (after.st_ino, after.st_size, after.st_mtime_ns) !=
                            (info.st_ino, info.st_size, info.st_mtime_ns)):
                        raise LedgerConflict(f"打包期间文件发生变化，请重试 {item.name}")
                    count += 1
        return count

    def _archive_scripts(self, stage, scripts, auto_record_dirty):
        archived = {}
        for script in scripts.values():
            relative = script["rel_path"]
            copy = stage / relative
            if not copy.is_file():
                continue
            head = head_record(script["state"])
            digest = sha256(copy)
            dirty = digest != head["sha256"]
            if auto_record_dirty and dirty:
                raise LedgerConflict(f"打包期间脚本发生变化，请保存完成后重试 {relative}")
            script_id = script["script_id"]
            meta = gh_archive.working_summary(copy) if dirty else self._script_version_view(script_id, head)["meta"]
            archived[relative] = {"script_id": script_id, "version_id": head["version_id"], "sha256": digest,
                                  "message": head["message"], "dirty_at_archive": dirty,
                                  "named_param_count": meta["named_param_count"]}
        # Cache the exact archive copy when there is no identical managed version.
        for copy in (stage / ZONES["scripts"]).rglob("*"):
            if copy.suffix.lower() not in gh_archive.FORMATS or not copy.is_file():
                continue
            row = archived.get(copy.relative_to(stage).as_posix())
            if row and not row["dirty_at_archive"]:
                continue
            try:
                summary = gh_archive.working_summary(copy)
            except gh_archive.ArchiveError:
                if row:
                    raise
                continue
            digest = summary["sha256"]
            svg = self._archive_script_cache(stage, digest, ".svg")
            svg.parent.mkdir(parents=True, exist_ok=True)
            gh_archive.write_canvas_svg(summary, svg)
            meta = {**summary, "version_id": row["version_id"] if row else None, "preview_file": svg.name}
            # This directory is published only after all archive files are ready.
            self._archive_script_cache(stage, digest, ".json").write_text(
                json.dumps(meta, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        return archived

    def create_milestone(self, name, note, zones, auto_record_dirty, owner):
        name = folder_name(name)
        if name in ZONES.values():
            raise WorkspaceError(400, "阶段名称不能使用工作分区名称")
        if (not isinstance(zones, list) or not zones
                or any(zone not in ZONES.values() for zone in zones) or len(set(zones)) != len(zones)):
            raise WorkspaceError(400, "请选择要封存的工作分区")
        if type(auto_record_dirty) is not bool:
            raise WorkspaceError(400, "请确认是否自动记录未存档文件")
        with self._locked() as project:
            target = self.root / name
            if os.path.lexists(target) or self._milestone(project, name):
                raise WorkspaceError(409, "同名阶段目录已存在，无法覆盖")
            models = self._model_states(project)
            scripts = self._script_states(project)
            dirty = [model for model in models.values() if model["dirty"] and ZONES["models"] in zones]
            auto_recorded = []
            if auto_record_dirty and dirty:
                health = probe_rhino(self.rhino_port)
                if not health["online"]:
                    names = [Path(row["rel_path"]).name for row in dirty]
                    raise WorkspaceError(503, "Rhino 未连接，无法自动存档 " + "、".join(names),
                                         dirty_models=[row["rel_path"] for row in dirty])
                if any(model["state"]["checkouts"] for model in dirty):
                    raise LedgerBlocked("未存档模型有活跃签出，请先完成或撤销签出")
                for model in dirty:
                    self._guard_unsaved(self._file(model["rel_path"], "model"), health)
                adapter = RhinoAdapter(self.rhino_port)
                for model in dirty:
                    relative = model["rel_path"]
                    ledger = self._ledger(model["model_id"], adapter, cache=True)
                    self._finish_pending_edit(ledger)
                    result = ledger.record(self._file(relative, "model"), owner, uuid4().hex,
                                           f"阶段封存「{name}」前自动存档")
                    self._after_commit(project, ledger)
                    auto_recorded.append({"model_id": model["model_id"], "rel_path": relative, **result["version"]})
                models = self._model_states(project)
            if auto_record_dirty and ZONES["scripts"] in zones:
                for script_id, script in scripts.items():
                    if script["dirty"]:
                        relative = script["rel_path"]
                        version = self._record_script(script_id, script["state"], self._file(relative, "script"),
                                                      owner, f"阶段封存「{name}」前自动存档")
                        auto_recorded.append({"script_id": script_id, "rel_path": relative, **version})
                scripts = self._script_states(project)
            stage = self._internal(f"tmp_ms_{uuid4().hex}")
            stage.mkdir()
            journal = self._internal("project-transaction.json")
            try:
                count = sum(self._copy_zone(self._path(zone), stage / zone) for zone in zones)
                archived = []
                for model in models.values():
                    relative = model["rel_path"]
                    copy = stage / relative
                    if model["exists"] and copy.is_file():
                        head = head_record(model["state"])
                        digest = sha256(copy)
                        dirty_at_archive = digest != head["sha256"]
                        if auto_record_dirty and dirty_at_archive:
                            raise LedgerConflict(f"打包期间模型发生变化，请保存完成后重试 {relative}")
                        archived.append({"source_model_rel_path": relative, "rel_path": relative,
                                         "model_id": model["model_id"], "version_id": head["version_id"],
                                         "head": head["version_id"], "sha256": digest, "head_sha256": head["sha256"],
                                         "message": head["message"], "dirty_at_archive": dirty_at_archive})
                archived_scripts = self._archive_scripts(stage, scripts, auto_record_dirty)
                milestone = {"id": f"ms_{uuid4().hex}", "name": name, "folder": name, "note": note,
                             "created_at": timestamp(), "zones": zones, "file_count": count,
                             "model_count": len(archived), "models": archived,
                             "script_count": len(archived_scripts), "scripts": archived_scripts}
                identity = stage.stat()
                write_json(journal, {"operation": "milestone", "stage": stage.name, "milestone": milestone,
                                     "identity": [identity.st_dev, identity.st_ino]})
                publish_directory(stage, target)
                self._recover(project)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
                    journal.unlink(missing_ok=True)
            return {"milestone": milestone, "auto_recorded": auto_recorded,
                    "workspace": self._summary(project, models, scripts)}

    def list_milestones(self):
        with self._locked() as project:
            return {"milestones": sorted(project["milestones"], key=lambda row: row["created_at"], reverse=True)}
