"""Local JSON CLI for ModelLedger project context and issue review."""

import argparse
import json
from pathlib import Path
import sys

if __package__:
    from .ledger_core import LedgerError, sha256, timestamp
    from .rhino_adapter import RhinoAdapter
    from .rhino_host import RhinoConnectionError
    from .workspace_store import WorkspaceError, WorkspaceStore, read_json
    from .workspace_issues import WORKFLOW, WorkspaceIssues
else:
    from ledger_core import LedgerError, sha256, timestamp
    from rhino_adapter import RhinoAdapter
    from rhino_host import RhinoConnectionError
    from workspace_store import WorkspaceError, WorkspaceStore, read_json
    from workspace_issues import WORKFLOW, WorkspaceIssues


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


class AgentWorkspace(WorkspaceStore):
    def __init__(self, root, rhino_port=10500, *, project=None):
        self.issues = WorkspaceIssues(root, project)
        super().__init__(self.issues.root, rhino_port)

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

    def context(self, offset, limit):
        if not self._internal("project.json").exists() and self.issues.available():
            return {"project": {"name": self.issues.project, "root": str(self.root), "zones": {}},
                    "models": page([], offset, limit), "active_checkouts": page([], offset, limit),
                    "issues": self.issue_list(offset, limit)}
        with self._locked() as project:
            models = []
            checkouts = []
            for model_id, model in sorted(project["models"].items()):
                state = self._ledger(model_id).status()
                display = {k: state[k] for k in ("display_only_since", "display_saves") if k in state}
                models.append({**model, "head_version": state["head"], **display})
                checkouts.extend({**row, "model_id": model_id, "rel_path": model["rel_path"]}
                                 for row in state["checkouts"])
            issues = self._issue_page(offset, limit, True)
            return {"project": {"name": project["name"], "root": str(self.root),
                                "zones": project["zones"]},
                    "models": page(models, offset, limit),
                    "active_checkouts": page(checkouts, offset, limit),
                    "issues": issues}

    @staticmethod
    def _registered_model(project, model_id):
        model = project["models"].get(model_id)
        if model is None:
            raise WorkspaceError(404, f"找不到受管模型 {model_id}", "INVALID_REFERENCE")
        return model

    def checkpoint(self, model_id, owner, request_id, message, session=None, draft=None):
        for field, value in (("owner", owner), ("message", message), ("request_id", request_id)):
            required_text(field, value)
        with self._locked() as project:
            row = self._registered_model(project, model_id)
            path = self._file(row["rel_path"], "model")
            ledger = self._ledger(model_id)
            self._finish_pending_edit(ledger)
            return ledger.checkpoint(path, owner, request_id, message, session=session, draft=draft)

    def model_versions(self, model_id, offset, limit):
        with self._locked() as project:
            model = self._registered_model(project, model_id)
            state = self._ledger(model_id).status()
            return {**model, "head_version": state["head"], "versions": page(state["versions"], offset, limit)}

    def issue_create(self, title, body, author):
        required_text("title", title)
        required_text("body", body)
        required_text("author", author)
        self._reject_nested_archive()
        return self.issues.create(title, body, author)

    def _issue_page(self, offset, limit, include_closed):
        shared = self.issues
        legacy_ids = self._read_issues()["issues"].keys()
        imported = {doc.model_data()["legacy"] for doc in shared.documents()} if legacy_ids else set()
        return {**page(shared.list(include_closed), offset, limit), "project": shared.project,
                "legacy_count": len(legacy_ids - imported)}

    def issue_list(self, offset, limit, include_closed=True):
        self._reject_nested_archive()
        if not self.root.is_dir():
            raise WorkspaceError(404, "找不到项目目录")
        return self._issue_page(offset, limit, include_closed)

    def issue_show(self, issue_id, offset, limit):
        issue = self.issues.show(issue_id)
        return {**issue, "references": page(issue["references"], offset, limit),
                "comments": page(issue["comments"], offset, limit)}

    def issue_workflow(self, action, issue_id, fields):
        self._reject_nested_archive()
        return self.issues.workflow(action, issue_id, fields)

    def issue_projects(self):
        return {"items": WorkspaceIssues.projects(self.issues.workspace)}

    def issue_import_legacy(self):
        shared = self.issues
        with self._locked():
            mapping = {}
            for legacy_id, legacy in sorted(self._read_issues()["issues"].items()):
                issue = shared.create(legacy["title"], legacy["body"], legacy["author"], legacy)
                mapping[legacy_id] = issue["issue_id"]
            return {"mapping": mapping}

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
            shared = self.issues
            issue = shared.show(issue_id)
            refs = issue["references"]
            binding = {"model_id": model_id, "old_version": old_version,
                       "new_version": new_version, "container": layer}
            _, _, old_hash, new_hash = self._reference_snapshots(project, binding)
            reference = {**binding, "reference_id": f"r{len(refs) + 1}", "created_at": timestamp(),
                         "old_sha256": old_hash, "new_sha256": new_hash}
            shared.add_model_comment(issue_id, "reference", reference)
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
            shared = self.issues
            issue = shared.show(issue_id)
            comments = issue["comments"]
            for comment in comments:
                if comment["request_id"] == request_id:
                    if any(comment[key] != value for key, value in payload.items()):
                        raise WorkspaceError(409, "此请求键已经用于不同的审阅内容", "REQUEST_CONFLICT")
                    return comment
            ref = self._reference(issue, reference_id)
            comment = {**payload, "comment_id": f"c{len(comments) + 1}", "created_at": timestamp(),
                       "reference_id": ref["reference_id"] if ref else None}
            shared.add_model_comment(issue_id, "review", comment, self._review_basis(ref, issue_id))
            return comment

    @staticmethod
    def _review_basis(ref, issue_id):
        if ref is None:
            return f"议题 #{issue_id} 背景（未绑定模型版本）"
        layer = f"，图层 {json.dumps(ref['container'], ensure_ascii=False)}" if ref["container"] else ""
        return (f"模型引用 {ref['reference_id']}，{ref['model_id']}，"
                f"{ref['old_version']} ({ref['old_sha256']}) → {ref['new_version']} ({ref['new_sha256']}){layer}")

    def issue_diff(self, issue_id, reference_id, layer):
        with self._locked() as project:
            issue = self.issues.show(issue_id)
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


def project_option(parser):
    parser.add_argument("-p", "--project", default=argparse.SUPPRESS,
                        help="工作区议题默认 _工作区，也可指定项目名或路径")


def parse_args(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--port", type=int, default=10500)
    project_option(parser)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("project-init")
    init.add_argument("--name", required=True)
    pagination(commands.add_parser("context"))
    point = commands.add_parser("checkpoint")
    point.add_argument("model_id")
    for field in ("owner", "request-id", "message", "session", "draft"):
        point.add_argument("--" + field, required=field not in ("draft", "session"))
    versions = commands.add_parser("model-versions")
    versions.add_argument("model_id")
    pagination(versions)
    create = commands.add_parser("issue-create")
    for field in ("title", "body", "author"):
        create.add_argument(f"--{field}", required=True)
    listing = commands.add_parser("issue-list")
    pagination(listing)
    closed = listing.add_mutually_exclusive_group()
    closed.add_argument("--open-only", dest="include_closed", action="store_false")
    closed.add_argument("--all", dest="include_closed", action="store_true")
    listing.set_defaults(include_closed=False)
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
    workflow = commands.add_parser("issue-workflow", help="运行 ModelLedger 的原生议题操作")
    workflow.add_argument("action_name", choices=WORKFLOW)
    workflow.add_argument("issue_id")
    workflow.add_argument("--fields", default="{}", metavar="JSON")
    workflow.add_argument("--body-file", type=Path)
    direct = {key: rule for _, schema in WORKFLOW.values() for key, rule in schema.items()}
    for key, rule in direct.items():
        kwargs = {"action": "store_true"} if rule is True else {}
        workflow.add_argument(f"--{key}", default=argparse.SUPPRESS, **kwargs)
    commands.add_parser("issue-import-legacy", help="将旧 JSON 议题导入工作区，返回编号映射")
    commands.add_parser("issue-projects", help="列出工作区内有议题的项目及未关闭数")
    for name, command in commands.choices.items():
        if name.startswith("issue-"):
            project_option(command)
    args = vars(parser.parse_args(argv))
    if args["action"] == "issue-workflow":
        try:
            args["fields"] = json.loads(args["fields"])
            if not isinstance(args["fields"], dict):
                raise ValueError
        except ValueError as exc:
            raise WorkspaceError(400, "--fields 需要一个 JSON 对象", "INVALID_ARGUMENTS") from exc
        for key in direct:
            dest = key.replace("-", "_")
            if dest in args:
                args["fields"][key] = args.pop(dest)
        if body_file := args.pop("body_file"):
            args["fields"]["body"] = body_file.read_text(encoding="utf-8-sig")
    if not 1 <= args["port"] <= 65535:
        raise WorkspaceError(400, "port 须介于 1 和 65535 之间", "INVALID_ARGUMENTS")
    return args


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        args = parse_args(argv)
        action = args.pop("action").replace("-", "_")
        root = args.pop("workspace")
        port = args.pop("port")
        project = args.pop("project", None)
        workspace = AgentWorkspace(root, port, project=None if action == "issue_projects" else project)
        if action == "issue_workflow":
            args["action"] = args.pop("action_name")
        operation = workspace.init_workspace if action == "project_init" else getattr(workspace, action)
        output = {"ok": True, "result": operation(**args)}
        exit_code = 0
    except WorkspaceError as exc:
        output = {"ok": False, "error": {"code": exc.code.lower(), "message": str(exc), **exc.details}}
        exit_code = 2 if exc.code == "INVALID_ARGUMENTS" else 1
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        output = {"ok": False, "error": {"code": "operation_failed", "message": str(exc)}}
        exit_code = 1
    print(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
