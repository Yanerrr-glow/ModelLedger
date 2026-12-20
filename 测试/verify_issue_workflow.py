"""ModelLedger port of the workspace issue self-check sections 1–8."""

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
from unittest.mock import patch

from test_temp import managed_temp_dir

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "src" / "modelledger_agent.py"
sys.path.insert(0, str(TOOL.parent))

from issue_markdown import comments, digest, discussion_batches
from workspace_issues import WorkspaceError, WorkspaceIssues, atomic_text

passed = 0
failed = 0


def invoke(argv, *, cwd=None):
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, encoding="utf-8", timeout=30)
    envelope = json.loads(proc.stdout)
    assert envelope["ok"] == (proc.returncode == 0), (argv, proc.stdout, proc.stderr)
    return proc.returncode, envelope, proc.stdout


def run_json(*argv):
    action, ident, *args = argv
    if action == "new":
        command = ["issue-create", "--title", ident, "--body", "临时夹具", "--author", args[-1]]
    else:
        command = ["issue-workflow", action, ident, *args]
    rc, envelope, out = invoke([sys.executable, "-B", str(TOOL), "--workspace", str(PROJ), *command])
    return rc, envelope.get("result", {}), out


def run(*argv):
    rc, payload, out = run_json(*argv)
    return rc, payload.get("text", out)


def run_navigation(command):
    # Execute the copied command with a different cwd.
    rc, envelope, out = invoke(shlex.split(command), cwd=FIXTURES)
    assert rc == 0, out
    return envelope["result"]


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}\n        {detail.strip()[:600]}")


def issue_path(ident: str) -> Path:
    for folder in ("open", "closed"):
        for path in sorted((ISSUES / folder).glob(f"{ident}-*.md")):
            return path
    raise AssertionError(f"找不到议题 {ident}")


def issue_text(ident: str) -> str:
    return issue_path(ident).read_text(encoding="utf-8")


def set_issue_text(ident: str, text: str) -> None:
    issue_path(ident).write_text(text, encoding="utf-8")


def issue_hash(ident: str) -> str:
    rc, out = run("hash", ident)
    if rc != 0:
        raise AssertionError(out)
    return out.strip().splitlines()[-1]


def new_issue(title: str) -> str:
    before = {p.name for p in (ISSUES / "open").glob("*.md")}
    rc, out = run("new", title, "--by", "think")
    if rc != 0:
        raise AssertionError(out)
    after = {p.name for p in (ISSUES / "open").glob("*.md")}
    created = after - before
    if len(created) != 1:
        raise AssertionError(f"新建议题数量异常：{created}")
    name = next(iter(created))
    # Seed the legacy template's A slot for version-compatibility scenarios.
    path = ISSUES / "open" / name
    raw = path.read_text(encoding="utf-8")
    path.write_text(raw + "\n## 方案\n\n### 方案 A\n备选模板。\n", encoding="utf-8")
    return name[:4]


def write_fixture(name: str, text: str) -> str:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    path = FIXTURES / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def entry_ids(text: str) -> set[str]:
    return set(re.findall(r"(?m)^- (P\d+-\d+)｜", text))


def find_plan_start(text: str) -> int:
    return text.index("## 方案\n")


def slice_until_next_h2(text: str, start: int) -> str:
    """从 start 起截到下一个 fenced code 之外的 ## 标题。"""
    begin = text.count("\n", 0, start)
    out: list[str] = []
    fenced = False
    for line in text.splitlines()[begin:]:
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            break
        out.append(line)
    return "\n".join(out)


def main() -> int:
    (ISSUES / "open").mkdir(parents=True)
    (ISSUES / "closed").mkdir(parents=True)
    FIXTURES.mkdir(parents=True)

    print("1) 建单与多段审阅：标题只取首句，验收不被吞")
    check("new 成功", new_issue("自检议题") == "0001")
    rc, out = run("comment", "0001", "--body", "缺依据", "--by", "think", "--type", "review")
    check("review 缺 --basis/--files 应拒绝", rc != 0, out)
    review_body = """P1-1｜统一互动准入。第一段只写标题与问题。
第二段写理由与边界，不能从清单里丢失。
验收：覆盖别人互聊、引用第三人、自回灌。
P1-2（§3.1—3.2）明确采集入口。第一段。
第二段保留原作者、时间与依据。
验收：同平台消息最多入账一次。"""
    rc, out = run("comment", "0001", "--by", "think", "--type", "review",
                  "--basis", "方案 v1", "--body-file", write_fixture("review1.md", review_body))
    check("带依据的多段 review 成功", rc == 0, out)
    check("状态推进到 discussed", "discussed" in issue_text("0001"))
    body = issue_text("0001")
    check("审阅清单短标题不吞验收",
          "| P1-1 | 统一互动准入 |" in body and "覆盖别人互聊" not in body.split("## 审阅清单")[1].split("## 决定记录")[0],
          body[:1200])
    rc, out = run("review-context", "0001", "--entry", "P1-1")
    check("--entry 保留多段与验收",
          rc == 0 and "第二段写理由与边界" in out and "验收：覆盖别人互聊" in out, out[:500])
    check("--entry 带审阅依据", "审阅依据：方案 v1" in out, out[:500])
    rc, out = run("review-context", "0001")
    check("无摘要时明说未写、不推断", rc == 0 and "摘要：未写" in out and "不根据标题" in out, out[:400])
    check("默认短视图 <=3000 字符", len(out) <= 3000, str(len(out)))
    check("无显式状态时编号出现也不算解决", "待回应" in out, out[:600])
    text = issue_text("0001").replace(
        "| P1-1 | 统一互动准入 | 待回应 |", "| P1-1 | 统一互动准入 | 已落实 |", 1)
    set_issue_text("0001", text)
    rc, out = run("review-state", "0001", "--entry", "P1-2", "--state", "暂缓", "--by", "think",
                  "--basis", "迁移夹具：只验证旧清单已落实不被采信")
    refreshed = issue_text("0001")
    p1_line = next((line for line in refreshed.splitlines() if line.startswith("| P1-1 |")), "")
    check("旧清单已落实迁移为待回应", rc == 0 and "待回应" in p1_line and "已落实" not in p1_line,
          p1_line)

    print("2) 摘要在锁内绑定方案/游标，过期只提示")
    rc, out = run("summary", "0001", "--expect", issue_hash("0001"), "--by", "think",
                  "--body-file", write_fixture("sum1.md", "当前摘要：先确认边界，再补实施。"))
    check("写摘要成功", rc == 0, out)
    rc, out = run("review-context", "0001")
    check("摘要显示最新", "摘要：最新" in out and "当前摘要：先确认边界" in out, out[:600])
    rc, out = run("comment", "0001", "--body", "追加一条普通说明", "--by", "think")
    check("摘要后追加评论成功", rc == 0, out)
    rc, out = run("review-context", "0001")
    check("摘要过期提示新记录", "摘要可能过期" in out and "新记录" in out, out[:700])
    old_hash = issue_hash("0001")
    rc, out = run("summary", "0001", "--expect", old_hash, "--by", "think",
                  "--body-file", write_fixture("sum_long.md", "长" * 1201))
    check("摘要超过1200字符应拒绝", rc != 0, out)
    check("超长摘要拒绝后正文不变", issue_hash("0001") == old_hash)
    rc, out = run("summary", "0001", "--expect", "deadbeef1234", "--by", "think",
                  "--body-file", write_fixture("sum2.md", "不应写入"))
    check("摘要错误指纹应拒绝", rc != 0 and issue_hash("0001") == old_hash, out)

    print("3) 状态显式追加；新审阅重开；暂缓/待验证在短视图可见")
    rc, out = run("review-state", "0001", "--entry", "P1-1", "--state", "待验证", "--by", "think")
    check("状态缺 --basis 应拒绝", rc != 0, out)
    rc, out = run("review-state", "0001", "--entry", "P1-1", "--state", "待验证", "--by", "think",
                  "--basis", "方案 v1 §3 已纳入，待离线验证")
    check("写待验证状态成功", rc == 0, out)
    check("清单反映待验证", "待验证" in issue_text("0001"), issue_text("0001")[-1200:])
    rc, body = run("hash", "0001")
    rc, out = run("revise", "0001", "--by", "think", "--expect", body.strip(),
                  "--basis", "P1-1/P1-2",
                  "--body-file", write_fixture("plan2.md", """#### 1. 统一准入

按 P1-1 统一互动准入，按 P1-2 补稳定身份。

#### 2. 采集与去重

平台消息只入账一次。"""))
    check("revise v2 成功", rc == 0, out)
    table = issue_text("0001").split("## 审阅清单")[1].split("## 决定记录")[0]
    p1_line = next((line for line in table.splitlines() if line.startswith("| P1-1 |")), "")
    check("方案提到编号仍不改状态", "待验证" in p1_line and "已解决" not in p1_line, p1_line)
    rc, out = run("comment", "0001", "--by", "codex", "--type", "review",
                  "--basis", "方案重新审阅",
                  "--body-file", write_fixture("review2.md",
                                               "P1-1｜新审阅：上一轮结论不再自动沿用。\n\n"
                                               "验收：必须重新判断。"))
    check("同 ID 新审阅追加成功", rc == 0, out)
    rc, out = run("review-context", "0001")
    check("新审阅把同 ID 自动重开为待回应", "P1-1｜新审阅" in out and "待回应" in out, out[:900])
    rc, out = run("review-state", "0001", "--entry", "P1-1", "--state", "暂缓", "--by", "think",
                  "--basis", "等待第 2 轮样本，暂不推进")
    check("写暂缓成功", rc == 0, out)
    rc, out = run("review-state", "0001", "--entry", "P1-2", "--state", "待验证", "--by", "think",
                  "--basis", "方案 v2 §2 已纳入，待回放")
    check("写待验证成功", rc == 0, out)
    rc, out = run("review-context", "0001")
    check("短视图列出暂缓与待验证", "暂缓" in out and "待验证" in out, out[:1200])

    print("4) 代码块标题不解析；非法标题/重复顶层结构无副作用")
    rc, out = run("revise", "0001", "--by", "think", "--expect", issue_hash("0001"),
                  "--body-file", write_fixture("plan3.md", """#### 3. 代码块

```text
## 伪造二级
### 伪造三级
```

#### 4. 正常结构

正文。"""))
    check("含代码块标题的 H4 方案可写", rc == 0, out)
    rc, out = run("show", "0001", "--section", "伪造二级")
    check("代码块里的 ## 不被当小节", rc != 0, out)
    before = issue_hash("0001")
    rc, out = run("revise", "0001", "--by", "think", "--expect", before,
                  "--body-file", write_fixture("bad_h2.md", "## 逃出方案\n\n非法。"))
    check("revise 拒绝正文 H2", rc != 0 and "结构标题" in out, out)
    check("非法 H2 无副作用", issue_hash("0001") == before)
    rc, out = run("revise", "0001", "--by", "think", "--expect", before,
                  "--body-file", write_fixture("bad_h3.md", "### 逃出方案\n\n非法。"))
    check("revise 拒绝正文 H3", rc != 0 and issue_hash("0001") == before, out)
    rc, out = run("revise", "0001", "--by", "think", "--expect", before,
                  "--body-file", write_fixture("bad_h1.md", "# 逃出方案\n\n非法。"))
    check("revise 拒绝正文 H1", rc != 0 and issue_hash("0001") == before, out)

    dup = new_issue("重复顶层结构")
    text = issue_text(dup)
    text = text.replace("## 方案\n", "## 背景\n\n重复的背景。\n\n## 方案\n", 1)
    set_issue_text(dup, text)
    before = issue_hash(dup)
    rc, out = run("revise", dup, "--by", "think", "--expect", before,
                  "--body-file", write_fixture("dup_plan.md", "#### 1. 正常\n\n正文。"))
    check("重复二级标题应报错", rc != 0 and "重复二级标题" in out, out)
    check("重复顶层结构拒绝后不写", issue_hash(dup) == before)

    print("5) 短视图分页：每页<=3000，跨页无丢项")
    page_id = new_issue("分页预算")
    many = []
    for index in range(1, 61):
        many.append(f"P1-{index}｜第 {index} 条意见的短标题" + "很长的标题说明" * 5 + "。第一段说明。")
        many.append("第二段补充，验收：必须保留但不应进入短标题。")
    rc, out = run("comment", page_id, "--by", "codex", "--type", "review",
                  "--basis", "分页夹具", "--body-file", write_fixture("many.md", "\n".join(many)))
    check("60 条意见写入成功", rc == 0, out)
    summary_text = "分页摘要。" + "详细结论。" * 230
    rc, out = run("summary", page_id, "--expect", issue_hash(page_id), "--by", "think",
                  "--body-file", write_fixture("sum_page.md", summary_text))
    check("分页摘要写入成功", rc == 0 and len(summary_text) <= 1200, out)
    rc, payload, out = run_json("review-context", page_id)
    check("默认短视图 JSON 成功", rc == 0 and payload.get("mode") == "short", out[:300])
    pages = int(payload.get("pages", 0))
    check("内容足够触发分页", pages >= 2, str(payload))
    seen: set[str] = set()
    page_ok = True
    detail = ""
    for number in range(1, pages + 1):
        rc, payload, out = run_json("review-context", page_id, "--page", str(number))
        page_text = payload.get("text", "")
        if rc != 0 or len(page_text) > 3000:
            page_ok = False
            detail = page_text[:300]
            break
        seen |= entry_ids(page_text)
        if number < pages and ("未显示" not in page_text or f"--page {number + 1}" not in page_text):
            page_ok = False
            detail = page_text[-300:]
            break
    check("每页<=3000且中间页有未显示数与下一页", page_ok, detail)
    check("跨页收集到全部 60 条", len(seen) == 60, f"{len(seen)}：{sorted(seen)[:5]}")
    rc, out = run("review-context", page_id, "--page", str(pages + 1))
    check("越界页码明确报错", rc != 0, out)
    rc, payload, out = run_json("review-context", page_id)
    check("短视图命令使用绝对入口", TOOL.resolve().as_posix() in payload.get("text", ""),
          payload.get("text", "")[-300:])
    rc, out = run("review-state", page_id, "--entry", "P1-30", "--state", "已解决",
                  "--basis", "分页终态夹具：显式验证通过", "--by", "think")
    check("分页夹具写终态成功", rc == 0, out)
    rc, payload, out = run_json("review-context", page_id, "--all")
    all_pages = int(payload.get("pages", 0))
    check("--all 第一页下一页保留选项",
          all_pages > 1 and "--all --page 2" in payload.get("text", ""), payload.get("text", "")[-500:])
    seen_all: set[str] = set()
    for number in range(1, all_pages + 1):
        row_ids = entry_ids(payload["text"])
        check(f"--all 第 {number} 页字段与行一致",
              payload["page"] == number and payload["total_pages"] == all_pages
              and payload["chars"] == len(payload["text"]) <= 3000 and payload["terminal_rows"] == 1
              and payload["shown_rows"] == len(row_ids) and payload["total_rows"] == 60 and not (seen_all & row_ids))
        seen_all |= row_ids
        if number < all_pages:
            payload = run_navigation(payload["navigation"]["next_page"])
    check("--all 跨页含终态 60 条", seen_all == {f"P1-{n}" for n in range(1, 61)})
    entry = run_navigation(payload["navigation"]["entry"])
    full = run_navigation(payload["navigation"]["full"])
    check("实际执行单条和全文导航", entry["mode"] == "entry" and "验收：必须保留" in entry["text"]
          and full["mode"] == "full" and "P1-60" in full["text"])

    print("6) compact：先归档后移出、重复运行、哈希失败、历史检索")
    before = issue_hash(page_id)
    rc, out = run("compact", page_id, "--expect", "0" * 12, "--by", "think")
    check("compact 错误指纹拒绝", rc != 0 and issue_hash(page_id) == before, out)
    rc, out = run("compact", page_id, "--expect", before, "--dry-run", "--by", "think")
    check("compact dry-run 不写", rc == 0 and issue_hash(page_id) == before, out)
    rc, out = run("compact", page_id, "--expect", before, "--by", "think")
    check("compact 成功", rc == 0, out)
    hist = ISSUES / "history" / issue_path(page_id).name
    check("history 文件已生成", hist.exists())
    hist_text = hist.read_text(encoding="utf-8")
    check("讨论原文进入专用讨论区", "## 已归档讨论" in hist_text and "第 1 条意见的短标题" in hist_text)
    check("主文件只留历史定位", "compacted-to:" in issue_text(page_id)
          and "第二段补充" not in issue_text(page_id))
    rc, out = run("review-context", page_id, "--entry", "P1-1")
    check("归档后仍能完整读单条", rc == 0 and "第二段补充，验收" in out and "历史" in out, out[:500])
    rc, out = run("review-context", page_id, "--full")
    check("--full 显式完整且含历史原文",
          rc == 0 and "讨论原文" in out and "历史" in out and len(out) > 3000, out[:400])
    rc, out = run("history", page_id, "--entry", "P1-1")
    check("history 检索合并归档", rc == 0 and "讨论[历史]" in out and "P1-1" in out, out[:400])
    rc, out = run("show", page_id, "--section", "讨论记录")
    check("show --section 讨论记录合并历史", rc == 0 and "合并历史" in out and "第 1 条意见" in out, out[:400])
    rc, payload, out = run_json("review-context", page_id, "--all")
    check("compact 后意见总数不丢", rc == 0 and payload.get("total_rows") == 60, str(payload))
    before = issue_hash(page_id)
    rc, out = run("compact", page_id, "--expect", before, "--by", "think")
    check("重复 compact 幂等", rc == 0 and '"already_compacted": true' in out, out)
    check("重复 compact 摘要标记只一份", hist.read_text(encoding="utf-8").count("<!-- compacted:") == 1)

    print("6b) 归档批次边界、失败重试去重、真正新审阅才重开")
    batch_id = new_issue("归档批次")
    body_a = "P1-1｜批次 A 标题。第一段 A。\n\n第二段 A，验收：A 原文必须完整。"
    rc, out = run("comment", batch_id, "--by", "codex", "--type", "review",
                  "--basis", "批次 A 依据", "--body-file", write_fixture("batch_a.md", body_a))
    check("批次 A 写入成功", rc == 0, out)
    rc, out = run("review-state", batch_id, "--entry", "P1-1", "--state", "已纳入方案",
                  "--by", "think", "--basis", "批次 A 状态依据")
    check("批次 A 标状态成功", rc == 0, out)
    rc, out = run("compact", batch_id, "--expect", issue_hash(batch_id), "--by", "think")
    check("批次 A compact 成功", rc == 0, out)
    rc, out = run("comment", batch_id, "--body", "批次 B 无关说明。", "--by", "codex")
    check("批次 B 写入成功", rc == 0, out)
    rc, out = run("compact", batch_id, "--expect", issue_hash(batch_id), "--by", "think")
    check("批次 B compact 成功", rc == 0, out)
    hist_text = (ISSUES / "history" / issue_path(batch_id).name).read_text(encoding="utf-8")
    check("两批各有独立归档标记", hist_text.count("<!-- compacted:") == 2)
    rc, out = run("review-context", batch_id, "--entry", "P1-1")
    check("第二批不改变 A 的评论身份与状态",
          rc == 0 and "出现 1/1" in out and "已纳入方案" in out
          and "第二段 A，验收：A 原文必须完整。" in out
          and "讨论归档" not in out and "批次 B" not in out, out[:1200])
    rc, out = run("comment", batch_id, "--by", "codex", "--type", "review",
                  "--basis", "真正新审阅",
                  "--body-file", write_fixture("batch_new.md", "P1-1｜真正新审阅。\n\n验收：重新判断。"))
    check("同 ID 真正新审阅写入成功", rc == 0, out)
    rc, out = run("review-context", batch_id, "--entry", "P1-1")
    check("只有真正新审阅才把 A 重开",
          rc == 0 and "出现 2/2" in out and "待回应" in out, out[:1200])

    retry_id = new_issue("归档重试")
    rc, out = run("comment", retry_id, "--by", "codex", "--type", "review",
                  "--basis", "重试依据",
                  "--body-file", write_fixture("retry_a.md", body_a))
    check("重试夹具评论成功", rc == 0, out)
    rc, out = run("review-state", retry_id, "--entry", "P1-1", "--state", "待验证",
                  "--by", "think", "--basis", "重试夹具：等待验证")
    check("重试夹具状态成功", rc == 0, out)
    main_before = issue_text(retry_id)
    rc, out = run("compact", retry_id, "--expect", issue_hash(retry_id), "--by", "think")
    check("重试夹具首次归档成功", rc == 0, out)
    set_issue_text(retry_id, main_before)       # 模拟 history 已写、主文件写失败
    rc, out = run("review-context", retry_id, "--entry", "P1-1")
    check("归档已写但主文件未写时读取去重",
          rc == 0 and "出现 1/1" in out and "待验证" in out
          and "第二段 A，验收：A 原文必须完整。" in out, out[:1200])
    hist_retry = ISSUES / "history" / issue_path(retry_id).name
    check("失败现场只有一份归档标记", hist_retry.read_text(encoding="utf-8").count("<!-- compacted:") == 1)
    rc, out = run("compact", retry_id, "--expect", issue_hash(retry_id), "--by", "think")
    check("失败后重试 compact 成功", rc == 0, out)
    check("重试不重复归档", hist_retry.read_text(encoding="utf-8").count("<!-- compacted:") == 1)
    rc, out = run("review-context", retry_id, "--entry", "P1-1")
    check("重试后 A 原文与状态不变",
          rc == 0 and "出现 1/1" in out and "待验证" in out
          and "第二段 A，验收：A 原文必须完整。" in out, out[:1200])

    print("6c) 旧格式 prefix 与 fenced 假批次头")
    legacy_a = ("<!-- by: codex at: 2026-11-06 21:00 type: review -->\n"
                "审阅依据：旧格式\nP1-1｜旧格式 A。\n\n"
                "A 第二段，验收：A 必须完整可检索。")
    new_b = ("<!-- by: codex at: 2026-11-06 21:01 type: review -->\n"
             "审阅依据：新格式\nP1-2｜新格式 B。\n\nB 第二段。")
    new_b_block = f"### 讨论归档 2026-11-06 21:01\n\n<!-- compacted: {digest(new_b, 64)} by: dsh -->\n\n{new_b}"
    legacy_body = legacy_a + "\n\n" + new_b_block
    batches = discussion_batches(legacy_body)
    check("旧 prefix 保留为独立 legacy 批次", len(batches) == 2, str(len(batches)))
    legacy_orig = next(comments(legacy_a, source="history"))
    legacy_kept = next(comments(batches[0], source="history"))
    check("旧 A 的 body/key 不变",
          legacy_kept["key"] == legacy_orig["key"] and legacy_kept["body"] == legacy_orig["body"],
          legacy_kept["body"][:300])
    check("新 B 仍单独解析",
          "P1-2｜新格式 B。" in next(comments(batches[1], source="history"))["body"])
    legacy_id = new_issue("旧格式检索")
    hist = ISSUES / "history" / issue_path(legacy_id).name
    hist.parent.mkdir(parents=True, exist_ok=True)
    hist.write_text("# 旧格式检索 history\n\n## 已归档讨论\n\n" + legacy_body + "\n",
                    encoding="utf-8")
    rc, out = run("review-context", legacy_id, "--entry", "P1-1")
    check("旧 A 可从 history 完整检索",
          rc == 0 and "A 第二段，验收：A 必须完整可检索。" in out and "讨论归档" not in out,
          out[:800])
    rc, out = run("history", legacy_id, "--entry", "P1-2")
    check("新 B 也可检索", rc == 0 and "P1-2｜新格式 B。" in out, out[:500])

    fake_a = ("<!-- by: codex at: 2026-11-06 21:02 type: review -->\n"
              "审阅依据：代码块边界\nP1-1｜代码块 A。\n\n"
              "```text\n"
              "### 讨论归档 伪标题\n"
              "<!-- compacted: 0000000000000000000000000000000000000000000000000000000000000000 -->\n"
              "```\n\n"
              "A 尾部正文，验收：假标题不得切开 A。")
    fake_body = fake_a + "\n\n" + new_b_block
    fake_batches = discussion_batches(fake_body)
    check("fenced 假批次头不产生假分界", len(fake_batches) == 2, str(len(fake_batches)))
    fake_orig = next(comments(fake_a, source="history"))
    fake_kept = next(comments(fake_batches[0], source="history"))
    check("假标题场景 A 的 body/key 不变",
          fake_kept["key"] == fake_orig["key"] and fake_kept["body"] == fake_orig["body"]
          and "A 尾部正文" in fake_kept["body"] and "P1-2" not in fake_kept["body"],
          fake_kept["body"][:500])

    print("7) repair-layout：仅标题级差异才归档移除；差异内容拒绝")
    repair_id = new_issue("布局修复")
    rc, out = run("revise", repair_id, "--by", "think", "--expect", issue_hash(repair_id),
                  "--body-file", write_fixture("repair_plan.md", """#### 0. 范围

第一段。

##### 0.1 子项

细节一。

```text
## 代码里的标题
### 也是代码
```

#### 1. 验收

验收内容。"""))
    check("布局修复夹具方案写入", rc == 0, out)
    text = issue_text(repair_id)
    plan_h = find_plan_start(text)
    plan_ver = text.index("### 方案 v2", plan_h)
    plan_item = text.index("#### 0.", plan_ver)
    plan_chunk = slice_until_next_h2(text, plan_item)
    stray_lines = []
    fenced = False
    for line in plan_chunk.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith("#### "):
            line = "## " + line[5:]
        elif not fenced and line.startswith("##### "):
            line = "### " + line[6:]
        stray_lines.append(line)
    stray = "\n".join(stray_lines).rstrip() + "\n\n"
    plan_before = text[plan_h:]
    text = text[:plan_h] + stray + text[plan_h:]
    set_issue_text(repair_id, text)
    before = issue_hash(repair_id)
    rc, out = run("repair-layout", repair_id, "--expect", before, "--dry-run", "--by", "think")
    check("repair-layout dry-run 识别仅标题级差异", rc == 0 and '"dry_run": true' in out, out)
    check("repair-layout dry-run 不写", issue_hash(repair_id) == before)
    rc, out = run("repair-layout", repair_id, "--expect", before, "--by", "think")
    check("repair-layout 成功", rc == 0, out)
    after_text = issue_text(repair_id)
    plan_after = after_text[after_text.index("## 方案"):]
    check("方案语义未改", plan_after == plan_before, plan_after[:300])
    check("主文件游离块已移除", "\n## 0. 范围" not in after_text)
    hist = ISSUES / "history" / issue_path(repair_id).name
    check("原始块归档到 history", hist.exists() and "## 已归档布局" in hist.read_text(encoding="utf-8"))
    check("原始块含代码块标题", "## 代码里的标题" in hist.read_text(encoding="utf-8"))
    before = issue_hash(repair_id)
    rc, out = run("repair-layout", repair_id, "--expect", before, "--by", "think")
    check("repair-layout 重复运行幂等", rc == 0 and '"changed": false' in out, out)

    diff_id = new_issue("布局差异")
    rc, out = run("revise", diff_id, "--by", "think", "--expect", issue_hash(diff_id),
                  "--body-file", write_fixture("diff_plan.md", "#### 0. 范围\n\n第一段。\n\n"
                                                              "#### 1. 验收\n\n验收内容。"))
    check("差异夹具方案写入", rc == 0, out)
    text = issue_text(diff_id)
    plan_h = find_plan_start(text)
    plan_ver = text.index("### 方案 v2", plan_h)
    plan_item = text.index("#### 0.", plan_ver)
    stray = slice_until_next_h2(text, plan_item).replace("第一段。", "被改过的第一段。", 1)
    stray = stray.replace("#### ", "## ").replace("##### ", "### ")
    text = text[:plan_h] + stray.rstrip() + "\n\n" + text[plan_h:]
    set_issue_text(diff_id, text)
    before = issue_hash(diff_id)
    rc, out = run("repair-layout", diff_id, "--expect", before, "--by", "think")
    check("内容不同时拒绝并列出差异", rc == 1 and '"diff":' in out and "被改过的第一段" in out, out)
    check("拒绝后正文不变", issue_hash(diff_id) == before)
    hist = ISSUES / "history" / issue_path(diff_id).name
    check("拒绝时未归档", not hist.exists() or "## 已归档布局" not in hist.read_text(encoding="utf-8"))

    print("7b) show --plan / archive --keep 兼容")
    archive_id = new_issue("归档兼容")
    rc, out = run("revise", archive_id, "--by", "think", "--expect", issue_hash(archive_id),
                  "--body-file", write_fixture("archive_plan.md", "#### 1. 方案二\n\n方案二正文。"))
    check("归档夹具 v2 写入", rc == 0, out)
    text = issue_text(archive_id)
    start = text.index("### 方案 v2")
    next_h2 = text.find("\n## ", start)
    if next_h2 < 0:
        next_h2 = len(text)
    extra = text[start:next_h2].strip().replace("### 方案 v2", "### 方案 v3", 1)
    text = text[:next_h2].rstrip() + "\n\n" + extra + "\n" + text[next_h2:]
    set_issue_text(archive_id, text)
    check("夹具里有两版当前方案",
          len(re.findall(r"^### 方案 ", issue_text(archive_id), flags=re.M)) == 2)
    rc, out = run("archive", archive_id, "--keep", "3", "--by", "think")
    check("archive --keep 3 成功", rc == 0, out)
    check("主文件只留 v3",
          len(re.findall(r"^### 方案 ", issue_text(archive_id), flags=re.M)) == 1
          and "### 方案 v3" in issue_text(archive_id))
    hist_text = (ISSUES / "history" / issue_path(archive_id).name).read_text(encoding="utf-8")
    check("archive --keep 把 v2 放进 history", "### 方案 v2" in hist_text)
    rc, out = run("show", archive_id, "--plan", "2")
    check("show --plan 旧版仍可读", rc == 0 and "### 方案 v2" in out, out[:300])
    rc, out = run("show", archive_id, "--plan", "3")
    check("show --plan 当前版可读", rc == 0 and "### 方案 v3" in out, out[:300])
    rc, out = run("show", archive_id, "--plan", "A")
    check("show --plan 模板旧版可读", rc == 0 and "### 方案 A" in out, out[:300])

    print("8) 关闭门槛、强制关闭与重开（旧行为）")
    rc, out = run("decide", "0001", "--body", "按 v2 实施", "--by", "boss", "--done", "自检通过")
    check("decide 成功", rc == 0, out)
    rc, out = run("implement", "0001", "--body", "改了两处", "--by", "work",
                  "--files", "issues/open/x.md", "--decision", "D1")
    check("implement I1 成功", rc == 0, out)
    rc, out = run("verify", "0001", "--by", "reviewer", "--cmd", "python x.py",
                  "--result", "fail", "--impl", "I1")
    check("对 I1 的验收成功", rc == 0, out)
    rc, out = run("close", "0001", "--reason", "done", "--by", "boss")
    check("未达标不能按完成关闭", rc != 0, out)
    rc, out = run("close", "0001", "--reason", "done", "--by", "boss", "--force")
    check("--force 缺 --note 拒绝", rc != 0, out)
    rc, out = run("close", "0001", "--reason", "done", "--by", "boss", "--force", "--note", "自检用")
    check("带说明强制关闭成功", rc == 0, out)
    check("关闭后文件在 closed/", issue_path("0001").parent.name == "closed")
    rc, out = run("comment", "0001", "--body", "关闭后补一句说明", "--by", "think")
    check("关闭后仍可评论", rc == 0, out)
    rc, out = run("summary", "0001", "--expect", issue_hash("0001"), "--by", "think",
                  "--body-file", write_fixture("closed_summary.md", "关闭后刷新的摘要。"))
    check("关闭后仍可刷新摘要", rc == 0, out)
    check("刷新摘要不改状态", "状态：closed" in issue_text("0001")[:400])
    rc, out = run("decide", "0001", "--body", "再定一次", "--by", "boss")
    check("关闭后 decide 拒绝", rc != 0 and "已关闭" in out, out)
    rc, out = run("reopen", "0001", "--by", "boss", "--note", "还要改")
    check("reopen 成功", rc == 0 and issue_path("0001").parent.name == "open", out)
    check("重开后状态为 implemented", "implemented" in issue_text("0001")[:500])

    extra_scenarios()
    print(f"\n通过 {passed}，失败 {failed}")
    return 0 if failed == 0 else 1



def extra_scenarios():
    print("9) P2 回执、历史兼容与归档读回失败")
    ident = new_issue("回执和历史")
    author = ("--by", "tester")
    _, summary, _ = run_json("summary", ident, "--expect", issue_hash(ident), "--body", "摘要正文", *author)
    check("摘要回执含绑定方案、字数与游标",
          summary["bound_plan"] == "方案 A" and summary["chars"] == 4 and len(summary["cursor"]) == 12)
    _, revised, _ = run_json("revise", ident, "--body", "#### 范围\n新方案", *author)
    _, stale, _ = run_json("review-context", ident)
    check("修订可省略 expect，摘要原因指明方案和记录",
          revised["version"] == "v2" and len(stale["summary_reasons"]) == 2
          and all(reason in stale["text"] for reason in stale["summary_reasons"]))

    _, decided, _ = run_json("decide", ident, "--body", "决定记录引用甲", "--scope", "样例", "--done", "验收通过", *author)
    raw = issue_text(ident)
    set_issue_text(ident, raw.replace("### D1", "### D3").replace("状态：decided", "状态：discussed"))
    rc, _ = run("implement", ident, "--decision", "D3", "--files", "sample.md", *author)
    check("有 D 但原状态低于 decided 时拒绝实施", rc == 1 and "### I" not in issue_text(ident))
    _, decided_again, _ = run_json("decide", ident, "--body", "第二条决定", *author)
    _, impl, _ = run_json("implement", ident, "--decision", "D4", "--files", "sample.md", *author)
    set_issue_text(ident, issue_text(ident).replace("### I1", "### I3"))
    _, impl_again, _ = run_json("implement", ident, "--decision", "D4", "--files", "sample.md", *author)
    _, verified, _ = run_json("verify", ident, "--impl", "I4", "--cmd", "test", "--result", "pass", "--issues", "验收记录引用甲", *author)
    _, current, _ = run_json("show", ident, "--current")
    check("D/I 按记录区最大编号推进及当前 D/I 回执",
          decided["decision"] == "D1" and decided_again["decision"] == current["current_decision"] == "D4"
          and impl["impl"] == "I1" and impl_again["impl"] == current["latest_impl"] == "I4"
          and current["chars"] == len(current["text"]) and "### D3" not in current["text"])
    check("验收明确返回绑定 I 和结果", verified["impl"] == "I4" and verified["result"] == "pass")
    _, closed, _ = run_json("close", ident, "--note", "关闭记录引用甲", *author)
    _, already, _ = run_json("close", ident, *author)
    _, history, _ = run_json("history", ident, "--entry", "引用甲")
    _, absent, _ = run_json("history", ident, "--entry", "找不到的词")
    check("广义引用跨 D/验收/关闭，匹配字段和无命中响应",
          history["entry"] == "引用甲" and history["chars"] == len(history["text"])
          and all(f"{name}记录引用甲" in history["text"] for name in ("决定", "验收", "关闭"))
          and "正文里没有出现" in absent["text"])
    _, reopened, _ = run_json("reopen", ident, *author)
    check("关闭与重开回执指向实际路径", already["already_closed"] and reopened["status"] == "implemented"
          and closed["path"].startswith("issues/closed/") and reopened["path"].startswith("issues/open/")
          and not (PROJ / closed["path"]).exists() and (PROJ / reopened["path"]).exists())

    legacy = new_issue("无决定的历史议题")
    set_issue_text(legacy, issue_text(legacy) + "\n## 实施记录\n\n### I1\n旧实施\n"
                   "\n## 验收记录\n\n### 验收 2026-11-06 21:00\n- 验收对象：I1\n- 结果：通过\n")
    rc, done, _ = run_json("close", legacy, *author)
    check("历史无 D 时可依据通过验收的 I 按 done 关闭", rc == 0 and done["status"] == "closed")
    before = issue_hash(ident)
    rc, _ = run("comment", ident, "--by", "unknown", "--body", "不写入")
    check("字面 unknown 拒绝且原文不改", rc != 0 and issue_hash(ident) == before)
    _, commented, _ = run_json("comment", ident, "--fields", '{"type":"review","by":"old","basis":"兼容"}',
                               *author, "--body", "P9-1｜：  标题   " + "长" * 68)
    _, row, _ = run_json("review-state", ident, "--entry", "P9-1", "--state", "已解决", "--basis", "结论", *author)
    check("旧 JSON 与直接参数合并，直接参数优先", "by: tester" in issue_text(ident)
          and "| P9-1 | 标题 长" in issue_text(ident) and "长… |" in issue_text(ident))
    check("意见状态回执", (row["entry"], row["state"], row["basis"]) == ("P9-1", "已解决", "结论"))
    rc, _, _ = run_json("compact", ident, "--expect", commented["hash"], "--dry-run", *author)
    check("过期指纹无法预演 compact", rc == 1)
    history_readback(ident, author)
    scoped_cli()


def history_readback(ident, author):
    expect = issue_hash(ident)
    main = issue_path(ident)
    store = WorkspaceIssues(PROJ)
    history = store.path("history", main.name)
    original, history_before = main.read_bytes(), history.read_bytes()
    _, preview, _ = run_json("compact", ident, "--expect", expect, "--dry-run", *author)
    check("整理预演有完整回执且不写", preview["target"] == history.relative_to(PROJ).as_posix()
          and preview["comments"] == preview["entries"] == 1 and preview["dry_run"] and not preview["already_archived"]
          and main.read_bytes() == original and history.read_bytes() == history_before)

    def corrupt_history(path, body):
        atomic_text(path, body + "丢失校验" if path == history else body)

    def corrupt_after_main(path, body):
        atomic_text(path, body)
        if path == main and "compacted-to:" in body:
            atomic_text(history, history.read_text(encoding="utf-8") + "收尾损坏")

    for corrupt, message in ((corrupt_history, "读回不一致"), (corrupt_after_main, "归档校验失败")):
        try:
            with patch("workspace_issues.atomic_text", side_effect=corrupt):
                store.workflow("compact", ident, {"by": "tester", "expect": expect})
        except WorkspaceError as error:
            check(f"{message}时保留主文件", message in str(error) and main.read_bytes() == original)
        else:
            check(f"{message}时应拒绝", False)
        history.write_bytes(history_before)
    _, archived, _ = run_json("compact", ident, "--expect", expect, *author)
    backups = sorted((PROJ / "temp" / "issue-backups" / ident).iterdir())
    check("同指纹重试留下独立时间戳备份及定位",
          len(backups) == 3 and all(re.search(r"compacted-\d{8}-\d{6}-\d{6}-", path.name) for path in backups)
          and len(archived["backups"]) == 2 and all((PROJ / path).is_file() for path in archived["backups"])
          and archived["history"] == history.relative_to(PROJ).as_posix())


def scoped_cli():
    workspace = PROJ / "工作区"
    project = workspace / "项目" / "分类" / "同名"
    project.mkdir(parents=True)
    front = [sys.executable, "-B", str(TOOL), "--workspace", str(workspace)]
    for root, selector in ((workspace, []), (project, ["-p", "同名"])):
        (root / "证据.txt").write_text(root.name, encoding="utf-8")
        rc, built, _ = invoke([*front, *selector, "issue-create", "--title", "新议题", "--author", "tester", "--body", "正文"])
        assert rc == 0
        rc, _, _ = invoke([*front, "issue-workflow", "comment", built["result"]["id"], *selector,
                           "--type", "review", "--files", "证据.txt", "--by", "tester", "--body", "P1-1 证据"])
        assert rc == 0
        rc, read, _ = invoke([*front, *selector, "issue-workflow", "review-context", "1", "--entry", "P1-1"])
        check(f"{root.name} 相对证据按各自根计算",
              rc == 0 and f"证据.txt:{digest(root.name, 8)}" in read["result"]["text"])
    (workspace / "项目" / "同名").mkdir()
    rc, err, _ = invoke([*front, "issue-list", "-p", "同名"])
    check("CLI 项目名称歧义拒绝", rc == 1 and "歧义" in err["error"]["message"])
    rc, listing, _ = invoke([*front, "-p", "同名", "issue-list", "-p", "分类/同名"])
    check("CLI 支持项目相对路径且后置选择优先", rc == 0 and listing["result"]["total"] == 1)
    rc, projects, _ = invoke([*front, "issue-projects", "-p", "同名"])
    check("跨项目列表不受选择限制", rc == 0 and projects["result"]["items"] == [
        {"project": "同名", "open": 1, "total": 1, "selector": "项目/分类/同名"},
        {"project": "_工作区", "open": 1, "total": 1, "selector": "_工作区"}])
    loose = workspace / "issues" / "_工作区" / "open" / "非标准文件名.md"
    loose.write_text("# 0020 无编号文件名\n\n- 状态：open\n", encoding="utf-8")
    rc, loose_view, _ = invoke([*front, "issue-workflow", "show", "非标准"])
    check("任意 Markdown 文件仍可按标题 ID 和文件名前缀读取",
          rc == 0 and loose_view["result"]["id"] == "0020")


if __name__ == "__main__":
    with managed_temp_dir("verify_issue_workflow") as PROJ:
        ISSUES = PROJ / "issues"
        FIXTURES = PROJ / "_fixtures"
        result = main()
        if result:
            raise AssertionError("议题工作流自检存在失败")
    sys.exit(result)
