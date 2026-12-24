"""Durable Rhino edit groups. Project lock orders writers across MCP processes."""

from collections import Counter
import json
from pathlib import Path
from time import time
from uuid import UUID, uuid4

if __package__:
    from .modelledger_paths import user_state_directory
    from .ledger_core import LedgerBlocked, LedgerConflict, sha256
    from .rhino_layer_fingerprint import ARCHIVE
    from .rhino_adapter import RhinoAdapter
    from .rhino_host import run
    from .rhino_layer_changes import compare_layer_indexes
    from .rhino_preview import read_layer_index, rebuild_layer_index
    from .workspace_common import read_json, write_json
    from .workspace_store import WorkspaceStore
else:
    from modelledger_paths import user_state_directory
    from ledger_core import LedgerBlocked, LedgerConflict, sha256
    from rhino_layer_fingerprint import ARCHIVE
    from rhino_adapter import RhinoAdapter
    from rhino_host import run
    from rhino_layer_changes import compare_layer_indexes
    from rhino_preview import read_layer_index, rebuild_layer_index
    from workspace_common import read_json, write_json
    from workspace_store import WorkspaceStore


HOST = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8") for name in (
    "rhino_file3dm.py", "rhino_ledger_host.py", "rhino_layer_fingerprint.py", "rhino_recovery_host.py"))


def recovery_enabled():
    try:
        settings = read_json(user_state_directory() / "rhino-auto-record.json")
    except FileNotFoundError:
        return False
    if not isinstance(settings, dict) or type(settings.get("enabled")) is not bool:
        raise ValueError("Agent 编辑接管设置无效，请检查 rhino-auto-record.json")
    return settings["enabled"]


def set_recovery_enabled(enabled):
    if type(enabled) is not bool:
        raise ValueError("Agent 检查点开关只接受布尔值")
    folder = user_state_directory()
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / "rhino-auto-record.json", {"enabled": enabled})


def display_only(before, after):
    a, b = before.get("display"), after.get("display")
    return bool(a and b and a.get("model") and a["model"] == b.get("model")
                and a.get("document") and a["document"] == b.get("document")
                and a.get("view") and b.get("view") and a["view"] != b["view"])


def changed(before, after):
    return any(changes(before, after)) or before.get("display") != after.get("display")


def changes(before, after):
    if before.get("algorithm") != after.get("algorithm"):
        raise ValueError("恢复点图层指纹的算法版本不一致")
    if "algorithm" in before:
        result = compare_layer_indexes(before, after)
        paths = {(row["new"] or row["old"])["full_path"]
                 for row in result["layers"] if row["states"] != ["unchanged"]}
        return sorted(paths), "changed" in result["shared"].values()
    a, b = before["layers"], after["layers"]
    layers = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
    return layers, before["shared"] != after["shared"]


def edit_failed(response):
    if "error" in response or response.get("result", {}).get("isError"):
        return True
    for block in response.get("result", {}).get("content", []):
        try:
            item = json.loads(block.get("text", ""))
        except ValueError:
            continue
        if isinstance(item, dict) and "error" in item:
            return True
    return False


def clean_note(value):
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= 80 else text[:79] + "…"


def edit_message(edit):
    """Readable checkpoint message. Session, tool and layer list stay in the group record."""
    message = edit.get("note")
    if not message:
        layers = edit["layers"]
        places = Counter((path.split("::")[-2:-1] or [path])[0] for path in layers)
        if len(layers) == 1:
            message = layers[0].split("::")[-1]
        elif layers:
            message = places.most_common(1)[0][0]
            message += f"等 {len(places)} 处" if len(places) > 1 else ""
            message += f"，{len(layers)} 个图层"
        else:
            message = "材质、图块等共享资源" if edit["shared"] else "无图层变化"
        message = "未填说明：" + message
    return message + ("（执行报错）" if edit["result"] != "ok" else "")


class Recovery:
    def __init__(self, root, port, owner, session, idle=90, *, locked_store=None):
        self.store = locked_store or WorkspaceStore(root, port)
        self.port, self.owner, self.session, self.idle = port, owner, session, idle
        self.folder = self.store._internal("recovery")
        if locked_store is None:
            with self.store._locked():
                self.folder.mkdir(exist_ok=True)
        self.state = self._file("current.json")

    def _file(self, name):
        return self.store._internal("recovery", name)

    def _current(self):
        if not self.state.exists():
            return {}
        return read_json(self._file(UUID(read_json(self.state)["id"]).hex + ".json"))

    def _host(self, request):
        return run(self.port, HOST, request)

    def _snapshot(self, doc, *, legacy=False):
        path = self._file("capture-" + uuid4().hex + ".3dm")
        result = self._host({"doc": doc, "path": str(path), "legacy": legacy})
        return dict(result, file=path.name, sha256=sha256(path))

    def _save(self, group):
        write_json(self._file(group["id"] + ".json"), group)
        if not self.state.exists() or read_json(self.state)["id"] != group["id"]:
            write_json(self.state, {"id": group["id"]})

    def _ledger(self, model):
        return self.store._ledger(model, RhinoAdapter(self.port))

    def _verified_path(self, model, record):
        if "checkpoint" in record:
            ledger = self._ledger(model)
            row = ledger._read()["versions"][record["checkpoint"]]
            path = ledger._repo_path(row["snapshot"], "snapshots")
            if row["sha256"] != record["sha256"]:
                raise LedgerBlocked("检查点摘要不匹配")
        else:
            path = self._file(record["file"])
        if sha256(path) != record["sha256"]:
            raise LedgerBlocked("恢复副本校验失败")
        return path

    def _publish(self, group, capture, key, message, previous=None):
        ledger = self._ledger(group["model"])
        # Rhino rewrites timestamps and thumbnails on every capture. Verify both
        # fingerprint sets and the prior snapshot before reusing a checkpoint.
        if (previous and previous.get("checkpoint") == group["head"]
                and previous.get("algorithm") == capture.get("algorithm")
                and not changed(previous, capture)):
            self._verified_path(group["model"], previous)
            return dict(previous)
        path = self._verified_path(group["model"], capture)
        if key.startswith("before-") and capture.get("modified") is False and capture.get("display"):
            # Reuse a verified, clean disk baseline after manual presentation edits.
            # The live 3dm capture itself differs in timestamps and thumbnail bytes.
            head = ledger._read()["versions"][group["head"]]
            proof = head.get("display_proof", {})
            if (head.get("display_parent") and all(proof.get(k) == capture["display"][k] for k in ("model", "view", "document"))
                    and Path(group["doc"][2]).is_file() and sha256(Path(group["doc"][2])) == head["sha256"]):
                ledger._version_path(head)
                record = dict(capture, checkpoint=group["head"], sha256=head["sha256"])
                record.pop("file")
                return record
        presentation = bool(not key.startswith("before-") and group["edits"][-1].get("display_only"))
        row = ledger.checkpoint(path, group["owner"], group["id"] + "-" + key, message,
                                source="agent", session=group["session"],
                                expected_head=group["head"], display_edit=presentation)["version"]
        if row["sha256"] != capture["sha256"]:
            raise LedgerBlocked("恢复副本在检查点写入期间变化")
        record = dict(capture, checkpoint=row["version_id"])
        record.pop("file")
        if "algorithm" in capture and read_layer_index(ledger.root, row) is None:
            try:
                rebuild_layer_index(ledger.root, Path(row["snapshot"]), row, lambda _: capture)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                record["index_warning"] = str(exc)
        return record

    def _publish_after(self, group):
        edit = group["edits"][-1]
        capture = group["after"]
        try:
            after = self._publish(group, capture, str(len(group["edits"])), edit_message(edit), edit["before"])
            edit["after"] = after["checkpoint"]
            group.update(after=after, head=after["checkpoint"], status="pending")
            group.pop("error", None)
            self._save(group)
        except Exception as exc:
            group.update(status="archive_failed", error=str(exc))
            self._save(group)
            raise
        # Only remove staging files after their replacement is durable.
        name = capture["file"]
        if name.startswith("capture-") and name.endswith(".3dm") and Path(name).name == name:
            self._file(name).unlink(missing_ok=True)

    def _settle(self, group):
        if not group or group["status"] in ("recorded", "unchanged", "parked", "boundary"):
            return group
        if group["status"] == "interrupted":
            raise LedgerBlocked("上次编辑结果不确定，请核对现场后用 ledger_finish 确认重新捕获")
        if "file" in group["after"]:
            self._publish_after(group)
        try:
            if self._ledger(group["model"]).status()["head"] != group["head"]:
                raise LedgerConflict("恢复点建立后当前位置已变化，请核对")
            self._verified_path(group["model"], group["after"])
        except Exception as exc:
            group.update(status="archive_failed", error=str(exc))
            self._save(group)
            raise
        if changed(group["before"], group["after"]):
            group.update(status="recorded", version=group["after"]["checkpoint"])
        else:
            group.update(status="unchanged")
        self._save(group)
        return group

    def status(self, group_id=None):
        with self.store._locked():
            group = self._current()
            if group_id and group_id != group.get("id"):
                return read_json(self._file(UUID(group_id).hex + ".json"))
            return group

    def display_status(self, since):
        with self.store._locked() as project:
            doc = self._host({})
            data = {"document": doc[2], "registered": False, "enabled": recovery_enabled()}
            path = Path(doc[2]).resolve()
            if path.is_relative_to(self.store.root):
                row = self.store._registered(project["models"], path.relative_to(self.store.root).as_posix())
                if row:
                    data.update(registered=True, **self._ledger(row["model_id"]).display_summary(since))
            return self.checked_status(data)

    def checked_status(self, data):
        group = self._current()
        data["workspace_group"] = {k: group[k] for k in
                                   ("id", "status", "owner", "version", "error", "doc") if k in group}
        if group.get("status") in ("archive_failed", "interrupted", "pending") or group.get("error"):
            for field in ("review_required", "display_only", "review_scope"):
                data.pop(field, None)
        return data

    def finish(self, *, confirm=None, park=None, idle=False, own=False):
        with self.store._locked():
            group = self._current()
            if not group or (own and group["session"] != self.session):
                return {}
            if idle and (time() < group["deadline"] or group["status"] != "pending"):
                return {}
            if park:
                if confirm or park != group["id"] or group["status"] not in ("interrupted", "archive_failed"):
                    raise LedgerBlocked("只能搁置指定的中断或存档失败组")
                group.update(previous_status=group["status"], status="parked")
                self._save(group)
                return group
            if confirm:
                if group["status"] != "interrupted" or confirm != group["id"]:
                    raise LedgerBlocked("待确认的恢复点不匹配")
                after = self._snapshot(group["doc"], legacy="algorithm" not in group["before"])
                self._complete(group, after)
            return self._settle(group)

    def _complete(self, group, after):
        if reason := after.get("layer_index_error"):
            self._use_legacy_fingerprints(group, reason)
        edit = group["edits"][-1]
        layers, shared = changes(edit["before"], after)
        edit.pop("display_only", None)
        edit.pop("more_hidden", None)
        edit.update(after=after["file"], layers=layers, shared=shared)
        before = edit["before"]
        increased = [k for k, count in after.get("hidden", {}).items()
                     if count > before.get("hidden", {}).get(k, 0)]
        if (display_only(before, after) and not shared and edit.get("result") == "ok"
                and not any(ARCHIVE.search(name) for name in layers)):
            edit["display_only"] = True
        elif increased:
            edit["more_hidden"] = (sorted(after["layers"][key]["full_path"] for key in increased)
                                   if "algorithm" in after else increased)
        group.update(after=after, deadline=time() + self.idle, status="pending")
        self._save(group)

    def _use_legacy_fingerprints(self, group, reason):
        # A new-format group can first encounter an unsupported object after an edit.
        # Re-read its existing snapshots so settlement compares like with like.
        references = [(group, "before")]
        references.extend((edit, "before") for edit in group["edits"])
        converted = {}
        for owner, key in references:
            record = owner.get(key)
            if not record or "algorithm" not in record:
                continue
            digest = record["sha256"]
            if digest not in converted:
                path = self._verified_path(group["model"], record)
                converted[digest] = self._host({"read_path": str(path)})
                if sha256(path) != digest:
                    raise LedgerBlocked("重算指纹期间恢复副本发生变化")
            owner[key] = {**converted[digest], **{k: record[k] for k in
                          ("file", "checkpoint", "sha256", "modified") if k in record}}
        group["layer_index_error"] = reason

    def edit(self, name, request_id, invoke, *, expected_doc=None, note=None):
        with self.store._locked() as project:
            # Read once per operation. A toggle never splits an in-flight edit.
            enabled = recovery_enabled()
            doc = self._host({})
            if expected_doc is not None and expected_doc != doc:
                raise LedgerBlocked("Rhino 文档已切换，请重新选择 slot")
            group = self._current()
            if group.get("status") == "pending" and "file" in group["after"]:
                self._settle(group)  # previous process stopped between capture and publication
            previous = group
            # The official router's open_doc imports into the current model.
            boundary = name in ("close_doc", "save_doc", "close_slot") or (
                name == "open_doc" and expected_doc is None)
            if group and group["status"] in ("pending", "interrupted", "archive_failed"):
                if (group["doc"] != doc or group["session"] != self.session
                        or group["owner"] != self.owner or time() >= group["deadline"]
                        or group["status"] != "pending" or boundary or not enabled):
                    self._settle(group)
            if not group or group["status"] != "pending":
                group = None

            path = Path(doc[2])
            if path.is_relative_to(self.store.internal):
                raise LedgerBlocked("禁止编辑内部存档，请先复制到工作目录")
            if not path.is_relative_to(self.store.root):
                return invoke(), {"status": "unmanaged"}
            relative = path.relative_to(self.store.root).as_posix()
            if self.store._zone(project, relative)[0] == "milestone":
                raise LedgerBlocked("里程碑只读")
            if not self.store._registered(project["models"], relative):
                return invoke(), {"status": "unmanaged"}
            _, row = self.store._require_tracked(project, relative)
            model = row["model_id"]
            ledger = self._ledger(model)
            if not enabled:
                with ledger._locked():
                    if ledger._read()["checkouts"]:
                        raise LedgerBlocked("有活动签出，禁止编辑原模型")
                    return invoke(), {"status": "disabled", "request_id": request_id}
            if ledger.status()["checkouts"]:
                raise LedgerBlocked("有活动签出，禁止自动编辑原模型")
            fallback = group.get("layer_index_error") if group and group["model"] == model else None
            before = self._snapshot(doc, legacy=True) if fallback else self._snapshot(doc)
            fallback = before.get("layer_index_error") or fallback
            if group and (group["model"] != model or group["after"].get("algorithm") != before.get("algorithm")
                          or changed(group["after"], before)):
                # Do not attribute intervening manual edits to the previous group.
                self._settle(group)
                group = None
            head = ledger.status()["head"]
            if group and group["head"] != head:
                raise LedgerBlocked("待结算期间版本已变化")
            if not group:
                group = dict(id=uuid4().hex, doc=doc, model=model, head=head,
                             owner=self.owner, session=self.session, edits=[])
                if fallback:
                    group["layer_index_error"] = fallback
            prior = (previous.get("after") if previous and previous["model"] == model
                     and previous["doc"] == doc else None)
            staged = self._file(before["file"])
            before = self._publish(group, before, f"before-{len(group['edits'])}",
                                   "编辑前自动存档", prior)
            staged.unlink(missing_ok=True)
            group.setdefault("before", before)
            group["head"] = before["checkpoint"]
            with ledger._locked():
                state = ledger._read()
                if state["checkouts"] or state["head"] != group["head"]:
                    raise LedgerBlocked("编辑前版本或签出状态已变化")
                edit = dict(tool=name, request_id=request_id, at=time(), before=before, result="unknown",
                            note=clean_note(note))
                group["edits"].append(edit)
                group.update(status="interrupted", deadline=time() + self.idle)
                self._save(group)
                try:
                    response = invoke()
                except Exception as exc:
                    return None, dict(id=group["id"], status="interrupted", edit="unknown",
                                      recovery=before["checkpoint"], error=str(exc))
                edit["result"] = "error" if edit_failed(response) else "ok"
                report = dict(id=group["id"], recovery=before["checkpoint"], edit=edit["result"],
                              request_id=request_id)
                try:
                    # Lifecycle calls may close the listener or change the path.
                    # Their recovery point belongs exclusively to the departing document.
                    if boundary:
                        group.update(status="boundary")
                        self._save(group)
                        return response, dict(report, status="boundary")
                    after = (self._snapshot(doc, legacy=True) if "algorithm" not in before
                             else self._snapshot(doc))
                    self._complete(group, after)
                    if edit.get("more_hidden"):
                        report.update(more_hidden=edit["more_hidden"],
                                      warning="隐藏对象增加，请核对用途。禁止用隐藏层或对象保存历史版本。")
                except Exception as exc:
                    return response, dict(report, status="interrupted", error=str(exc))
            try:
                self._publish_after(group)
                if edit["result"] == "error" or self.idle == 0:
                    self._settle(group)
            except Exception as exc:
                return response, dict(report, status="archive_failed", error=str(exc))
            if edit.get("display_only"):
                report.update(display_only=True, review_required=False)
            return response, dict(report, status=group["status"], version=group.get("version"),
                                  checkpoint=group["after"]["checkpoint"],
                                  layers=[] if edit.get("display_only") else edit["layers"], shared=edit["shared"])
