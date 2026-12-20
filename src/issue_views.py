"""Read views for the Markdown issue workflow."""

import re

if __package__:
    from .issue_markdown import RECORD_SECTIONS, SUMMARY_LIMIT, TERMINAL, blocks, clean_display, fields
    from .workspace_common import WorkspaceError
else:
    from issue_markdown import RECORD_SECTIONS, SUMMARY_LIMIT, TERMINAL, blocks, clean_display, fields
    from workspace_common import WorkspaceError


SHORT_LIMIT = 3000


def clip(value, limit):
    flat = " ".join(value.split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def body_result(text, **details):
    return {"text": text, "chars": len(text), **details}


def history_view(doc, token):
    if not token:
        return body_result(clean_display(doc.history) or "暂无归档历史。")
    rows = []

    def hits(label, body):
        return (label + "\n" + "\n".join(lines)) if (lines := [row for row in body.splitlines() if token in row]) else ""

    entries = {}
    for entry in doc.reviews():
        if entry["id"] == token:
            entries.setdefault(entry["key"], []).append(entry["body"])
    for comment in doc.discussion():
        where = "历史" if comment["source"] == "history" else "当前"
        label = f"### 讨论[{where}] · {comment['by']} · {comment['at']}（{comment['type']}）"
        if matches := entries.get(comment["key"]):
            included_lines = {line for match in matches for line in match.splitlines()}
            other_hits = [line for line in comment["body"].splitlines() if token in line and line not in included_lines]
            rows.append(f"{label}\n" + "\n\n".join([*matches, *other_hits]))
        else:
            rows.append(hits(label, comment["body"]))
    rows.extend(hits(f"### [历史] {name}", body) for name, body in doc.plans(archived=True))
    for section in ("方案", *RECORD_SECTIONS, "意见状态记录"):
        for name, body in blocks(doc.sections.get(section, "")):
            label = f"### {name}"
            if section != "方案" and name.split()[0] == token:
                rows.append(f"{label}\n{body}")
            else:
                rows.append(hits(label, body))
    text = clean_display("\n\n".join(filter(None, rows))) or f"（正文里没有出现 {token}）"
    return body_result(text, entry=token)


def record_blocks(doc):
    decisions = list(doc.records("决定记录", "D"))
    implementations = list(doc.records("实施记录", "I"))
    verdicts = [(title, body) for title, body in blocks(doc.sections.get("验收记录", ""))
                if title.startswith("验收")]
    return decisions, implementations, verdicts


def show_view(doc, options):
    decisions, implementations, verdicts = record_blocks(doc)
    current = {"current_decision": decisions[-1][0] if decisions else "",
               "latest_impl": implementations[-1][0] if implementations else ""}
    if token := options.get("plan"):
        token = token.lower()
        token = f"v{token}" if token.isdecimal() else token
        for title, body in doc.plans() + doc.plans(archived=True):
            if re.match(rf"方案 {re.escape(token)}(?:\s|[（(]|$)", title, re.I):
                return body_result(f"### {title}\n{body}".rstrip(), **current)
        raise WorkspaceError(404, "找不到方案版本")
    if section := options.get("section"):
        sections = doc.sections
        if section not in sections:
            raise WorkspaceError(404, "找不到议题小节")
        body = f"## {section}\n{sections[section]}"
        if section == "讨论记录" and (archived := doc.archived_sections.get("已归档讨论")):
            body = f"## 讨论记录（合并历史归档；原文在 history）\n{archived}\n\n## 讨论记录（当前）\n{sections[section]}"
        return body_result(body, **current)
    if not options.get("current"):
        return body_result(doc.text, **current)
    meta = doc.metadata
    head = f"- 状态：{meta['status']}"
    links = fields(doc.text).get("关联")
    if links:
        head += f"｜关联：{links}"
    if meta["updated"]:
        head += f"｜更新：{meta['updated']}"
    chunks = [head, plan_view(doc)]
    for records in (decisions, implementations, verdicts):
        if records:
            title, body = records[-1][-2:]
            chunks.append(f"### {title}\n{body}".rstrip())
    return body_result("\n\n".join(chunks), **current)


def plan_view(doc, older=0):
    plans = doc.plans()
    if not plans:
        return "（还没有方案）"
    title, body = plans[max(0, len(plans) - 1 - max(0, older))]
    return f"### {title}\n{body}".rstrip()


def review_prefix(doc, state, reasons, summary):
    meta = doc.metadata
    plans = doc.plans()
    plan = re.sub(r"[（(].*?[)）]", "", plans[-1][0]).split()[-1] if plans else "（无方案）"
    label = {"有效": "最新", "缺失": "未写", "过期": "过期"}[state]
    lines = [f"# {meta['issue_id']} 复审短视图", f"- 状态：{meta['status']}｜方案：{plan}｜摘要：{label}"]
    if summary:
        if reasons:
            lines.append("> ⚠ 摘要可能过期：" + "；".join(reasons) + "。以下摘要仍是写入时原文。")
        lines.append(summary)
        if len(summary) > SUMMARY_LIMIT:
            lines.append(f"> 摘要正文 {len(summary)} 字符，超过 {SUMMARY_LIMIT} 上限，需重写。")
    else:
        lines.append("（未写摘要：不根据标题、方案或意见状态自动推断结论。）")
    decisions, implementations, verdicts = record_blocks(doc)
    decision, impl, verdict = "未写决定", "无实施记录", "无验收记录"
    if decisions:
        decision, _, body = decisions[-1]
        first = next((row for row in map(str.strip, body.splitlines())
                      if row and not row.startswith(("- ", "<!--"))), "")
        if first:
            decision += "｜" + clip(first, 80)
    if implementations:
        impl, _, body = implementations[-1]
        basis = fields(body).get("依据决定", "").split()
        files = re.findall(r"^\s*-\s*`([^`]+)`", body, re.M)
        impl += (f"｜依据 {basis[0]}" if basis else "｜未写依据") + f"｜文件 {len(files)} 个"
    if verdicts:
        title, body = verdicts[-1]
        record = fields(body)
        target = record.get("验收对象", "").split()
        outcome = record.get("结果", "").split()
        when = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d", title)
        verdict = "｜".join([target[0] if target else "未写对象", outcome[0] if outcome else "未写结果"]
                            + ([when[0]] if when else []))
    lines.extend(["", "## 当前 D/I/验收", f"- 决定：{decision}", f"- 实施：{impl}", f"- 验收：{verdict}"])
    return "\n".join(lines)


def source(row):
    return "历史" if row["source"] == "history" else "当前"


def review_entry(doc, token, rows):
    occurrences = [entry for entry in doc.reviews() if entry["id"] == token]
    if not occurrences:
        if not rows and token == "P1-1":
            return body_result("（没有审阅条目）", mode="entry", entry=token)
        raise WorkspaceError(404, f"没有这条审阅意见：{token}")
    current = next(row for row in rows if row["id"] == token)
    parts = [f"# {doc.metadata['issue_id']} 意见 {token}（完整原文）",
             f"- 当前状态：{current['state']}", f"- 状态说明：{current['why']}"]
    if current["state_basis"]:
        parts[-1] += f"；依据：{current['state_basis']}"
    for index, row in enumerate(occurrences, 1):
        parts.append(f"## 出现 {index}/{len(occurrences)}：{row['by']} · {row['at']}（{source(row)}）")
        parts.append(f"- 审阅依据：{row['basis'] or '（未写）'}")
        if row["files"]:
            parts.append(f"- 文件指纹：{row['files']}")
        parts.append(row["body"])
    return body_result(clean_display("\n\n".join(parts)), mode="entry", entry=token)


def review_full(doc, prefix, rows, older):
    parts = [prefix, "## 当前方案", plan_view(doc, older), "## 意见状态"]
    for row in rows:
        tail = f"；依据：{clip(row['state_basis'], 120)}" if row["state_basis"] else ""
        parts.append(f"- {row['id']}｜{row['title']}｜{row['state']}｜{row['why']}{tail}")
    if not rows:
        parts.append("（没有审阅条目）")
    parts.append("## 讨论原文（当前 + 历史，按归档顺序）")
    discussion = list(doc.discussion())
    if not discussion:
        parts.append("（没有讨论）")
    for row in discussion:
        parts.append(f"### {row['by']} · {row['at']} · {row['type']}（{source(row)}）")
        parts.append(row["body"])
    sections = doc.sections
    parts.extend(f"## {name}\n{sections[name]}" for name in RECORD_SECTIONS if sections.get(name))
    return body_result(clean_display("\n\n".join(parts)), mode="full")


def render_pages(lines, rows, terminal, include_terminal, command):
    row_lines = [f"- {row['id']}｜{clip(row['title'], 48)}｜{row['state']}" for row in rows]
    for reserve in (320, 420, 520, 640):
        capacity = max(80, SHORT_LIMIT - len("\n".join(lines)) - reserve)
        limits = []
        start = used = 0
        for index, row in enumerate(row_lines):
            need = len(row) + 1
            if index > start and used + need > capacity:
                limits.append((start, index))
                start, used = index, 0
            used += need
        limits.append((start, len(rows)))
        rendered = []
        for index, (start, end) in enumerate(limits, 1):
            ident = rows[start]["id"] if end > start else "P1-1"
            if end == start and terminal and not any(row["id"] == ident for row in terminal):
                ident = terminal[0]["id"]
            navigation = {"entry": f"{command} --entry {ident}", "full": f"{command} --full"}
            part = [*lines, *row_lines[start:end]]
            remaining = len(rows) - end
            if rows:
                tail = f"未显示 {remaining} 条。" if remaining else "已全部显示。"
                part.extend(["", f"本页 {start + 1}–{end}/{len(rows)} 条；{tail}"])
            if remaining:
                option = " --all" if include_terminal else ""
                navigation["next_page"] = f"{command}{option} --page {index + 1}"
                part.append("下一页：" + navigation["next_page"])
            if terminal and not include_terminal:
                part.append(f"终态 {len(terminal)} 条未列；完整查看用 --full。")
            part.extend(["展开单条：" + navigation["entry"], "完整上下文：" + navigation["full"]])
            text = "\n".join(part)
            rendered.append(body_result(text, mode="short", page=index, total_pages=len(limits), pages=len(limits),
                                        total_rows=len(rows), shown_rows=end - start, terminal_rows=len(terminal),
                                        navigation=navigation))
        if all(item["chars"] <= SHORT_LIMIT for item in rendered):
            return rendered
    raise WorkspaceError(400, "短视图无法压到 3000 字符内，请用 --entry 或 --full")


def review_view(doc, options, command):
    state, reasons, summary = doc.summary()
    extra = {"summary_state": state, "summary_reasons": reasons}
    rows = list(doc.review_rows())
    if token := options.get("entry"):
        return review_entry(doc, token.upper(), rows) | extra
    prefix = review_prefix(doc, state, reasons, summary)
    if options.get("full"):
        return review_full(doc, prefix, rows, options.get("older", 0)) | extra
    terminal = [row for row in rows if row["state"] in TERMINAL]
    include_terminal = options.get("all", False)
    if not include_terminal:
        rows = [row for row in rows if row["state"] not in TERMINAL]
    lines = [prefix, "", "## 意见（含终态）" if include_terminal else "## 待处理意见（非终态）"]
    if not rows:
        lines.append("（没有待处理意见）")
    pages = render_pages(lines, rows, terminal, include_terminal, command)
    page = options.get("page", 1)
    if not 1 <= page <= len(pages):
        raise WorkspaceError(400, f"页码 {page} 超出范围：共 {len(pages)} 页")
    return pages[page - 1] | extra
