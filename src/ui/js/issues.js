import { apiRequest } from "./api.js";
import { getRememberedOwner, rememberOwner, state } from "./state.js";
import { makeUuid, renderSafeMarkdown, showToast } from "./utils.js";

const el = (id) => document.getElementById(id);
const hidden = (id, hide) => el(id).classList.toggle("hidden", hide);
const PAGE_SIZE = 20;
const STATUS_INFO = {
  open: ["开启", "info"],
  discussed: ["讨论中", "purple"],
  decided: ["已决定", "warn"],
  implemented: ["已实施", "teal"],
  closed: ["已关闭", "neutral"],
};
const ACTION_GROUPS = [
  ["查看", ["review-context", "show", "history", "hash"]],
  ["讨论", ["comment", "summary", "revise", "review-state"]],
  ["推进", ["decide", "implement", "verify", "close", "reopen"]],
  ["维护", ["archive", "compact", "repair-layout"]],
];
const READ_ONLY_WHEN_CLOSED = ["review-context", "show", "history", "hash", "comment", "summary", "reopen"];

function statusPill(value) {
  const [label, tone] = STATUS_INFO[value] ?? [value, "neutral"];
  const pill = document.createElement("span");
  pill.className = `mini-pill ${tone}`;
  pill.textContent = label;
  return pill;
}

function node(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined) item.textContent = text;
  return item;
}

function field(labelText, control, { required = false, wide = false } = {}) {
  const label = node("label", `form-field${wide ? " issue-wide" : ""}`);
  const caption = node("span", "field-label", labelText);
  if (!required) caption.append(node("span", "label-optional", "可选"));
  label.append(caption, control);
  return label;
}

function checkField(labelText, input) {
  const label = node("label", "checkbox-row");
  label.append(input, node("span", "", labelText));
  return label;
}
let selected = "";
let detail;
let workflow = {};
let offset = 0;
let nextOffset = null;
let reviewPage = 1;
let reviewPages = 1;
let listRequest = 0;
let detailRequest = 0;
let pending = false;

function status(message = "", tone = "amber") {
  const banner = el("issueStatus");
  el("issueStatusText").textContent = message;
  banner.className = `banner banner-${tone}${message ? "" : " hidden"}`;
}

function notify(message) {
  status();
  showToast(message, "ok");
}

function showDetail(show) {
  hidden("issueDetail", !show);
  hidden("issueEmpty", show);
}

function query(route, fields = {}) {
  const params = new URLSearchParams({ ws: state.wsRoot, ...fields });
  return apiRequest(`/api/ws/issues/${route}?${params}`);
}

function post(route, fields = {}) {
  return apiRequest(`/api/ws/issues/${route}`, { method: "POST", body: { ws: state.wsRoot, ...fields } });
}

export function resetIssues() {
  selected = "";
  detail = null;
  offset = 0;
  reviewPage = 1;
  reviewPages = 1;
  listRequest += 1;
  detailRequest += 1;
  el("issueIncludeClosed").checked = false;
  el("issueList").replaceChildren();
  el("issueCreateForm").reset();
  hidden("issueCreateForm", true);
  showDetail(false);
  hidden("issueImport", true);
  hidden("issuePager", true);
  el("issueCount").textContent = "0";
  status();
}

export async function loadIssues() {
  const request = ++listRequest;
  try {
    const closed = el("issueIncludeClosed").checked ? "1" : "0";
    const data = await query("list", { offset, closed });
    if (request !== listRequest) return;
    if (!data.items.length && offset > 0) {
      offset = 0;
      return loadIssues();
    }
    workflow = data.workflow;
    nextOffset = data.next_offset;
    hidden("issueImport", !data.legacy_count);
    el("issueImport").textContent = `导入旧议题（${data.legacy_count}）`;
    el("issueSource").textContent = state.workspace?.issues_only
      ? "当前目录仅含 issues/，以议题模式打开"
      : "项目 issues/ 中的议题、讨论与决定记录";
    el("issueCount").textContent = String(data.total);
    const limit = data.limit || PAGE_SIZE;
    const pages = Math.max(1, Math.ceil(data.total / limit));
    hidden("issuePager", pages < 2);
    el("issuePageLabel").textContent = `${Math.floor(offset / limit) + 1} / ${pages}`;
    el("issueListPrev").disabled = offset === 0;
    el("issueListNext").disabled = nextOffset === null;
    const list = el("issueList");
    list.replaceChildren();
    if (!data.items.length) {
      const empty = node("div", "empty-block");
      empty.append(node("p", "empty-title", "暂无议题"), node("p", "empty-desc",
        el("issueIncludeClosed").checked ? "项目中还没有议题记录" : "没有进行中的议题，可勾选“包含已关闭”查看历史"));
      list.append(empty);
    }
    for (const row of data.items) {
      const button = node("button", "issue-item");
      button.type = "button";
      button.dataset.id = row.issue_id;
      button.classList.toggle("selected", row.issue_id === selected);
      button.classList.toggle("is-closed", row.status === "closed");
      button.setAttribute("aria-pressed", String(row.issue_id === selected));
      const head = node("span", "issue-item-head");
      head.append(node("span", "issue-item-id", `#${row.issue_id}`), statusPill(row.status));
      const meta = [row.author, `更新于 ${row.updated || row.created_at}`].filter(Boolean).join(" · ");
      button.append(head, node("span", "issue-item-title", row.title), node("span", "issue-item-meta", meta));
      button.addEventListener("click", () => openIssue(row.issue_id));
      list.append(button);
    }
  } catch (error) {
    if (request === listRequest) status(error.message, "amber");
  }
}

async function openIssue(id) {
  const request = ++detailRequest;
  selected = id;
  reviewPage = 1;
  status();
  el("issueList").querySelectorAll("button[data-id]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.id === id));
    button.classList.toggle("selected", button.dataset.id === id);
  });
  try {
    const [record, short] = await Promise.all([
      query("show", { id }), post("workflow", { id, action: "review-context", fields: {} }),
    ]);
    if (request !== detailRequest) return;
    detail = record;
    el("issueNumber").textContent = `#${id}`;
    el("issueStatusPill").replaceWith(Object.assign(statusPill(record.status), { id: "issueStatusPill" }));
    el("issueHeading").textContent = record.title;
    const created = record.author ? `${record.author} 创建于 ${record.created_at}` : `创建于 ${record.created_at}`;
    el("issueMeta").textContent = record.updated && record.updated !== record.created_at
      ? `${created} · 更新于 ${record.updated}` : created;
    const action = el("issueAction");
    action.replaceChildren();
    const allowed = (value) => (record.status === "closed" ? READ_ONLY_WHEN_CLOSED.includes(value) : value !== "reopen");
    const grouped = new Set();
    for (const [groupLabel, values] of ACTION_GROUPS) {
      const group = document.createElement("optgroup");
      group.label = groupLabel;
      for (const value of values) {
        grouped.add(value);
        if (workflow[value] && allowed(value)) group.append(new Option(workflow[value][0], value));
      }
      if (group.children.length) action.append(group);
    }
    for (const [value, [label]] of Object.entries(workflow)) {
      if (!grouped.has(value) && allowed(value)) action.add(new Option(label, value));
    }
    renderFields();
    renderModelLinks(record);
    renderOutput(short, workflow["review-context"]?.[0]);
    showDetail(true);
    hidden("issueWorkflow", false);
  } catch (error) {
    if (request === detailRequest) status(error.message, "amber");
  }
}

const MARKER_TYPES = { note: "说明", review: "审阅", repro: "复现", question: "问题" };

// 议题 Markdown 用 HTML 注释记录署名等元数据；展示时改为一行弱化的说明
function readableMarkers(text) {
  return String(text).replace(/^[ \t]*<!--([\s\S]*?)-->[ \t]*$/gm, (_, inner) => {
    const fields = Object.fromEntries([...inner.matchAll(/([a-z][\w-]*):\s*(.*?)(?=\s+[a-z][\w-]*:|\s*$)/gi)].map((m) => [m[1], m[2]]));
    if (!fields.by) return "";
    const parts = [fields.by, fields.at, MARKER_TYPES[fields.type] ?? fields.type].filter(Boolean);
    return `*— ${parts.join(" · ")}*`;
  });
}

function renderOutput(result, title, { plain = false } = {}) {
  const text = result.text ?? result.message ?? "";
  const output = el("issueText");
  output.classList.toggle("is-plain", plain);
  if (plain) output.textContent = text;
  else output.innerHTML = renderSafeMarkdown(readableMarkers(text));
  if (title) el("issueOutputTitle").textContent = title;
  reviewPage = result.page ?? 1;
  reviewPages = result.total_pages ?? 1;
  hidden("issueReviewPages", reviewPages < 2);
  el("issueReviewLabel").textContent = `${reviewPage} / ${reviewPages}`;
  el("issueReviewPrev").disabled = reviewPage <= 1;
  el("issueReviewNext").disabled = reviewPage >= reviewPages;
  if (result.hash && detail) detail.hash = result.hash;
}

function renderFields() {
  const select = el("issueAction");
  const area = el("issueActionFields");
  area.replaceChildren();
  hidden("issueReviewPages", true);
  const [, fields] = workflow[select.value];
  const names = { type: "评论类型", state: "意见状态", result: "验收结果", reason: "关闭原因",
    full: "完整复审上下文", all: "包含已解决和否决意见", current: "只看当前内容", append: "保留正文中的旧版",
    force: "强制关闭（需填写说明）", "dry-run": "预演" };
  const choices = { note: "说明", review: "审阅", repro: "复现", question: "问题", pass: "通过", fail: "未通过",
    done: "已完成", abandoned: "放弃", superseded: "被其他议题替代" };
  const flags = [];
  for (const [name, rule] of Object.entries(fields)) {
    const text = names[name] || String(rule).replace(/^\*/, "");
    if (rule === true) {
      const input = document.createElement("input");
      input.type = "checkbox";
      input.name = name;
      input.checked = name === "dry-run";
      flags.push(checkField(text, input));
      continue;
    }
    const kind = Array.isArray(rule) ? "select" : name === "body" ? "textarea" : "input";
    const input = node(kind, kind);
    input.name = name;
    let required = false;
    if (Array.isArray(rule)) {
      required = ["state", "result"].includes(name);
      if (required) input.add(new Option("请选择", ""));
      for (const option of rule) input.add(new Option(choices[option] ?? option, option));
    } else {
      required = rule.startsWith("*");
      if (name === "body") input.rows = 6;
      if (name === "expect") {
        input.value = detail.hash;
        input.classList.add("tabular-nums");
      }
      if (name === "by") input.value = getRememberedOwner();
    }
    input.required = required;
    area.append(field(text, input, { required, wide: name === "body" }));
  }
  if (flags.length) {
    const row = node("div", "form-actions-inline issue-wide");
    row.append(...flags);
    area.append(row);
  }
}

function formData(form) {
  const data = Object.fromEntries(new FormData(form));
  for (const input of form.querySelectorAll("input[type=checkbox][name]")) data[input.name] = input.checked;
  return data;
}

async function mutate(form, task) {
  if (pending) return;
  pending = true;
  const button = form.querySelector?.("button[type=submit], button:not([type])") ?? form;
  const root = state.wsRoot;
  button.disabled = true;
  status();
  try {
    await task(() => root === state.wsRoot);
  } catch (error) {
    if (root === state.wsRoot) status(error.message);
  } finally {
    pending = false;
    if (button.id === "issueReviewPrev") button.disabled = reviewPage <= 1;
    else if (button.id === "issueReviewNext") button.disabled = reviewPage >= reviewPages;
    else button.disabled = false;
  }
}

function renderModelLinks(record) {
  const area = el("issueModelLinks");
  area.replaceChildren();
  if (state.workspace.issues_only) return;
  const panel = node("details", "tech-details");
  const heading = node("summary");
  const summaryText = node("span", "", "模型版本引用 ");
  summaryText.append(node("span", "count-pill tabular-nums", String(record.references.total)));
  heading.append(summaryText);
  const body = node("div", "tech-panel");
  panel.append(heading, body);
  if (!record.references.total) body.append(node("p", "issue-ref-note", "尚未绑定模型版本，可在下方选择模型的两个版本进行绑定。"));
  if (record.references.total > record.references.items.length) {
    body.append(node("p", "issue-ref-note", "这里只列出前 20 条，其他引用可按编号输入。"));
  }
  for (const ref of record.references.items) {
    const row = node("div", "issue-ref-row");
    row.append(node("span", "mini-pill neutral", ref.reference_id), node("span", "tech-val", `${ref.old_version} → ${ref.new_version}`));
    if (ref.container) row.append(node("span", "text-muted", ref.container));
    body.append(row);
  }
  const form = node("form", "issue-model-form");
  const mode = node("select", "select");
  mode.add(new Option("比较引用", "diff"));
  mode.add(new Option("写模型审阅", "review"));
  if (record.status !== "closed") mode.add(new Option("绑定两个模型版本", "reference"));
  const bar = node("div", "issue-action-bar");
  const modeLabel = field("模型操作", mode, { required: true });
  modeLabel.classList.add("issue-action-select");
  const fields = node("div", "issue-field-grid");
  const button = node("button", "btn btn-secondary btn-sm", "执行");
  button.type = "submit";
  bar.append(modeLabel, button);
  const actions = { diff: [["reference", "引用编号（默认最新）"], ["layer", "图层（可选）"]],
    review: [["reference", "引用编号（默认最新）"], ["author", "署名", true], ["body", "审阅意见", true]],
    reference: [["model_id", "模型", true], ["old", "旧版本", true], ["new", "新版本", true], ["layer", "图层（可选）"]] };
  const changeMode = async () => {
    fields.replaceChildren();
    const inputs = {};
    for (const [name, labelText, required] of actions[mode.value]) {
      const choice = ["model_id", "old", "new"].includes(name);
      const kind = choice ? "select" : name === "body" ? "textarea" : "input";
      const input = node(kind, kind);
      input.name = name;
      input.required = Boolean(required);
      if (choice) input.add(new Option("请选择", ""));
      if (name === "author") input.value = getRememberedOwner();
      if (name === "body") input.rows = 4;
      fields.append(field(labelText.replace(/（(可选|默认最新)）$/, ""), input,
        { required: Boolean(required), wide: name === "body" || name === "model_id" }));
      if (/默认最新/.test(labelText)) input.placeholder = "默认最新";
      inputs[name] = input;
    }
    if (mode.value !== "reference") return;
    try {
      const addPages = async (params, selectNodes, label, matches = () => true) => {
        let offset = 0;
        do {
          const data = await query("models", { ...params, offset });
          if (!matches() || state.wsRoot !== root || selected !== record.issue_id) return;
          for (const item of data.items) {
            const [value, text] = label(item);
            for (const node of selectNodes) node.add(new Option(text, value));
          }
          offset = data.next_offset;
        } while (offset !== null);
      };
      const root = state.wsRoot;
      const model = inputs.model_id;
      model.addEventListener("change", async () => {
        const id = model.value;
        for (const node of [inputs.old, inputs.new]) node.replaceChildren(new Option("请选择", ""));
        if (!id) return;
        try {
          await addPages({ model_id: id }, [inputs.old, inputs.new], (item) => [item.version_id, item.version_id], () => model.value === id);
        } catch (error) { status(error.message); }
      });
      await addPages({}, [model], (item) => [item.model_id, item.rel_path]);
    } catch (error) { status(error.message); }
  };
  mode.addEventListener("change", changeMode);
  form.append(bar, fields);
  body.append(form);
  let reviewRequest;
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    mutate(form, async (current) => {
      const values = { id: record.issue_id, ...formData(form) };
      const operation = mode.value;
      if (operation === "review") {
        const content = JSON.stringify(values);
        if (reviewRequest?.content !== content) reviewRequest = { content, id: makeUuid() };
        values.request_id = reviewRequest.id;
      }
      const result = await post(operation, values);
      if (operation === "review") reviewRequest = null;
      if (!current() || selected !== record.issue_id) return;
      if (values.author) rememberOwner(values.author);
      if (operation === "diff") {
        if (result.status === "needs_reference") renderOutput({ text: "请先绑定模型版本及图层。" }, "模型比较");
        else renderOutput({ text: JSON.stringify(result, null, 2) }, "模型比较", { plain: true });
      } else {
        await openIssue(record.issue_id);
        await loadIssues();
        notify(operation === "review" ? "已保存模型审阅" : `已绑定引用 ${result.reference_id}`);
      }
    });
  });
  area.append(panel);
  changeMode();
}

export function bindIssueEvents() {
  el("issueRefresh").addEventListener("click", async () => {
    status();
    await loadIssues();
    if (selected) await openIssue(selected);
  });
  el("issueIncludeClosed").addEventListener("change", () => { offset = 0; loadIssues(); });
  el("issueListPrev").addEventListener("click", () => { offset = Math.max(0, offset - PAGE_SIZE); loadIssues(); });
  el("issueListNext").addEventListener("click", () => { if (nextOffset !== null) { offset = nextOffset; loadIssues(); } });
  el("issueStatusClose").addEventListener("click", () => status());
  el("issueNew").addEventListener("click", () => {
    const form = el("issueCreateForm");
    form.classList.toggle("hidden");
    if (!form.classList.contains("hidden")) {
      form.elements.author.value ||= getRememberedOwner();
      form.elements.title.focus();
    }
  });
  const create = el("issueCreateForm");
  const closeCreate = () => { create.reset(); hidden("issueCreateForm", true); };
  el("issueCreateCancel").addEventListener("click", closeCreate);
  create.querySelector("[data-issue-cancel]").addEventListener("click", closeCreate);
  create.addEventListener("submit", (event) => {
    event.preventDefault();
    mutate(create, async (current) => {
      const values = formData(create);
      const record = await post("create", values);
      if (!current()) return;
      rememberOwner(values.author);
      create.reset();
      hidden("issueCreateForm", true);
      await loadIssues();
      await openIssue(record.issue_id);
      notify(`已创建议题 #${record.issue_id}`);
    });
  });
  el("issueImport").addEventListener("click", () => mutate(el("issueImport"), async (current) => {
    const result = await post("import");
    if (!current()) return;
    await loadIssues();
    status(`导入完成 · ${Object.entries(result.mapping).map(([old, id]) => `#${old} → #${id}`).join("，")}`, "ok");
  }));
  el("issueAction").addEventListener("change", renderFields);
  const actionForm = el("issueActionForm");
  actionForm.addEventListener("submit", (event) => {
    event.preventDefault();
    mutate(actionForm, async (current) => {
      const action = el("issueAction").value;
      const id = selected;
      const fields = formData(actionForm);
      const result = await post("workflow", { id, action, fields });
      if (!current() || id !== selected) return;
      if (fields.by) rememberOwner(fields.by);
      const label = workflow[action]?.[0];
      if (result.text !== undefined) {
        renderOutput(result, label, { plain: action === "hash" });
        el("issueOutput").scrollIntoView({ behavior: "smooth", block: "nearest" });
      } else if (fields["dry-run"]) status(`预演 · ${result.message}`, "info");
      else {
        await loadIssues();
        await openIssue(id);
        notify(result.message || `${label}已完成`);
      }
    });
  });
  const page = (delta) => mutate(el(delta < 0 ? "issueReviewPrev" : "issueReviewNext"), async (current) => {
    const id = selected;
    const fields = { ...formData(actionForm), page: String(reviewPage + delta) };
    const data = await post("workflow", { id, action: "review-context", fields });
    if (current() && selected === id) renderOutput(data, workflow["review-context"]?.[0]);
  });
  el("issueReviewPrev").addEventListener("click", () => page(-1));
  el("issueReviewNext").addEventListener("click", () => page(1));
}
