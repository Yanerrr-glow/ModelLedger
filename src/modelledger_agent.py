"""Local JSON CLI for ModelLedger project context and issue review."""

import argparse
import json
from pathlib import Path
import sys

if __package__:
    from .ledger_core import LedgerError, sha256, timestamp
    from .rhino_adapter import RhinoAdapter
    from .rhino_host import RhinoConnectionError
    from .workspace_store import WorkspaceError, WorkspaceStore, read_json, write_json
else:
    from ledger_core import LedgerError, sha256, timestamp
    from rhino_adapter import RhinoAdapter
    from rhino_host import RhinoConnectionError
    from workspace_store import WorkspaceError, WorkspaceStore, read_json, write_json


MAX_LIMIT = 100
DIFF_LIMITATIONS = [
    "仅比较所选 Rhino 图层中的顶层对象及相关图块依赖",
    "图层元数据限于比较结果列出的字段，属于局部差异",
]


def required_text(name, value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise WorkspaceError(400, f"请输入有效的 {name}")
    return value


def page(items, offset, limit):
    if not 0 <= offset or not 1 <= limit <= MAX_LIMIT:
        raise WorkspaceError(400, "offset 须大于等于 0，limit 须介于 1 和 100 之间")
    end = offset + limit
    return {"items": items[offset:end], "offset": offset, "limit": limit, "total": len(items),
            "next_offset": end if end < len(items) else None}


def issue_summary(issue):
    return {key: issue[key] for key in ("issue_id", "title", "status", "author", "created_at")}


class AgentWorkspace(WorkspaceStore):
    def _issue_file(self):
        return self._internal("issues.json")

    def _read_issues(self):
        path = self._issue_file()
        if not path.exists():
            return {"schema": 1, "issues": {}}
        try:
            data = read_json(path)
            if data["schema"] == 1 and isinstance(data["issues"], dict):
                return data
        except (ValueError, KeyError, TypeError):
            pass
        raise WorkspaceError(409, "议题存储文件格式无效", "INVALID_ISSUE_STORE")

    @staticmethod
    def _issue(data, issue_id):
        issue = data["issues"].get(issue_id)
        if issue is None:
            raise WorkspaceError(404, f"找不到议题 {issue_id}")
        return issue

    def context(self, offset, limit):
        with self._locked() as project:
            models = []
            checkouts = []
            for model_id, model in sorted(project["models"].items()):
                state = self._ledger(model_id).status()
                models.append({**model, "head_version": state["head"]})
                checkouts.extend({**row, "model_id": model_id, "rel_path": model["rel_path"]}
                                 for row in state["checkouts"])
            issues = self._read_issues()["issues"].values()
            return {"project": {"name": project["name"], "root": str(self.root),
                                "zones": project["zones"]},
                    "models": page(models, offset, limit),
                    "active_checkouts": page(checkouts, offset, limit),
                    "issues": page(list(map(issue_summary, issues)), offset, limit)}

    @staticmethod
    def _registered_model(project, model_id):
        model = project["models"].get(model_id)
        if model is None:
            raise WorkspaceError(404, f"找不到受管模型 {model_id}", "INVALID_REFERENCE")
        return model

    def model_versions(self, model_id, offset, limit):
        with self._locked() as project:
            model = self._registered_model(project, model_id)
            state = self._ledger(model_id).status()
            return {**model, "head_version": state["head"], "versions": page(state["versions"], offset, limit)}

    def issue_create(self, title, body, author):
        required_text("title", title)
        required_text("body", body)
        required_text("author", author)
        with self._locked():
            data = self._read_issues()
            issues = data["issues"]
            issue_id = f"{len(issues) + 1:04d}"
            issue = {"issue_id": issue_id, "title": title, "body": body, "author": author,
                     "status": "open", "created_at": timestamp(), "references": [], "comments": []}
            issues[issue_id] = issue
            write_json(self._issue_file(), data)
            return issue

    def issue_list(self, offset, limit):
        with self._locked():
            return page(list(map(issue_summary, self._read_issues()["issues"].values())), offset, limit)

    def issue_show(self, issue_id, offset, limit):
        with self._locked():
            issue = self._issue(self._read_issues(), issue_id)
            return {**issue, "references": page(issue["references"], offset, limit),
                    "comments": page(issue["comments"], offset, limit)}

    def _reference_snapshots(self, project, reference, adapter=None):
        model_id = reference["model_id"]
        self._registered_model(project, model_id)
        ledger = self._ledger(model_id, adapter)
        try:
            state = ledger.status()
            old = self._version(state, reference["old_version"])
            new = self._version(state, reference["new_version"])
            before, after = ledger._version_path(old), ledger._version_path(new)
        except (WorkspaceError, LedgerError, FileNotFoundError) as exc:
            raise WorkspaceError(409, str(exc), "INVALID_REFERENCE") from exc
        return before, after, old["sha256"], new["sha256"]

    def issue_reference(self, issue_id, model_id, old_version, new_version, layer):
        if layer is not None:
            required_text("layer", layer)
        with self._locked() as project:
            data = self._read_issues()
            issue = self._issue(data, issue_id)
            refs = issue["references"]
            binding = {"model_id": model_id, "old_version": old_version,
                       "new_version": new_version, "container": layer}
            _, _, old_hash, new_hash = self._reference_snapshots(project, binding)
            reference = {**binding, "reference_id": f"r{len(refs) + 1}", "created_at": timestamp(),
                         "old_sha256": old_hash, "new_sha256": new_hash}
            refs.append(reference)
            write_json(self._issue_file(), data)
            return reference

    @staticmethod
    def _reference(issue, reference_id):
        if reference_id is None:
            return issue["references"][-1] if issue["references"] else None
        for reference in issue["references"]:
            if reference["reference_id"] == reference_id:
                return reference
        raise WorkspaceError(404, f"找不到议题模型引用 {reference_id}", "INVALID_REFERENCE")

    def issue_review(self, issue_id, author, body, request_id, reference_id):
        payload = {"author": required_text("author", author), "body": required_text("body", body),
                   "request_id": required_text("request-id", request_id),
                   "requested_reference_id": reference_id}
        with self._locked():
            data = self._read_issues()
            issue = self._issue(data, issue_id)
            comments = issue["comments"]
            for comment in comments:
                if comment["request_id"] == request_id:
                    if any(comment[key] != value for key, value in payload.items()):
                        raise WorkspaceError(409, "此请求键已经用于不同的审阅内容", "REQUEST_CONFLICT")
                    return comment
            ref = self._reference(issue, reference_id)
            comment = {**payload, "comment_id": f"c{len(comments) + 1}", "created_at": timestamp(),
                       "reference_id": ref["reference_id"] if ref else None}
            comments.append(comment)
            write_json(self._issue_file(), data)
            return comment

    def issue_diff(self, issue_id, reference_id, layer):
        with self._locked() as project:
            issue = self._issue(self._read_issues(), issue_id)
            ref = self._reference(issue, reference_id)
            if ref is None:
                return {"status": "needs_reference", "issue_id": issue_id}
            bound_layer = ref["container"]
            if layer is not None:
                required_text("layer", layer)
                if bound_layer is not None and bound_layer.casefold() != layer.casefold():
                    raise WorkspaceError(400, "查询图层与议题引用绑定的图层不同", "INVALID_REFERENCE")
            selector = bound_layer or layer
            envelope = {"issue_id": issue_id, "reference": ref, "scope": "single_layer",
                        "limitations": DIFF_LIMITATIONS}
            before, after, old_hash, new_hash = self._reference_snapshots(project, ref)
        if (old_hash, new_hash) != (ref["old_sha256"], ref["new_sha256"]):
            raise WorkspaceError(409, "议题引用的版本摘要已变化", "INVALID_REFERENCE")
        if selector is None:
            return {**envelope, "status": "needs_reference", "required": "layer"}
        try:
            self._online()
            result = RhinoAdapter(self.rhino_port).workbench("diff", old=before, new=after, layer=selector,
                                                           report_invalid_layer=True)
        except RhinoConnectionError as exc:
            raise WorkspaceError(503, "Rhino 未连接，请开启 Rhino 本机连接后重试") from exc
        try:
            same_snapshots = (sha256(before), sha256(after)) == (old_hash, new_hash)
        except FileNotFoundError:
            same_snapshots = False
        if not same_snapshots:
            raise WorkspaceError(409, "比较期间引用快照发生变化", "INVALID_REFERENCE")
        if "invalid_layer" in result:
            raise WorkspaceError(400, result["invalid_layer"], "INVALID_REFERENCE")
        layer_diff = result["layer"]
        changed = (layer_diff["old"] != layer_diff["new"]
                   or result["source_units"] != result["target_units"]
                   or any(count for status, count in result["counts"].items() if status != "unchanged")
                   or any(row["content_changed"] for row in result["block_dependencies"]))
        return {**envelope, "status": "changed" if changed else "no_difference", "diff": result}


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise WorkspaceError(400, message, "INVALID_ARGUMENTS")


def pagination(command):
    command.add_argument("--offset", type=int, default=0)
    command.add_argument("--limit", type=int, default=20)


def parse_args(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--port", type=int, default=10500)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("project-init")
    init.add_argument("--name", required=True)
    pagination(commands.add_parser("context"))
    versions = commands.add_parser("model-versions")
    versions.add_argument("model_id")
    pagination(versions)
    create = commands.add_parser("issue-create")
    for field in ("title", "body", "author"):
        create.add_argument(f"--{field}", required=True)
    pagination(commands.add_parser("issue-list"))
    show = commands.add_parser("issue-show")
    show.add_argument("issue_id")
    pagination(show)
    reference = commands.add_parser("issue-reference")
    reference.add_argument("issue_id")
    reference.add_argument("--model-id", required=True)
    reference.add_argument("--old-version", required=True)
    reference.add_argument("--new-version", required=True)
    reference.add_argument("--layer")
    review = commands.add_parser("issue-review")
    review.add_argument("issue_id")
    for field in ("author", "body", "request-id"):
        review.add_argument(f"--{field}", required=True)
    review.add_argument("--reference", dest="reference_id")
    diff = commands.add_parser("issue-diff")
    diff.add_argument("issue_id")
    diff.add_argument("--reference", dest="reference_id")
    diff.add_argument("--layer")
    args = vars(parser.parse_args(argv))
    if not 1 <= args["port"] <= 65535:
        raise WorkspaceError(400, "port 须介于 1 和 65535 之间", "INVALID_ARGUMENTS")
    return args


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        args = parse_args(argv)
        action = args.pop("action").replace("-", "_")
        workspace = AgentWorkspace(args.pop("workspace").resolve(), args.pop("port"))
        operation = workspace.init_workspace if action == "project_init" else getattr(workspace, action)
        output = {"ok": True, "result": operation(**args)}
        exit_code = 0
    except WorkspaceError as exc:
        output = {"ok": False, "error": {"code": exc.code.lower(), "message": str(exc)}}
        exit_code = 2 if exc.code == "INVALID_ARGUMENTS" else 1
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        output = {"ok": False, "error": {"code": "operation_failed", "message": str(exc)}}
        exit_code = 1
    print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
