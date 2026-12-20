"""Native issue workflow for ModelLedger projects and workspace issue folders."""

from datetime import datetime
from difflib import unified_diff
from hashlib import sha256
import os
from pathlib import Path
import re
from uuid import uuid4

if __package__:
    from .issue_markdown import (COMMENT, MODEL_MARKER, STATES, SUMMARY_LIMIT, IssueDocument, blocks, comments,
                                 digest, entry_blocks, fields as record_fields, headings, model_marker, set_section, visible)
    from .issue_views import history_view, review_view, show_view
    from .workspace_common import WorkspaceError, checked_path, file_lock, relative_parts
else:
    from issue_markdown import (COMMENT, MODEL_MARKER, STATES, SUMMARY_LIMIT, IssueDocument, blocks, comments,
                                digest, entry_blocks, fields as record_fields, headings, model_marker, set_section, visible)
    from issue_views import history_view, review_view, show_view
    from workspace_common import WorkspaceError, checked_path, file_lock, relative_parts


ISSUE_ID = re.compile(r"[0-9]{4}\Z")
CLOSE_REASONS = {"done": "已验收完成", "abandoned": "明确放弃", "superseded": "被其他议题替代"}
READ_ACTIONS = {"review-context", "show", "history", "hash"}
DEFAULT_PROJECT = "_工作区"

# Field descriptors also drive the workbench forms. An asterisk marks required input.
WORKFLOW = {
    "review-context": ("复审短视图", {"page": "页码", "entry": "意见编号", "full": True,
                                      "all": True, "older": "往前取方案版本数"}),
    "show": ("展开正文", {"current": True, "section": "小节", "plan": "方案版本"}),
    "history": ("追溯历史", {"entry": "编号或正文关键词"}),
    "hash": ("正文指纹", {}),
    "comment": ("发表评论", {"by": "*署名", "type": ["note", "review", "repro", "question"],
                           "basis": "审阅依据", "files": "项目相对文件路径（逗号分隔）", "body": "*评论正文"}),
    "summary": ("更新摘要", {"by": "*署名", "expect": "*正文指纹", "body": "*摘要正文"}),
    "revise": ("修订方案", {"by": "*署名", "expect": "正文指纹", "basis": "修订依据",
                           "body": "*完整方案", "append": True}),
    "review-state": ("更新意见状态", {"by": "*署名", "entry": "*意见编号", "state": STATES,
                                     "basis": "*判断依据"}),
    "decide": ("记录决定", {"by": "*署名", "scope": "授权范围", "done": "完成标准", "body": "*决定正文"}),
    "implement": ("记录实施", {"by": "*署名", "decision": "*决定编号", "files": "*改动文件（逗号分隔）",
                              "pending": "未完成事项", "body": "实施摘要"}),
    "verify": ("记录验收", {"by": "*署名", "impl": "*实施编号", "cmd": "*实际执行的检查命令",
                           "result": ["pass", "fail"], "files": "被验文件（逗号分隔）", "issues": "验收记录或遗留问题"}),
    "close": ("关闭议题", {"by": "*署名", "reason": ["done", "abandoned", "superseded"],
                          "note": "关闭说明", "force": True}),
    "reopen": ("重开议题", {"by": "*署名", "note": "重开说明"}),
    "archive": ("归档旧方案", {"by": "*署名", "keep": "保留的方案版本"}),
    "compact": ("整理讨论历史", {"by": "*署名", "expect": "*正文指纹", "dry-run": True}),
    "repair-layout": ("修复议题结构", {"by": "*署名", "expect": "*正文指纹", "dry-run": True}),
}
REQUIRED_CHOICES = {"state", "result"}


def stamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def atomic_text(path, text):
    atomic_bytes(path, text.encode("utf-8"))


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with draft.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)


def issue_error(message):
    return WorkspaceError(409, message, "ISSUE_WORKFLOW_REJECTED")


def line(value):
    if not isinstance(value, str) or not value.strip() or any(ch in value for ch in "\r\n\0") or "-->" in value:
        raise WorkspaceError(400, "标题和署名须为有效的单行文字")
    return value.strip()


def comment_author(author):
    return re.sub(r"\s+", "_", signed_by(author))


def signed_by(author):
    author = line(author)
    if author.casefold() == "unknown":
        raise WorkspaceError(400, "写入议题必须填写实际署名")
    return author


def validate_body(body, *, section_level=3):
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    masked = visible(body + "\n## 结束")
    content, _, end = masked.rpartition("\n")
    if (re.search(rf"^ {{0,3}}#{{1,{section_level}}}(?:\s|$)", content, re.M)
            or COMMENT.search(content) or MODEL_MARKER.search(content) or end != "## 结束"):
        raise WorkspaceError(400, "正文包含保留的议题结构标题、记录标记或未闭合的代码围栏")
    return body.strip()


def plain_body(body):
    quoted = []
    for row in body.splitlines():
        if re.match(r"^\s*(?:#{1,3}(?:\s|$)|`{3,}|~{3,})", row):
            row = "> " + row
        quoted.append(row.replace("<!--", "&lt;!--"))
    return "\n".join(quoted)


class WorkspaceIssues:
    def __init__(self, root, project=None):
        root = Path(root).resolve()
        if root.name == DEFAULT_PROJECT and root.parent.name == "issues":
            root = root.parents[1]
            project = project or DEFAULT_PROJECT
        self.workspace = root
        registry = root / "项目"
        if not project and (registry.is_dir() or (root / "issues" / DEFAULT_PROJECT).is_dir()):
            project = DEFAULT_PROJECT
        self.is_workspace = project == DEFAULT_PROJECT
        if self.is_workspace:
            self.root, self.project = root, DEFAULT_PROJECT
            self.location = ("issues", DEFAULT_PROJECT)
        else:
            self.root = self._resolve_project(registry, project) if project else root
            self.project = self.root.name
            self.location = ("issues",)

    @staticmethod
    def _project_dirs(registry):
        for pattern in ("*", "*/*"):
            yield from (path for path in sorted(registry.glob(pattern)) if path.is_dir())

    @classmethod
    def _resolve_project(cls, registry, name):
        name = line(name).replace("\\", "/")
        if "/" in name:
            # Accept both 项目/<path> and a path relative to 项目/.
            base = registry.parent if name.startswith("项目/") else registry
            target = (base / name).resolve()
            if not target.is_relative_to(registry.resolve()) or target == registry.resolve():
                raise WorkspaceError(400, f"项目路径必须位于 项目/ 之内：{name}")
            matches = [target] if target.is_dir() else []
        else:
            matches = [path for path in cls._project_dirs(registry) if path.name == name]
        if len(matches) > 1:
            paths = "、".join(path.relative_to(registry.parent).as_posix() for path in matches)
            raise issue_error(f"项目名有歧义：{name} 同时匹配 {paths}，请使用相对路径")
        if not matches:
            raise WorkspaceError(404, f"找不到项目：{name}")
        return checked_path(registry.parent, matches[0].relative_to(registry.parent).parts)

    @classmethod
    def projects(cls, workspace):
        workspace = Path(workspace).resolve()
        if not workspace.is_dir():
            raise WorkspaceError(404, "找不到工作区目录")
        projects = []
        stores = [cls(workspace, p.relative_to(workspace).as_posix())
                  for p in cls._project_dirs(workspace / "项目") if (p / "issues").is_dir()]
        stores.append(cls(workspace, DEFAULT_PROJECT))
        for store in stores:
            rows = store.list(True)
            if rows:
                projects.append({"project": store.project, "total": len(rows),
                                 "open": sum(row["status"] != "closed" for row in rows),
                                 "selector": DEFAULT_PROJECT if store.is_workspace
                                 else store.root.relative_to(workspace).as_posix()})
        return projects

    def path(self, *parts):
        return checked_path(self.root, (*self.location, *parts), hidden=True)

    def receipt_path(self, path):
        return path.relative_to(self.workspace).as_posix()

    @property
    def command_prefix(self):
        script = Path(__file__).with_name("modelledger_agent.py").resolve().as_posix()
        command = f'python -B "{script}" --workspace "{self.workspace.as_posix()}"'
        if self.is_workspace:
            return command + f' -p "{DEFAULT_PROJECT}"'
        if self.root != self.workspace:
            return command + f' -p "{self.root.relative_to(self.workspace).as_posix()}"'
        return command

    def available(self):
        return any(self.path(part).is_dir() for part in ("open", "closed"))

    def lock(self):
        if not self.root.is_dir():
            raise WorkspaceError(404, "找不到项目目录")
        self.path().mkdir(parents=True, exist_ok=True)
        return file_lock(self.path(".lock"), timeout=10)

    def documents(self, include_closed=True, *, history=True):
        folders = ("open", "closed") if include_closed else ("open",)
        for folder in folders:
            for path in sorted(self.path(folder).glob("*.md")):
                yield self.read(self.path(folder, path.name), history=history)

    def read(self, path, *, history=True):
        doc = IssueDocument(path, path.read_text(encoding="utf-8"))
        if history:
            archived = self.path("history", path.name)
            if archived.is_file():
                doc.history = archived.read_text(encoding="utf-8")
        return doc

    def find(self, issue_id, *, exact=False):
        issue_id = line(issue_id)
        if exact and not ISSUE_ID.fullmatch(issue_id):
            raise WorkspaceError(400, "请输入完整四位编号")
        hits = [doc for doc in self.documents(history=False) if doc.metadata["issue_id"] == issue_id.zfill(4)
                or (not exact and doc.path.stem.startswith(issue_id))]
        if not hits:
            raise WorkspaceError(404, f"找不到议题 #{issue_id}")
        if len(hits) > 1:
            raise issue_error(f"议题 #{issue_id} 编号重复，请核对文件")
        return self.read(hits[0].path)

    def list(self, include_closed):
        return sorted((self._receipt(doc) | doc.metadata for doc in self.documents(include_closed, history=False)),
                      key=lambda row: row["issue_id"])

    def _receipt(self, doc):
        return {"project": self.project, "id": doc.metadata["issue_id"], "path": self.receipt_path(doc.path)}

    def show(self, issue_id):
        doc = self.find(issue_id)
        return {**doc.metadata, **self._receipt(doc), **doc.model_data(), "hash": digest(doc.text)}

    def create(self, title, body, author, legacy=None):
        title, author = line(title), signed_by(author)
        with self.lock():
            existing = list(self.documents(history=bool(legacy)))
            if legacy:
                for doc in existing:
                    if doc.model_data()["legacy"] == legacy["issue_id"]:
                        return self.show(doc.metadata["issue_id"])
            sequence = self.path(".seq")
            try:
                last = int(sequence.read_text(encoding="utf-8").strip() or 0) if sequence.is_file() else 0
            except ValueError:
                last = 0
            numbers = [int(token) for doc in existing for token in (doc.metadata["issue_id"], doc.path.stem[:4])
                       if ISSUE_ID.fullmatch(token)]
            ident = max([0, last, *numbers]) + 1
            if ident > 9999:
                raise issue_error("项目已用完四位议题编号")
            issue_id = f"{ident:04d}"
            slug = re.sub(r"[^\w]+", "-", title).strip("-")[:40] or "issue"
            path = self.path("open", f"{issue_id}-{slug}.md")
            when = stamp()
            created = legacy["created_at"] if legacy else when
            text = (f"# {issue_id} {title}\n\n- 项目：{self.project}\n- 状态：open\n- 提出：{author}"
                    f"\n- 参与：{author}\n- 创建：{created}\n- 更新：{when}\n- 关联：\n")
            origin = {"issue_id": legacy["issue_id"], "body": body} if legacy else body
            text = set_section(text, "背景", plain_body(body) + "\n\n" + model_marker("legacy" if legacy else "initial", origin))
            if legacy:
                refs = {row["reference_id"]: row for row in legacy["references"]}
                for kind, items in (("reference", legacy["references"]), ("review", legacy["comments"])):
                    for row in items:
                        ref = refs.get(row.get("reference_id"))
                        basis = (f"原 ModelLedger 议题 #{legacy['issue_id']} 的模型引用 {ref['reference_id']}"
                                 if ref else f"原 ModelLedger 议题 #{legacy['issue_id']}")
                        text = self._model_comment(text, kind, row, basis)
            doc = IssueDocument(path, text)
            self._refresh_reviews(doc)
            atomic_text(sequence, f"{ident}\n")
            atomic_text(path, doc.text)
            return self.show(issue_id)

    @staticmethod
    def _touch(text, by, status=None):
        marks = headings(text, 2)
        split = marks[0].start() if marks else len(text)
        header, tail = text[:split].rstrip(), text[split:]
        previous = record_fields(header).get("参与", "")
        people = [person.strip() for person in re.split(r"[、,，]", previous) if person.strip()]
        if by not in people:
            people.append(by)
        values = {"更新": stamp(), "参与": "、".join(people)}
        if status:
            values["状态"] = status
        for key, value in values.items():
            pattern = rf"^- {key}：[^\n]*$"
            if re.search(pattern, header, re.M):
                header = re.sub(pattern, lambda _: f"- {key}：{value}", header, count=1, flags=re.M)
            else:
                header = header.rstrip() + f"\n- {key}：{value}"
        return header + ("\n\n" + tail if tail else "\n")

    @classmethod
    def _model_comment(cls, text, kind, data, basis):
        if kind == "review":
            author = comment_author(data["author"])
            body = plain_body(data["body"])
        else:
            author = "ModelLedger"
            body = (f"模型引用 {data['reference_id']} · {data['model_id']} · "
                    f"{data['old_version']} → {data['new_version']}")
            if data["container"]:
                body += " · 图层 " + " ".join(data["container"].split())
        timestamp = data["created_at"].replace("T", " ")[:16]
        tag = "review" if kind == "review" else "note"
        header = f"<!-- by: {author} at: {timestamp} type: {tag} -->"
        if basis and kind == "review":
            header += "\n审阅依据：" + basis
        result = set_section(text, "讨论记录", f"{header}\n{body}\n\n{model_marker(kind, data)}", append=True)
        status = "discussed" if record_fields(text.split("\n## ", 1)[0]).get("状态") == "open" else None
        return cls._touch(result, author, status)

    def add_model_comment(self, issue_id, kind, data, basis=""):
        with self.lock():
            doc = self.find(issue_id)
            if kind == "reference" and doc.path.parent.name == "closed":
                raise issue_error("议题已关闭，请重开后添加模型引用")
            doc.text = self._model_comment(doc.text, kind, data, basis)
            self._refresh_reviews(doc)
            atomic_text(doc.path, doc.text)

    @staticmethod
    def _refresh_reviews(doc):
        rows = list(doc.review_rows())
        if rows:
            table = ["| 编号 | 短标题 | 状态 | 意见身份 |", "| --- | --- | --- | --- |"]
            for row in rows:
                title = row["title"].replace("|", "/")
                table.append(f"| {row['id']} | {title} | {row['state']} | {row['by']} · {row['at']} |")
            doc.text = set_section(doc.text, "审阅清单", "\n".join(table))

    def workflow(self, action, issue_id, fields):
        if action not in WORKFLOW or not isinstance(fields, dict):
            raise WorkspaceError(400, "请选择有效的议题操作及字段")
        issue_id = line(issue_id)
        if action not in READ_ACTIONS and not ISSUE_ID.fullmatch(issue_id):
            raise WorkspaceError(400, "修改类操作请输入完整四位编号")
        schema = WORKFLOW[action][1]
        if fields.keys() - schema.keys():
            raise WorkspaceError(400, "包含此议题操作不支持的字段")
        values = {}
        for key, rule in schema.items():
            value = fields.get(key)
            required = key in REQUIRED_CHOICES or (isinstance(rule, str) and rule.startswith("*"))
            if value is None or value == "":
                if required:
                    raise WorkspaceError(400, f"缺少议题字段 {key}")
                continue
            if rule is True:
                if type(value) is not bool:
                    raise WorkspaceError(400, f"议题字段 {key} 必须为布尔值")
                values[key] = value
                continue
            if key in ("page", "older") and type(value) is int:
                value = str(value)
            if (not isinstance(value, str) or not value.strip() or "\0" in value
                    or (key not in ("body", "basis") and any(ch in value for ch in "\r\n"))
                    or (isinstance(rule, (list, tuple)) and value not in rule)):
                raise WorkspaceError(400, f"议题字段 {key} 无效")
            if key in ("page", "older"):
                if not re.fullmatch(r"-?[0-9]{1,7}", value):
                    raise WorkspaceError(400, f"议题字段 {key} 需要有效页码或版本偏移")
                values[key] = int(value)
            elif key == "body":
                values[key] = validate_body(value, section_level=2 if action == "comment" else 3)
            elif key == "by":
                values[key] = signed_by(value)
            elif key == "basis":
                values[key] = line(" ".join(value.split()))
            else:
                values[key] = line(value)
        if action in READ_ACTIONS:
            return self._view(self.find(issue_id), action, values)
        with self.lock():
            doc = self.find(issue_id, exact=True)
            if doc.path.parent.name == "closed" and action not in {"comment", "summary", "reopen", "close", "archive"}:
                raise issue_error("议题已关闭，请重开后继续")
            if "expect" in values and values["expect"] != digest(doc.text):
                raise issue_error("议题已变化，请刷新正文并重新提交")
            if len(headings(doc.text, 2)) != len(doc.sections):
                raise issue_error("议题有重复二级标题，请先核对结构")
            organization = action in {"compact", "repair-layout"} and not values.get("dry-run")
            original = doc.path.read_bytes() if organization else None
            status, result = self._change(doc, action, values)
            receipt = self._receipt(doc) | result
            if values.get("dry-run") or result.get("changed") is False:
                return receipt
            doc.text = self._touch(doc.text, values["by"], status)
            if action in ("close", "reopen"):
                target = self.path("closed" if action == "close" else "open", doc.path.name)
                self._move(doc.path, target, doc.text)
                doc.path = target
            else:
                atomic_text(doc.path, doc.text)
            if organization:
                try:
                    self._verify_history(doc, result["digest"])
                except (OSError, UnicodeError, WorkspaceError):
                    atomic_bytes(doc.path, original)
                    raise
            return {**receipt, **self._receipt(doc), "hash": digest(doc.text), "status": doc.metadata["status"]}

    def _view(self, doc, action, values):
        content = {**doc.metadata, **self._receipt(doc), "hash": digest(doc.text)}
        if action == "hash":
            return {**content, "text": content["hash"]}
        if action == "show":
            return content | show_view(doc, values)
        if action == "history":
            return content | history_view(doc, values.get("entry"))
        command = f"{self.command_prefix} issue-workflow review-context {content['id']}"
        return content | review_view(doc, values, command)

    def _change(self, doc, action, value):
        text, sections = doc.text, doc.sections
        by = value["by"]
        body = value.get("body", "")
        stamp_now = stamp()
        decision_ids = [record[0] for record in doc.records("决定记录", "D")]
        impls = list(doc.records("实施记录", "I"))
        impl_ids = [record[0] for record in impls]
        status = None
        result = {"message": WORKFLOW[action][0] + "完成"}
        if action == "comment":
            kind = value.get("type", "note")
            basis = value.get("basis")
            files = value.get("files")
            if kind == "review" and not (basis or files):
                raise WorkspaceError(400, "审阅须填写依据或文件")
            lines = [f"<!-- by: {comment_author(by)} at: {stamp_now} type: {kind} -->"]
            if basis:
                lines.append(f"审阅依据：{basis}")
            if files:
                lines.append(f"文件指纹：{self._fingerprints(files)}")
            doc.text = set_section(text, "讨论记录", "\n".join(lines + [body]), append=True)
            if kind == "review":
                self._refresh_reviews(doc)
            status = "discussed" if doc.metadata["status"] == "open" else None
        elif action == "summary":
            if len(body) > SUMMARY_LIMIT:
                raise WorkspaceError(400, f"摘要最多 {SUMMARY_LIMIT} 字符")
            plan = doc.plans()[-1][0] if doc.plans() else "（无方案）"
            cursor = doc.record_signature()
            block = (f"- 绑定方案：{plan}\n- 记录游标：{cursor}\n- 作者：{by}\n"
                     f"- 时间：{stamp_now}\n- 摘要字数：{len(body)}\n\n<!-- summary-body -->\n{body}")
            doc.text = set_section(text, "当前摘要", block)
            result.update(chars=len(body), bound_plan=plan, cursor=cursor)
        elif action == "review-state":
            entry = next((row for row in doc.review_rows() if row["id"] == value["entry"].upper()), None)
            if entry is None:
                raise WorkspaceError(404, "找不到审阅意见")
            state = value["state"]
            source = "历史" if entry["source"] == "history" else "当前"
            block = (f"### {entry['id']} · {state}\n- 时间：{stamp_now}\n- 作者：{by}\n"
                     f"- 针对意见：{entry['by']} · {entry['at']}（{source}）\n- 意见身份：{entry['key']}\n"
                     f"- 状态：{state}\n- 依据：{value['basis']}")
            doc.text = set_section(text, "意见状态记录", block, append=True)
            self._refresh_reviews(doc)
            result.update(entry=entry["id"], state=state, basis=value["basis"])
        elif action == "decide":
            ident = self._next_record(decision_ids, "D")
            lines = [f"### {ident}", f"- 时间：{stamp_now}", f"- 作者：{by}"]
            lines += [f"- {name}：{value[key]}" for key, name in (("scope", "授权范围"), ("done", "完成标准")) if key in value]
            if decision_ids:
                lines.append(f"- 替代：{decision_ids[-1]}")
            if "决定" in sections and "决定记录" not in sections:
                text = re.sub(r"^## 决定[ \t]*$", "## 决定记录", text, count=1, flags=re.M)
            doc.text = set_section(text, "决定记录", "\n".join(lines) + "\n\n" + body, append=True)
            status, result["decision"] = "decided", ident
        elif action == "implement":
            if doc.metadata["status"] not in {"decided", "implemented"}:
                raise issue_error(f"还没定方案（状态 {doc.metadata['status']}），请先记录决定")
            if value["decision"] not in decision_ids:
                raise issue_error("实施须绑定议题中已有的决定")
            ident = self._next_record(impl_ids, "I")
            paths = [item.strip() for item in value["files"].split(",") if item.strip()]
            if not paths:
                raise WorkspaceError(400, "请填写改动文件")
            for path in paths:
                checked_path(self.root, relative_parts(path.replace("\\", "/")))
            block = (f"### {ident}\n- 时间：{stamp_now}\n- 执行者：{by}\n- 依据决定：{value['decision']}"
                     "\n- 改动文件：\n" + "\n".join(f"  - `{path}`" for path in paths))
            if "pending" in value:
                block += f"\n- 未完成：{value['pending']}"
            doc.text = set_section(text, "实施记录", block + "\n\n" + body, append=True)
            status, result["impl"] = "implemented", ident
        elif action == "verify":
            impl_id = value["impl"].upper()
            if impl_id not in impl_ids:
                raise issue_error("验收须绑定议题中已有的实施")
            verdict = "通过" if value["result"] == "pass" else "未通过"
            block = (f"### 验收 {stamp_now}\n- 验收对象：{impl_id}\n- 审阅者：{by}"
                     f"\n- 检查命令：`{value['cmd']}`\n- 结果：{verdict}")
            if "files" in value:
                block += f"\n- 被验代码指纹：{self._fingerprints(value['files'])}"
            if "issues" in value:
                block += f"\n- 仍存在的问题：{value['issues']}"
            doc.text = set_section(text, "验收记录", block, append=True)
            result.update(impl=impl_id, result=value["result"])
        elif action == "close":
            if doc.path.parent.name == "closed":
                return None, {"changed": False, "already_closed": True, "message": "议题已经关闭"}
            reason = value.get("reason", "done")
            unmet = self._close_gate(sections, decision_ids, impl_ids, impls) if reason == "done" else ""
            if unmet and not (value.get("force") and value.get("note")):
                raise issue_error(unmet + "。强制关闭须填写原因。")
            block = f"### 关闭 {stamp_now}\n- 作者：{by}\n- 原因：{CLOSE_REASONS[reason]}"
            if unmet:
                block += "\n- **强制关闭**（--force），越过：" + unmet
            if "note" in value:
                block += f"\n- 说明：{value['note']}"
            doc.text = set_section(text, "关闭记录", block, append=True)
            status = "closed"
        elif action == "reopen":
            if doc.path.parent.name != "closed":
                raise issue_error("议题当前已开启")
            block = f"### 重开 {stamp_now}\n- 作者：{by}"
            if "note" in value:
                block += f"\n- 说明：{value['note']}"
            doc.text = set_section(text, "重开记录", block, append=True)
            status = "implemented" if impl_ids else "discussed"
        elif action in {"revise", "archive"}:
            return None, self._plans_change(doc, action, value, result)
        else:
            return None, self._organize(doc, action, value)
        return status, result

    @staticmethod
    def _next_record(ids, prefix):
        return prefix + str(max((int(ident[1:]) for ident in ids), default=0) + 1)

    @staticmethod
    def _close_gate(sections, decisions, impls, implementations):
        if not impls:
            return "没有实施记录"
        target = impls[-1]
        records = [record_fields(body) for title, body in blocks(sections.get("验收记录", ""))
                   if title.startswith("验收")]
        verdicts = [record.get("结果") for record in records if record.get("验收对象") == target]
        unmet = []
        if not verdicts or verdicts[-1] != "通过":
            unmet.append(f"最新实施 {target} 的最近一次验收须通过")
        if decisions and record_fields(implementations[-1][2]).get("依据决定") != decisions[-1]:
            unmet.append(f"最新实施 {target} 须对应当前决定 {decisions[-1]}")
        return "；".join(unmet)

    def _fingerprints(self, names):
        rows = []
        for item in names.split(","):
            name = item.strip()
            if not name:
                continue
            path = checked_path(self.root, relative_parts(name.replace("\\", "/")))
            try:
                fingerprint = sha256(path.read_bytes()).hexdigest()[:8]
            except OSError:
                fingerprint = "缺失"
            rows.append(f"{name}:{fingerprint}")
        if not rows:
            raise WorkspaceError(400, "请填写有效文件路径")
        return "；".join(rows)

    @staticmethod
    def _move(source, target, text):
        if target.exists():
            raise issue_error("议题目标文件已存在")
        atomic_text(target, text)
        try:
            source.unlink()
        except OSError:
            target.unlink()
            raise

    def _persist_history(self, doc, text):
        path = self.path("history", doc.path.name)
        atomic_text(path, text)
        doc.history = path.read_text(encoding="utf-8")
        if doc.history != text:
            raise issue_error(f"历史写入读回不一致：{self.receipt_path(path)}")

    def _verify_history(self, doc, raw_hash, raw=None, tag=None):
        path = self.path("history", doc.path.name)
        saved = path.read_text(encoding="utf-8")
        if saved != doc.history or (raw is not None and (raw not in saved
                or f"<!-- {tag}: {raw_hash} " not in visible(saved))):
            raise issue_error(f"历史归档校验失败：{self.receipt_path(path)}（原文指纹 {raw_hash[:12]}）")

    @staticmethod
    def _history_header(doc):
        return doc.history or f"# {doc.metadata['issue_id']} 历史\n"

    @staticmethod
    def _stray_plan(text):
        marks = headings(text, 2)
        for index, mark in enumerate(marks):
            if mark[1].strip() != "方案":
                continue
            start = index
            while start and re.match(r"\d+\.", marks[start - 1][1].strip()):
                start -= 1
            if start < index:
                return marks[start].start(), mark.start()
        return None

    def _plans_change(self, doc, action, value, result):
        plans = doc.plans()
        history = doc.plans(archived=True)
        if action == "revise":
            if self._stray_plan(doc.text):
                raise issue_error("方案前有游离章节，请先检查议题结构")
            versions = [int(match[1]) for title, _ in plans + history if (match := re.match(r"方案 v(\d+)\b", title))]
            number = max(versions, default=1) + 1
            title = f"方案 v{number}（{stamp()}）"
            body = f"- 作者：{value['by']}\n- 提交时指纹：{digest(doc.text)}"
            if "basis" in value:
                body += f"\n- 依据：{value['basis']}"
            body += "\n\n" + value["body"]
            selected = (title, body)
            archived = [] if value.get("append") else plans
            retained = plans + [selected] if value.get("append") else [selected]
            result["version"] = f"v{number}"
        else:
            if not plans:
                raise issue_error("没有可整理的方案版本")
            keep = value.get("keep", "").lower()
            if keep.isdecimal():
                keep = f"v{keep}"
            valid = [item for item in plans if re.match(rf"方案 {re.escape(keep)}(?:\s|[（(]|$)", item[0], re.I)] if keep else plans
            if not valid:
                raise issue_error("找不到要保留的当前版本")
            retained = [valid[-1]]
            archived = [item for item in plans if item != retained[0]]
            result["kept"] = retained[0][0]
        new_plan = "\n\n".join(f"### {title}\n{body}" for title, body in retained)
        if archived or history:
            rel = f"../history/{doc.path.name}"
            new_plan = f"> 旧方案见 [历史归档]({rel})。\n\n" + new_plan
        doc.text = set_section(doc.text, "方案", new_plan)
        old_titles = {title: body for title, body in history}
        additional = []
        for title, body in archived:
            if title in old_titles and old_titles[title] != body:
                raise issue_error("历史中存在同名不同内容的方案，请先核对")
            if title not in old_titles:
                additional.append(f"### {title}\n{body}")
        if additional:
            self._persist_history(doc, set_section(self._history_header(doc), "已归档版本", "\n\n".join(additional), append=True))
        self._refresh_reviews(doc)
        result["archived"] = [title for title, _ in archived]
        return result

    def _organize(self, doc, action, value):
        target = self.receipt_path(self.path("history", doc.path.name))
        if action == "compact":
            raw = doc.sections.get("讨论记录", "").strip()
            count = sum(1 for _ in comments(raw))
            if not count:
                if "<!-- compacted-to:" in raw:
                    return {"changed": False, "already_compacted": True, "message": "讨论已经归档"}
                raise issue_error("当前正文没有可归档的讨论")
            if re.search(r"^ {0,3}#{1,2}(?:\s|$)", visible(raw), re.M):
                raise issue_error("讨论含结构标题，请先核对原文")
            entries = sum(1 for _ in entry_blocks(raw))
            raw_hash = digest(raw, 64)
            history_marker = f"<!-- compacted: {raw_hash} by: {value['by']} at: {stamp()} -->"
            section, block = "已归档讨论", f"### 讨论归档 {stamp()}\n\n{history_marker}\n\n{raw}"
            rel = f"../history/{doc.path.name}"
            new_text = set_section(doc.text, "讨论记录",
                                   f"> 讨论原文已归档到 [{rel}]({rel})，共 {count} 条评论、{entries} 个意见。\n\n"
                                   f"<!-- compacted-to: {rel} sha256: {raw_hash} -->")
            tag = "compacted"
            details = {"comments": count, "entries": entries}
        else:
            bounds = self._stray_plan(doc.text)
            if bounds is None:
                return {"changed": False, "message": "方案前没有游离的编号章节"}
            start, end = bounds
            raw = doc.text[start:end].strip()
            plans = doc.plans()
            title, plan = plans[-1] if plans else ("（无方案）", "")
            match = re.search(r"^#{3,6} +\d+\.", visible(plan), re.M)
            left = self._normalized(raw)
            right = self._normalized(plan[match.start():]) if match else ""
            if left != right or not match:
                diff = "\n".join(list(unified_diff(left.splitlines(), right.splitlines(),
                                                   fromfile="游离块", tofile=title, lineterm="", n=2))[:40])
                raise WorkspaceError(409, "游离章节和当前方案的内容不同，无法自动修复\n" + diff,
                                     "ISSUE_WORKFLOW_REJECTED", diff=diff)
            raw_hash = digest(raw, 64)
            fence = "`" * max(3, max((len(run) for run in re.findall(r"`+", raw)), default=0) + 1)
            section = "已归档布局"
            block = (f"### 布局修复 {stamp()}\n- 作者：{value['by']}\n"
                     f"\n<!-- repair-layout: {raw_hash} by: {value['by']} -->\n\n{fence}markdown\n{raw}\n{fence}")
            new_text, tag = doc.text[:start].rstrip() + "\n\n" + doc.text[end:], "repair-layout"
            details = {"plan": title, "chars": len(raw)}
        already = f"<!-- {tag}: {raw_hash} " in visible(doc.history)
        dry = value.get("dry-run", False)
        result = {**details, "changed": True, "digest": raw_hash, "already_archived": already, "dry_run": dry,
                  "message": f"{'预演' if dry else '完成'}：{WORKFLOW[action][0]}"}
        if dry:
            return result | ({"target": target} if action == "compact" else {"history": target})
        backups = self._backup(doc, tag)
        if not already:
            self._persist_history(doc, set_section(self._history_header(doc), section, block, append=True))
        self._verify_history(doc, raw_hash, raw, tag)
        doc.text = new_text
        self._refresh_reviews(doc)
        return result | {"backups": backups, "history": target}

    @staticmethod
    def _normalized(text):
        return "\n".join(re.sub(r"^#{1,6} +", "# ", line).rstrip() if masked.strip() else line.rstrip()
                         for line, masked in zip(text.splitlines(), visible(text).splitlines())).strip()

    def _backup(self, doc, label):
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = checked_path(self.root, ("temp", "issue-backups", doc.metadata["issue_id"],
                                         f"{label}-{timestamp}-{uuid4().hex[:8]}"), hidden=True)
        issue = checked_path(backup, ("issue.md",), hidden=True)
        atomic_bytes(issue, doc.path.read_bytes())
        paths = [issue]
        source = self.path("history", doc.path.name)
        if source.exists():
            history = checked_path(backup, ("history.md",), hidden=True)
            atomic_bytes(history, source.read_bytes())
            paths.append(history)
        return [self.receipt_path(path) for path in paths]
