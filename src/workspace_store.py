"""Public workspace storage API and project index."""

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
from urllib.parse import urlencode

if __package__:
    from . import gh_archive
    from .ledger_core import sha256, timestamp
    from .workspace_archives import WorkspaceArchivesMixin
    from .workspace_models import MODEL_STATUS_ERRORS, WorkspaceModelsMixin, model_status_error
    from .workspace_scripts import WorkspaceScriptsMixin
    from .workspace_common import (
        IGNORED, IGNORED_SUFFIXES, IMAGES, INTERNAL, LEGACY_ZONES, MAX_TEXT, MODEL_ID, NAME_INVALID,
        RESTORE_ID, SCRIPT_ID, TEXTS, ZONES, WorkspaceError, checked_path, file_info, file_lock,
        folder_name, head_record, hide_directory, ignored, info_at, kind_of, known_link,
        milestone_summary, path_key, publish_directory, read_json, read_text, relative_parts,
        root_path, valid_name, visible_entries, write_json,
    )
else:
    import gh_archive
    from ledger_core import sha256, timestamp
    from workspace_archives import WorkspaceArchivesMixin
    from workspace_models import MODEL_STATUS_ERRORS, WorkspaceModelsMixin, model_status_error
    from workspace_scripts import WorkspaceScriptsMixin
    from workspace_common import (
        IGNORED, IGNORED_SUFFIXES, IMAGES, INTERNAL, LEGACY_ZONES, MAX_TEXT, MODEL_ID, NAME_INVALID,
        RESTORE_ID, SCRIPT_ID, TEXTS, ZONES, WorkspaceError, checked_path, file_info, file_lock,
        folder_name, head_record, hide_directory, ignored, info_at, kind_of, known_link,
        milestone_summary, path_key, publish_directory, read_json, read_text, relative_parts,
        root_path, valid_name, visible_entries, write_json,
    )


class WorkspaceStore(WorkspaceModelsMixin, WorkspaceScriptsMixin, WorkspaceArchivesMixin):
    def __init__(self, root, rhino_port=10500):
        self.root = root_path(root)
        self.rhino_port = rhino_port

    @property
    def internal(self):
        return checked_path(self.root, (INTERNAL,), hidden=True)

    def _internal(self, *parts):
        return checked_path(self.internal, parts, hidden=True)

    def _path(self, relative):
        return checked_path(self.root, relative_parts(relative))

    def _reject_nested_archive(self):
        for parent in self.root.parents:
            data = parent / INTERNAL / "project.json"
            if not data.is_file() or data.resolve() != data:
                continue
            lock = checked_path(parent, (INTERNAL, "project.lock"), hidden=True)
            with file_lock(lock):
                project = read_json(data)
                folder = self.root.relative_to(parent).parts[0]
                journal = checked_path(parent, (INTERNAL, "project-transaction.json"), hidden=True)
                pending = read_json(journal) if journal.is_file() else {}
                if (self._milestone(project, folder) or (pending.get("operation") == "milestone"
                        and path_key(pending["milestone"]["folder"]) == path_key(folder))):
                    raise WorkspaceError(409, "里程碑归档为只读，不能在归档中创建或打开工作空间")

    @contextmanager
    def _locked(self, *, initializing=False, recover=True):
        self._reject_nested_archive()
        if initializing:
            if self.root.exists() and not self.root.is_dir():
                raise WorkspaceError(400, "请选择项目目录")
            self.root.mkdir(parents=True, exist_ok=True)
            self.internal.mkdir(exist_ok=True)
        if not self.internal.is_dir():
            self._missing_project()
        with file_lock(self._internal("project.lock")):
            path = self._internal("project.json")
            if initializing:
                if path.exists():
                    raise WorkspaceError(409, "此目录已初始化，请改用「打开项目」")
                yield None
            else:
                if not path.is_file():
                    self._missing_project()
                try:
                    project = read_json(path)
                    self._validate_project(project)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise WorkspaceError(400, "工作空间 project.json 无效") from exc
                if recover:
                    self._recover(project)
                yield project

    def _missing_project(self):
        if (self.root / "state.json").is_file() or (self.internal / "state.json").is_file():
            raise WorkspaceError(409, "此目录为旧版模型仓库，请从旧版仓库入口打开", "LEGACY_REPO")
        raise WorkspaceError(404, "找不到项目工作空间，请先初始化")

    @staticmethod
    def _validate_project(project):
        if (project["schema"] != 2 or not isinstance(project["name"], str)
                or not isinstance(project["created_at"], str) or project["zones"] not in (ZONES, LEGACY_ZONES)
                or not isinstance(project["models"], dict) or not isinstance(project["milestones"], list)):
            raise ValueError("invalid schema")
        for model_id, row in project["models"].items():
            relative = relative_parts(row["rel_path"])
            if (not MODEL_ID.fullmatch(model_id) or row["model_id"] != model_id or len(relative) < 2
                    or relative[0] != ZONES["models"] or not all(valid_name(part) and not ignored(part)
                                                               for part in relative)
                    or Path(relative[-1]).suffix.lower() != ".3dm"):
                raise ValueError("invalid model")
        project["zones"] = ZONES
        scripts = project.setdefault("scripts", {})
        if not isinstance(scripts, dict):
            raise ValueError("invalid scripts")
        for script_id, row in scripts.items():
            parts = relative_parts(row["rel_path"])
            if (not SCRIPT_ID.fullmatch(script_id) or row["script_id"] != script_id or len(parts) < 2
                    or parts[0] != ZONES["scripts"] or not all(valid_name(part) and not ignored(part) for part in parts)
                    or Path(parts[-1]).suffix.lower() not in gh_archive.FORMATS):
                raise ValueError("invalid script")
        for row in project["milestones"]:
            if not valid_name(row["folder"]) or row["folder"] in LEGACY_ZONES.values() or ignored(row["folder"]):
                raise ValueError("invalid milestone")
            if not isinstance(row["models"], list) or not isinstance(row["created_at"], str):
                raise ValueError("invalid milestone")

    def _save(self, project):
        write_json(self._internal("project.json"), project)

    def init_workspace(self, name, create_zones=True):
        if not isinstance(name, str) or not name.strip() or "\0" in name:
            raise WorkspaceError(400, "请输入项目名称")
        if type(create_zones) is not bool:
            raise WorkspaceError(400, "请确认是否创建标准工作分区")
        with self._locked(initializing=True):
            zones = [self._path(zone) for zone in ZONES.values()] if create_zones else []
            if any(zone.exists() and not zone.is_dir() for zone in zones):
                raise WorkspaceError(409, "工作分区名称已被文件占用")
            for zone in zones:
                zone.mkdir(exist_ok=True)
            self._internal("models").mkdir(exist_ok=True)
            self._internal("scripts").mkdir(exist_ok=True)
            project = {"schema": 2, "name": name.strip(), "created_at": timestamp(),
                       "zones": ZONES, "models": {}, "scripts": {}, "milestones": []}
            self._save(project)
            hide_directory(self.internal)
            return self._summary(project, {})

    def open_workspace(self):
        return self.workspace_summary()

    def workspace_summary(self):
        with self._locked() as project:
            return self._summary(project, self._catalog_models(project["models"]))

    @staticmethod
    def _milestone(project, folder):
        return next((row for row in project["milestones"]
                     if path_key(row["folder"]) == path_key(folder)), None)

    def _zone(self, project, relative):
        if not relative:
            return "root", None
        first = relative.split("/", 1)[0]
        milestone = self._milestone(project, first)
        if milestone:
            return "milestone", milestone
        for key, value in ZONES.items():
            if first == value:
                return key, None
        return "other", None

    @staticmethod
    def _checkout_summary(model, state):
        checkouts = [
            {"model_id": model["model_id"], "model_rel_path": model["rel_path"],
             "model_path": model["rel_path"],
             "model_name": Path(model["rel_path"]).name,
             "checkout_id": row["checkout_id"], "owner": row["owner"], "container_path": row["container_path"],
             "base_version": row["baseline"], "created_at": row["created_at"], "work_copy": row["work_copy"],
             "container_id": row["container_id"], "scope": row["scope"], "scope_items": row["scope_items"],
             "includes_structure": row["includes_structure"]}
            for row in state["checkouts"]
        ]
        if not all(isinstance(row["created_at"], str) for row in checkouts):
            raise ValueError("签出记录时间无效")
        return checkouts

    def _catalog_models(self, registered):
        models = {}
        for model_id, entry in registered.items():
            try:
                models[model_id] = self._model_state(entry)
            except MODEL_STATUS_ERRORS as exc:
                models[model_id] = {**entry, "status_error": model_status_error(exc)}
        return models

    def _summary(self, project, models, scripts=None):
        if scripts is None:
            scripts = self._script_states(project)
        checkouts = [row for model in models.values() for row in model.get("workspace_checkouts", [])]
        checkouts.sort(key=lambda row: row["created_at"], reverse=True)
        model_warnings = []
        for model in models.values():
            if "status_error" in model:
                warning = {"status_error": model["status_error"]}
            elif recovery_warning := model["state"].get("recovery_warning"):
                warning = {"recovery_warning": recovery_warning}
            else:
                continue
            model_warnings.append({"model_id": model["model_id"], "rel_path": model["rel_path"], **warning})
        milestones = sorted(project["milestones"], key=lambda row: row["created_at"], reverse=True)
        return {"root": str(self.root), "name": project["name"], "created_at": project["created_at"],
                "zones": project["zones"], "tracked_model_count": len(models),
                "dirty_model_count": sum(model.get("dirty") is True for model in models.values()),
                "tracked_script_count": len(scripts), "dirty_script_count": sum(row["dirty"] for row in scripts.values()),
                "active_checkout_count": len(checkouts), "active_checkouts": checkouts,
                "model_warnings": model_warnings,
                "milestone_count": len(milestones), "milestones": list(map(milestone_summary, milestones))}

    @staticmethod
    def _registered(models, relative):
        return next((row for row in models.values() if path_key(row["rel_path"]) == path_key(relative)), None)

    @staticmethod
    def _missing(models, directory):
        return [model for model in models.values() if model.get("exists") is False
                and path_key(model["rel_path"].rpartition("/")[0]) == path_key(directory)]

    @staticmethod
    def _missing_entry(row, id_key="model_id"):
        path = row["rel_path"]
        head = head_record(row["state"])
        return {id_key: row[id_key], "filename": Path(path).name, "rel_path": path,
                "head": head["version_id"], "head_message": head["message"]}

    def _rename_candidates(self, path, missing, id_key="model_id"):
        if not missing:
            return []
        digest = sha256(path)
        matches = [model for model in missing if any(row.get("sha256") == digest
                                                     for row in model["state"]["versions"])]
        candidates = []
        for item in matches or missing:
            row = self._missing_entry(item, id_key)
            candidates.append({id_key: row[id_key], "old_filename": row["filename"],
                               "old_rel_path": row["rel_path"], "head": row["head"],
                               "head_message": row["head_message"],
                               "confidence": "exact" if matches else "same_dir"})
        return candidates

    def _entry(self, project, relative, path, info, models, missing, scripts, missing_scripts):
        zone, milestone = self._zone(project, relative)
        kind = kind_of(path, info)
        entry = {"name": path.name, "rel_path": relative, "kind": kind, "zone": zone,
                 **file_info(info), "preview_url": None}
        if milestone:
            entry["milestone_info"] = milestone_summary(milestone)
        if kind == "model":
            model = self._registered(models, relative)
            details = {"trackable": zone == "models", "tracked": model is not None,
                       "in_milestone": milestone is not None, "rename_candidates": []}
            if model and "status_error" in model:
                details.update(model_id=model["model_id"], status_error=model["status_error"])
            elif model:
                ledger, state = model["ledger"], model["state"]
                head = self._version_view(ledger, model["head"])
                entry["preview_url"] = head["preview_url"]
                details.update(model_id=model["model_id"], head=state["head"], head_message=head["message"],
                               version_count=sum(v["kind"] == "version" for v in state["versions"]),
                               dirty=model["dirty"],
                               checkouts=state["checkouts"], pending_restore_count=len(self._pending(ledger)))
                if recovery_warning := state.get("recovery_warning"):
                    details["recovery_warning"] = recovery_warning
            elif milestone:
                details.update(self._archived_view(project, milestone, relative))
                entry["preview_url"] = details["archived_preview_url"]
            elif zone == "models":
                details["rename_candidates"] = self._rename_candidates(path, missing)
            entry["model_info"] = details
        elif kind == "script":
            details, preview = self._script_entry(relative, path, zone, milestone, scripts, missing_scripts)
            entry.update(script_info=details, preview_url=preview)
        elif kind == "image":
            query = urlencode({"ws": str(self.root), "path": relative})
            entry["preview_url"] = f"/api/ws/file/raw?{query}"
        return entry

    def list_tree(self, rel_path=""):
        with self._locked() as project:
            folder = self._path(rel_path)
            if not folder.is_dir():
                raise WorkspaceError(404, "找不到所选目录")
            zone, milestone = self._zone(project, rel_path)
            models = self._catalog_models(project["models"])
            scripts = self._script_states(project)
            workspace = self._summary(project, models, scripts)
            missing = self._missing(models, rel_path) if zone == "models" else []
            missing_scripts = self._missing(scripts, rel_path) if zone == "scripts" else []
            entries = []
            readme = None
            for path, info in visible_entries(folder):
                relative = path.relative_to(self.root).as_posix()
                entry = self._entry(project, relative, path, info, models, missing, scripts, missing_scripts)
                entries.append(entry)
                if (entry["kind"] == "text" and path.name.casefold() == "readme.md"
                        and (readme is None or path.name == "README.md")):
                    readme = {"rel_path": relative, "content": read_text(path)["content"]}
            ordered = {name: index for index, name in enumerate(
                [*ZONES.values(), *(row["folder"] for row in workspace["milestones"])])}

            def sort_key(entry):
                index = ordered.get(entry["name"]) if not rel_path and entry["kind"] == "folder" else None
                if index is not None:
                    return 0, index, ""
                return (1 if entry["kind"] == "folder" else 2), 0, entry["name"].casefold()

            entries.sort(key=sort_key)
            breadcrumbs = [{"label": project["name"], "path": ""}]
            parts = relative_parts(rel_path)
            for index, part in enumerate(parts, start=1):
                breadcrumbs.append({"label": part, "path": "/".join(parts[:index])})
            return {"workspace": workspace, "path": rel_path, "zone": zone,
                    "milestone": milestone_summary(milestone) if milestone else None,
                    "breadcrumbs": breadcrumbs, "entries": entries, "active_checkouts": workspace["active_checkouts"],
                    "missing_models": list(map(self._missing_entry, missing)),
                    "missing_scripts": [self._missing_entry(row, "script_id") for row in missing_scripts],
                    "readme": readme}

    def mkdir(self, parent_rel, name):
        name = folder_name(name)
        with self._locked() as project:
            parent = self._path(parent_rel)
            if self._zone(project, parent_rel)[0] == "milestone":
                raise WorkspaceError(409, "里程碑归档为只读")
            if not parent.is_dir():
                raise WorkspaceError(404, "找不到父目录")
            relative = "/".join(filter(None, (parent_rel, name)))
            path = self._path(relative)
            if os.path.lexists(path):
                raise WorkspaceError(409, "同名文件或目录已存在")
            path.mkdir()
            return {"path": relative}

    def _file(self, relative, kind):
        path = self._path(relative)
        info = info_at(path)
        if info is None:
            raise WorkspaceError(404, "找不到所选文件")
        if kind_of(path, info) != kind:
            raise WorkspaceError(400, "所选文件的类型不支持此操作")
        return path

    def read_raw_image(self, rel_path):
        with self._locked():
            path = self._file(rel_path, "image")
            return path.read_bytes(), IMAGES[path.suffix.lower()]

    def read_text_file(self, rel_path):
        with self._locked():
            path = self._file(rel_path, "text")
            return {"rel_path": rel_path, "name": path.name, "ext": path.suffix.lower(), **read_text(path)}

    def _recover(self, project, *, adapter=None):
        """Finish interrupted cross-file transactions under the project lock."""
        journal = self._internal("project-transaction.json")
        if not journal.is_file():
            return
        entry = read_json(journal)
        operation = entry["operation"]
        cleanup_pending = False
        if operation == "relink":
            model = project["models"][entry["model_id"]]
            relative = entry["new_path"]
            working = self._path(relative)
            ledger = self._ledger(model["model_id"])
            with ledger._locked():
                state = ledger._read()
                state["working_file"] = str(working)
                state["name"] = working.name
                ledger._save(state)
            model["rel_path"] = relative
            self._save(project)
        elif operation == "milestone":
            milestone = entry["milestone"]
            target = self._path(milestone["folder"])
            info = info_at(target)
            if info is not None and [info.st_dev, info.st_ino] == entry["identity"]:
                if not self._milestone(project, target.name):
                    project["milestones"].append(milestone)
                    self._save(project)
            stage = self._internal(entry["stage"])
            if stage.is_dir():
                shutil.rmtree(stage)
        elif operation == "switch":
            model = project["models"][entry["model_id"]]
            working = self._path(model["rel_path"])
            ledger = self._ledger(model["model_id"])
            with ledger._locked():
                state = ledger._read()
                if state["head"] == entry["previous"] and sha256(working) == entry["digest"]:
                    target = state["versions"][entry["target"]]
                    if target["sha256"] != entry["digest"] or state["checkouts"]:
                        raise WorkspaceError(409, "切换中断，请核对工作文件和签出状态")
                    state["head"] = target["version_id"]
                    state.pop("draft", None)
                    ledger._save(state)
        elif operation == "restore":
            model = project["models"][entry["model_id"]]
            ledger = self._ledger(model["model_id"])
            state = ledger.status()
            restore_id = entry["restore_id"]
            output, meta = self._restore_paths(ledger, restore_id)
            working = self._path(model["rel_path"])
            if any(row["request_id"] == f"restore:{restore_id}" for row in state["versions"]):
                cleanup_pending = self._cleanup_review(working, output, meta, adapter)
            else:
                if working.is_file() and sha256(working) == entry["digest"]:
                    previous = self._version(state, entry["previous"])
                    self._replace_copy(ledger._version_path(previous), working, previous["sha256"], output.parent)
        elif operation == "script_restore":
            script_id, restore_id = entry["script_id"], entry["restore_id"]
            state = self._script_state(script_id)
            record = entry["record"]
            working = self._path(project["scripts"][script_id]["rel_path"])
            pending = state["pending_restores"].get(restore_id)
            if pending and working.is_file() and sha256(working) == record["sha256"]:
                self._script_snapshot(script_id, record)
                del state["pending_restores"][restore_id]
                self._publish_script_version(script_id, state, record)
            if restore_id not in state["pending_restores"]:
                staged = self._script_staged_path(script_id, restore_id, record["format"])
                try:
                    staged.unlink(missing_ok=True)
                except PermissionError:
                    # The committed result is valid; retry cleanup on the next request.
                    return True
        else:
            raise WorkspaceError(400, "无法识别工作空间的未完成事务")
        journal.unlink()
        return cleanup_pending


def init_workspace(root, name, create_zones=True):
    return WorkspaceStore(root).init_workspace(name, create_zones)


def open_workspace(root):
    return WorkspaceStore(root).open_workspace()


def workspace_summary(root):
    return WorkspaceStore(root).workspace_summary()


def list_tree(root, rel_path=""):
    return WorkspaceStore(root).list_tree(rel_path)


def mkdir(root, parent_rel, name):
    return WorkspaceStore(root).mkdir(parent_rel, name)


def read_raw_image(root, rel_path):
    return WorkspaceStore(root).read_raw_image(rel_path)


def read_text_file(root, rel_path):
    return WorkspaceStore(root).read_text_file(rel_path)


def model_detail(root, rel_path):
    return WorkspaceStore(root).model_detail(rel_path)


def track_model(root, rel_path, owner, message, request_id=None, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).track_model(rel_path, owner, message, request_id)


def record_model(root, rel_path, owner, message, request_id=None, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).record_model(rel_path, owner, message, request_id)


def relink_model(root, model_id, new_path):
    return WorkspaceStore(root).relink_model(model_id, new_path)


def model_layers(root, rel_path, old, new, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).model_layers(rel_path, old, new)


def model_diff(root, rel_path, old, new, layer, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).model_diff(rel_path, old, new, layer)


def restore_preview(root, rel_path, old, new, layer, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).restore_preview(rel_path, old, new, layer)


def restore_stage(root, rel_path, old, new, layer, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).restore_stage(rel_path, old, new, layer)


def restore_apply(root, rel_path, restore_id, owner, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).restore_apply(rel_path, restore_id, owner)


def restore_discard(root, rel_path, restore_id):
    return WorkspaceStore(root).restore_discard(rel_path, restore_id)


def checkout_model(root, rel_path, owner, container=None, *, containers=None, include_structure=False, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).checkout_model(
        rel_path, owner, container, containers=containers, include_structure=include_structure)


def expand_checkout_model(root, rel_path, checkout_id, owner, containers=None, *, include_structure=False, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).expand_checkout_model(
        rel_path, checkout_id, owner, containers, include_structure=include_structure)


def checkin_model(root, rel_path, checkout_id, owner, message, request_id=None, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).checkin_model(rel_path, checkout_id, owner, message, request_id)


def release_model(root, rel_path, checkout_id, owner):
    return WorkspaceStore(root).release_model(rel_path, checkout_id, owner)


def create_milestone(root, name, note, zones, auto_record_dirty, owner, *, rhino_port=10500):
    return WorkspaceStore(root, rhino_port).create_milestone(name, note, zones, auto_record_dirty, owner)


def list_milestones(root):
    return WorkspaceStore(root).list_milestones()
