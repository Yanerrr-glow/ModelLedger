"""Compare two issue readers without invoking write commands. Output is UTF-8 JSON."""

import argparse
from collections import Counter
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import issue_markdown
from workspace_issues import DEFAULT_PROJECT, WorkspaceError, WorkspaceIssues


AGENT = Path(__file__).resolve().parents[1] / "src" / "modelledger_agent.py"
PAGING = ("page", "total_pages", "total_rows", "shown_rows", "terminal_rows", "mode")


def load_legacy(path):
    spec = spec_from_file_location("legacy_issue_engine", path)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def snapshot(root):
    return {path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()}


def verification_ids(records, read_impl):
    # Timestamp headings predate explicit V numbers. Keep their bound I number and order.
    return [match[0] if (match := re.search(r"\bV[0-9]+\b", title)) else
            {"heading": title, "impl": read_impl(body)}
            for title, body in records]


def legacy_verification_target(body):
    match = re.search(r"-\s*验收对象：(I\d+)\b", body)
    return match[1] if match else ""


def legacy_values(engine, meta, body):
    state, _, summary = engine._summary_state(meta, body)
    verification = [(title, record) for title, record in engine._h3_sections(
        engine._h2_sections(body).get("验收记录", "")) if title.startswith("验收")]
    return {
        "status": meta["status"], "title": meta["title"], "hash": engine._text_hash(body),
        "summary": {"state": {"未写": "missing", "最新": "current", "过期": "stale"}[state],
                    "body": summary["body"] if summary else ""},
        "plan_versions": {"main": [engine._version_of(title) for title, _ in engine._plans(body)],
                          "archived": [engine._version_of(title) for title, _ in engine._history_plans(meta)]},
        "decisions": [match[1] for match, _ in engine._blocks(body, r"^### (D\d+)")],
        "implementations": [match[1] for match, _ in engine._blocks(body, r"^### (I\d+)")],
        "verifications": verification_ids(verification, legacy_verification_target),
    }


def native_values(doc):
    sections = doc.sections
    state, _, summary = doc.summary()

    def versions(archived):
        return [re.sub(r"[（(].*?[)）]", "", title).split()[-1].lower()
                for title, _ in doc.plans(archived=archived)]

    return {
        "status": doc.metadata["status"], "title": doc.metadata["title"], "hash": issue_markdown.digest(doc.text),
        "summary": {"state": {"缺失": "missing", "有效": "current", "过期": "stale"}[state],
                    "body": summary},
        "plan_versions": {"main": versions(False), "archived": versions(True)},
        "decisions": [ident for ident, _, _ in doc.records("决定记录", "D")],
        "implementations": [ident for ident, _, _ in doc.records("实施记录", "I")],
        "verifications": verification_ids([(title, body) for title, body in issue_markdown.blocks(
            sections.get("验收记录", "")) if title.startswith("验收")],
                                          lambda body: issue_markdown.fields(body).get("验收对象", "")),
    }


def view_lines(text, prefix):
    return [line for line in text.splitlines() if line.startswith(prefix)]


def run_navigation(native, command, expected):
    args = shlex.split(command)
    if (args[:2] != ["python", "-B"] or len(args) < 7 or Path(args[2]).resolve() != AGENT
            or args[3] != "--workspace"):
        raise ValueError(f"导航入口无效：{command}")
    tail = args[5:]
    project = None
    if tail[:1] == ["-p"]:
        project = tail[1]
        tail = tail[2:]
    # Validate the selected issue root and the exact read operation before running it.
    if WorkspaceIssues(Path(args[4]), project).path() != native.path() or tail != expected:
        raise ValueError(f"导航动作、编号或存储根不符：{command}")
    proc = subprocess.run(args, cwd=AGENT.parent, capture_output=True, encoding="utf-8", timeout=30)
    if proc.returncode:
        raise ValueError(f"导航退出 {proc.returncode}：{proc.stdout or proc.stderr}")
    reply = json.loads(proc.stdout)
    if reply.get("ok") is not True:
        raise ValueError(f"导航没有成功回执：{proc.stdout}")
    return reply["result"]


def check_navigation(native, doc, legacy, meta, body, page, old_text, view, stats):
    errors = {}
    rows = legacy._review_status_rows(meta, body)
    old_entry = view_lines(old_text, "展开单条：")[0].split()[-1]
    entry = old_entry if any(row["id"] == old_entry for row in rows) or not rows else rows[0]["id"]
    targets = {
        "entry": ("展开单条：", ["--entry", entry]),
        "full": ("完整上下文：", ["--full"]),
    }
    if page < view["total_pages"]:
        targets["next_page"] = ("下一页：", ["--page", str(page + 1)])
    actual = view.get("navigation", {})
    if actual.keys() != targets.keys():
        errors["navigation_keys"] = {"expected": sorted(targets), "native": sorted(actual)}
    for key, (label, args) in targets.items():
        try:
            command = actual[key]
            if view_lines(view["text"], label) != [label + command]:
                raise ValueError("正文命令与 navigation 字段不一致")
            result = run_navigation(native, command, ["issue-workflow", "review-context", meta["id"], *args])
            stats[key] += 1
            if result["hash"] != view["hash"] or result["id"] != meta["id"] or result["chars"] != len(result["text"]):
                raise ValueError("导航返回了不同议题、指纹或无效字数")
            if key == "entry":
                old = [item for item in legacy._review_occurrences(meta, body) if item["id"] == entry]
                expected_bodies = [issue_markdown.clean_display(item["body"]) for item in old]
                if (result["mode"] != key or result["entry"] != entry
                        or not all(text in result["text"] for text in expected_bodies)
                        or (not old and "没有审阅条目" not in result["text"])
                        or len(view_lines(result["text"], "## 出现 ")) != len(old)):
                    raise ValueError("单条返回模式、编号、出现次数或原文不符")
            elif key == "full":
                originals = [issue_markdown.clean_display(item["body"]) for item in legacy._merged_comments(meta, body)]
                plans = legacy._plans(body)
                if (result["mode"] != key or "## 讨论原文" not in result["text"]
                        or not all(text in result["text"] for text in originals)
                        or (plans and f"### {plans[-1][0]}" not in result["text"])):
                    raise ValueError("全文缺少当前方案或讨论原文")
            elif result != native._view(doc, "review-context", {"page": page + 1}):
                raise ValueError("复制下一页命令没有返回对应的页")
        except (KeyError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            errors[key] = str(exc)
    return errors


def compare_review(legacy, meta, body, project, native, doc, stats):
    errors = {}
    state, reasons, _ = legacy._summary_state(meta, body)
    reasons = reasons if state == "过期" else []
    old_rows = [(row["id"], row["state"], row["title"]) for row in legacy._review_status_rows(meta, body)
                if row["state"] not in legacy.REVIEW_TERMINAL]
    new_rows = [(row["id"], row["state"], row["title"]) for row in doc.review_rows()
                if row["state"] not in issue_markdown.TERMINAL]
    if old_rows != new_rows:
        errors["nonterminal"] = {"legacy": old_rows, "native": new_rows}
    first = native._view(doc, "review-context", {})
    old_text, old = legacy._render_short(meta, body, project=project, page=1, include_terminal=False)
    for page in range(1, min(first["total_pages"], old["pages"]) + 1):
        if page > 1:
            old_text, old = legacy._render_short(meta, body, project=project, page=page, include_terminal=False)
        new = first if page == 1 else native._view(doc, "review-context", {"page": page})
        expected = {**old, "total_pages": old["pages"], "mode": "short"}
        bad = {key: {"legacy": expected[key], "native": new.get(key)}
               for key in PAGING if expected[key] != new.get(key)}
        stats["pages_checked"] += 1
        for key, text, reported in (("legacy", old_text, old["chars"]), ("native", new["text"], new.get("chars"))):
            if not isinstance(reported, int) or reported != len(text) or reported > 3000:
                bad[f"{key}_chars"] = {"reported": reported, "actual": len(text)}
        if new.get("summary_reasons") != reasons or not all(reason in new["text"] for reason in reasons):
            bad["summary_reasons"] = {"legacy": reasons, "native": new.get("summary_reasons")}
        for name, prefix in (("terminal_hint", "终态 "), ("rows_shown", "- P"),
                             ("decision", "- 决定："), ("implementation", "- 实施："), ("verification", "- 验收："),
                             ("page_range", "本页 ")):
            left = view_lines(old_text, prefix)
            right = view_lines(new["text"], prefix)
            if left != right:
                bad[name] = {"legacy": left, "native": right}
        navigation = check_navigation(native, doc, legacy, meta, body, page, old_text, new, stats)
        if navigation:
            bad["navigation"] = navigation
        if bad:
            errors[f"page_{page}"] = bad
    return errors


def compare(root, legacy):
    central = root.name == DEFAULT_PROJECT and root.parent.name == "issues"
    native = WorkspaceIssues(root if central else root.parent)
    supported = native.path().resolve() == root and native.available()
    if central:
        project = legacy.DEFAULT_PROJECT
    else:
        project = (root.parent.relative_to(legacy.ROOT).as_posix()
                   if root.parent.is_relative_to(legacy.ROOT) else root.parent.as_posix())

    # The legacy list scans both folders for all Markdown files. Use its parsers
    # with the supplied paths so a checkout need not use the legacy project registry.
    old_paths = {path.relative_to(root).as_posix(): path
                 for folder in ("open", "closed") for path in (root / folder).glob("*.md")}
    new_paths = {path.relative_to(root).as_posix(): path
                 for folder in ("open", "closed") for path in native.path(folder).glob("*.md")} if supported else {}
    counts = dict.fromkeys(("same", "different", "unsupported", "errors"), 0)
    differences = []
    stats = Counter()
    for path in sorted(old_paths.keys() | new_paths.keys()):
        issue = {"path": path}
        try:
            old = new = None
            if path in old_paths:
                meta, body = legacy._parse(old_paths[path]), legacy._read_text(old_paths[path])
                old = legacy_values(legacy, meta, body)
            if path in new_paths:
                doc = native.read(native.path(*Path(path).parts))
                new = native_values(doc)
            if not supported:
                kind = "unsupported"
                issue["reason"] = "The native reader does not recognize this issue-root layout."
                issue["legacy"] = old
            elif old is None or new is None:
                kind = "different"
                issue["fields"] = {"discovery": {"legacy": old is not None, "native": new is not None}}
            else:
                fields = {key: {"legacy": value, "native": new[key]} for key, value in old.items()
                          if value != new[key]}
                if review := compare_review(legacy, meta, body, project, native, doc, stats):
                    fields["review_context"] = review
                for field, prefix in (("decisions", "D"), ("implementations", "I")):
                    old_next = prefix + str(len(old[field]) + 1)
                    new_next = native._next_record(new[field], prefix)
                    stats["next_record_ids_checked"] += 1
                    if old_next != new_next:
                        fields[f"next_{prefix}"] = {"legacy": old_next, "native": new_next}
                kind = "different" if fields else "same"
                issue["fields"] = fields
        except (OSError, ValueError, WorkspaceError, SystemExit) as exc:
            kind = "errors"
            issue["reason"] = str(exc)
        counts[kind] += 1
        if kind != "same":
            differences.append({**issue, "kind": kind})
    return {"root": str(root), "counts": counts, "checks": stats, "issues": differences}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("legacy_issue_py", type=Path, help="path to the legacy issue.py")
    parser.add_argument("issue_roots", type=Path, nargs="+", help="directories containing open/ and closed/")
    args = parser.parse_args()
    if not args.legacy_issue_py.is_file():
        parser.error(f"legacy issue.py does not exist: {args.legacy_issue_py}")
    roots = list(dict.fromkeys(path.resolve() for path in args.issue_roots))
    for root in roots:
        if not root.is_dir() or not any((root / folder).is_dir() for folder in ("open", "closed")):
            parser.error(f"expected an issue root containing open/ or closed/: {root}")

    before = {root: snapshot(root) for root in roots}
    legacy = load_legacy(args.legacy_issue_py.resolve())
    projects = []
    for root in roots:
        try:
            projects.append(compare(root, legacy))
        except (OSError, ValueError, WorkspaceError, SystemExit) as exc:
            projects.append({"root": str(root), "counts": {"same": 0, "different": 0,
                             "unsupported": 0, "errors": 1}, "error": str(exc), "issues": []})

    total = Counter()
    field_counts = Counter()
    unchanged = True
    for root, result in zip(roots, projects):
        after = snapshot(root)
        hashes_match = before[root] == after
        result["sha256"] = {"unchanged": hashes_match, "before": before[root], "after": after}
        unchanged = unchanged and hashes_match
        total.update(result["counts"])
        for issue in result["issues"]:
            field_counts.update(issue.get("fields", {}).keys())

    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({"counts": total, "field_differences": field_counts, "sha256_unchanged": unchanged,
                      "projects": projects}, ensure_ascii=False, indent=2))
    return int(not unchanged or any(total[key] for key in ("different", "unsupported", "errors")))


if __name__ == "__main__":
    raise SystemExit(main())
