"""Read and update the project's interoperable Markdown issue records."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
COMMENT = re.compile(r"<!-- by: (\S+) at: (\d{4}-\d\d-\d\d(?: \d\d:\d\d)?) type: (\w+) -->")
ENTRY = re.compile(r"^(P\d+-\d+)\s*(?:[｜|:：]\s*)?(.*)$")
MODEL_MARKER = re.compile(r"^<!-- modelledger (initial|legacy|reference|review): ([A-Za-z0-9+/=]+) -->$", re.M)
RECORD_SECTIONS = ("决定记录", "实施记录", "验收记录", "关闭记录", "重开记录")
STATES = ("待回应", "已纳入方案", "待验证", "已解决", "暂缓", "否决")
TERMINAL = {"已解决", "否决"}
SUMMARY_LIMIT = 1200


def digest(text, length=12):
    return sha256(text.encode("utf-8")).hexdigest()[:length]


def visible(text):
    """Mask fenced regions without changing offsets or line boundaries."""
    fence = None
    output = []
    for line in text.splitlines(keepends=True):
        match = FENCE.match(line.rstrip("\n"))
        if fence or match:
            output.append(re.sub(r"[^\n]", " ", line))
            if fence is None:
                fence = match[1]
            elif match and match[1].startswith(fence) and not match[2].strip():
                fence = None
        else:
            output.append(line)
    return "".join(output)


def headings(text, level):
    return list(re.finditer(rf"^{'#' * level} +([^\n]+)$", visible(text), re.M))


def blocks(text, level=3):
    marks = headings(text, level)
    return [(mark[1].strip(), text[mark.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)].strip())
            for i, mark in enumerate(marks)]


def fields(text):
    values = {}
    for key, value in re.findall(r"^-[ \t]*([^：\n]+)：([^\n]*)$", text, re.M):
        values.setdefault(key.strip(), value.strip())
    return values


def set_section(text, name, body, *, append=False):
    marks = headings(text, 2)
    for i, mark in enumerate(marks):
        if mark[1].strip() != name:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        start = end if append else mark.end()
        tail = text[end:]
        return text[:start].rstrip() + "\n\n" + body.strip() + "\n" + ("\n" + tail if tail else "")
    return f"{text.rstrip()}\n\n## {name}\n\n{body.strip()}\n"


def model_marker(kind, value):
    encoded = b64encode(json.dumps(value, ensure_ascii=False).encode()).decode()
    return f"<!-- modelledger {kind}: {encoded} -->"


def clean_display(text):
    return MODEL_MARKER.sub("", text).strip()


def first_sections(text):
    result = {}
    for name, body in blocks(text, 2):
        result.setdefault(name, body)
    return result


def discussion_batches(text):
    masked = visible(text)
    headers = list(re.finditer(r"^### 讨论归档[^\n]*$", masked, re.M))
    if not headers:
        return [text]
    batches = [text[:headers[0].start()]]
    for i, header in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        marker = re.search(r"^<!-- compacted: [^\n]*-->[ \t]*$", masked[header.end():end], re.M)
        if marker is None:
            return [text]
        batches.append(text[header.end() + marker.end():end])
    return batches


def comments(text, source="current"):
    marks = list(COMMENT.finditer(visible(text)))
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[mark.end():end].strip()
        by, at, kind = mark.groups()
        details = {}
        for row in body.splitlines()[:12]:
            if pair := re.match(r"^(审阅依据|文件指纹)：(.+)$", row.strip()):
                details[pair[1]] = pair[2].strip()
        yield {"by": by, "at": at, "type": kind, "key": f"{by}@{at}#{digest(body, 8)}",
               "body": body, "source": source, "basis": details.get("审阅依据", ""),
               "files": details.get("文件指纹", "")}


def entry_blocks(text):
    marks = list(re.finditer(r"^[ \t]*(P\d+-\d+)[^\n]*$", visible(text), re.M))
    for i, mark in enumerate(marks):
        entry = ENTRY.match(mark[0].strip())
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        title = re.sub(r"^[（(][^）)]{0,100}[）)]\s*", "", entry[2].strip())
        title = title.replace("**", "").replace("`", "").strip()
        first = re.split(r"[。！？\n]", title, maxsplit=1)[0].strip() or title
        first = " ".join(first.split()).strip(" ：:｜|")
        yield {"id": entry[1], "title": first[:60] + ("…" if len(first) > 60 else ""),
               "body": text[mark.start():end].strip()}


@dataclass
class IssueDocument:
    path: Path
    text: str
    history: str = ""

    @property
    def sections(self):
        return first_sections(self.text)

    @property
    def metadata(self):
        lines = self.text.splitlines()
        title = re.match(r"#\s*(\d{4})\s*(.*)", lines[0].strip()) if lines else None
        info = {}
        for row in lines[:14]:
            if match := re.match(r"-\s*(状态|提出|创建|更新|项目)：(.*)", row.strip()):
                info[match[1]] = match[2].strip()
        return {"issue_id": title[1] if title else self.path.name[:4],
                "title": title[2].strip() if title else self.path.stem,
                "status": info.get("状态", "?"), "author": info.get("提出", ""),
                "created_at": info.get("创建", ""), "updated": info.get("更新", "")}

    @property
    def archived_sections(self):
        return first_sections(self.history)

    def plans(self, *, archived=False):
        sections = self.archived_sections if archived else self.sections
        name = "已归档版本" if archived else "方案"
        return [(title, body) for title, body in blocks(sections.get(name, "")) if title.startswith("方案 ")]

    def discussion(self):
        archived = self.archived_sections.get("已归档讨论", "")
        batches = [(batch, "history") for batch in discussion_batches(archived)]
        batches.append((self.sections.get("讨论记录", ""), "current"))
        seen = set()
        for batch, source in batches:
            for comment in comments(batch, source):
                if comment["key"] not in seen:
                    seen.add(comment["key"])
                    yield comment

    def reviews(self):
        for comment in self.discussion():
            if comment["type"] == "review":
                for entry in entry_blocks(comment["body"]):
                    yield {**comment, **entry}

    def states(self):
        for title, body in blocks(self.sections.get("意见状态记录", "")):
            if entry := re.match(r"^(P\d+-\d+)\s*[·｜|:：]\s*(.+)$", title):
                data = fields(body)
                if data.get("状态") in STATES:
                    yield entry[1], data

    def review_rows(self):
        states = dict(self.states())
        reviews = {entry["id"]: entry for entry in self.reviews()}
        for ident, entry in reviews.items():
            state = states.get(ident)
            if state is None:
                why = "无显式状态记录；旧清单的「已落实」不自动采信"
            elif state.get("意见身份") != entry["key"]:
                why = "后续同 ID 新审阅，状态自动重开"
                state = None
            else:
                why = "显式状态记录"
            if state is None:
                state = {}
            yield {**entry, "state": state.get("状态", "待回应"), "state_basis": state.get("依据", ""), "why": why}

    def records(self, section, prefix):
        sections = self.sections
        text = sections.get(section, sections.get("决定", "") if prefix == "D" else "")
        for title, body in blocks(text):
            if record := re.match(rf"^({prefix}\d+)\b", title):
                yield record[1], title, body

    def summary(self):
        head, marker, body = self.sections.get("当前摘要", "").partition("<!-- summary-body -->")
        if not marker or not body.strip():
            return "缺失", [], ""
        bound = fields(head)
        plans = self.plans()
        plan = plans[-1][0] if plans else "（无方案）"
        reasons = []
        bound_plan = bound.get("绑定方案", "")
        if bound_plan != plan:
            reasons.append(f"绑定方案是「{bound_plan}」，当前是「{plan}」")
        cursor = bound.get("记录游标")
        if not cursor:
            reasons.append("缺少记录游标，无法判断是否过期")
        elif cursor != self.record_signature():
            reasons.append("摘要后已有新记录（评论/决定/实施/验收/状态等）")
        return ("过期" if reasons else "有效"), reasons, body.strip()

    def record_signature(self):
        parts = [f"C|{row['key']}" for row in self.discussion()]
        parts += [f"P|{title}" for title, _ in self.plans()]
        parts += [f"HP|{title}" for title, _ in self.plans(archived=True)]
        sections = self.sections
        for name in RECORD_SECTIONS:
            parts += [f"{name}|{title}|{digest(body, 10)}" for title, body in blocks(sections.get(name, ""))]
        parts += [f"RS|{ident}|{row.get('状态', '')}|{row.get('意见身份', '')}|{row.get('依据', '')}"
                  for ident, row in self.states()]
        parts.append("S|" + fields(self.text).get("状态", ""))
        return digest("\n".join(parts))

    def model_data(self):
        data = {"legacy": None, "body": self.sections.get("背景", ""), "references": [], "comments": []}
        documents = [data["body"], *(row["body"] for row in self.discussion())]
        for doc in documents:
            for match in MODEL_MARKER.finditer(visible(doc)):
                kind, value = match[1], json.loads(b64decode(match[2]))
                if kind == "legacy":
                    data.update(legacy=value["issue_id"], body=value["body"])
                elif kind == "initial":
                    data["body"] = value
                else:
                    data["references" if kind == "reference" else "comments"].append(value)
        for name, key in (("references", "reference_id"), ("comments", "comment_id")):
            entries = {row[key]: row for row in data[name]}
            data[name] = sorted(entries.values(), key=lambda row: int(row[key][1:]))
        return data
