import { apiRequest, setButtonBusy } from "./api.js";
import { openFileDetail } from "./file-detail.js";
import { renderCheckoutScope } from "./model-checkout.js";
import { renderModelDetail } from "./model-detail.js";
import { renderScriptDetail } from "./script-detail.js";
import { ZONE_META, dom, state } from "./state.js";
import {
  baseName, escapeHtml, fileExt, formatBytes, formatFullTime, formatRelativeTime, parentRelPath,
  rawFileUrl, renderPreviewImgInto, renderSafeMarkdown, showToast,
} from "./utils.js";
import { renderTopbarNavigation } from "./workspace.js";

  // ==================== Level 1：GitHub 风格目录浏览 ====================
  function showFilesLevel(level) {
    state.filesLevel = level;
    dom.filesDirectoryView.classList.toggle("hidden", level !== "directory");
    dom.filesDetailView.classList.toggle("hidden", level !== "detail");
  }

  async function loadDirectory(relPath, { silent = false } = {}) {
    if (!state.wsRoot) return;
    const seq = ++state.dirLoadSeq;
    const targetPath = String(relPath || "").replace(/^\/+|\/+$/g, "");
    state.dirPath = targetPath;
    showFilesLevel("directory");

    try {
      const url = `/api/ws/tree?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(targetPath)}`;
      const res = await apiRequest(url);
      if (seq !== state.dirLoadSeq) return;

      if (res.workspace) {
        state.workspace = res.workspace;
        if (Array.isArray(res.workspace.milestones)) {
          state.milestones = res.workspace.milestones;
        }
      }
      state.dirTree = res;
      state.dirPath = res.path || "";
      state.dirChildrenCache.clear();
      renderTopbarNavigation();
      renderDirectoryView();
      autoExpandPreviewFolders(res, seq);
    } catch (err) {
      if (seq !== state.dirLoadSeq) return;
      if (!silent) showToast(err.message, "error");
    }
  }

  async function fetchFolderChildren(relPath, expectedSeq) {
    if (!state.wsRoot || !relPath) return null;
    const existing = state.dirChildrenCache.get(relPath);
    if (existing && !existing.loading) return existing;
    state.dirChildrenCache.set(relPath, { entries: [], zone: "other", loading: true });
    try {
      const url = `/api/ws/tree?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(relPath)}`;
      const res = await apiRequest(url);
      if (expectedSeq != null && expectedSeq !== state.dirLoadSeq) return null;
      const item = {
        entries: Array.isArray(res.entries) ? res.entries : [],
        zone: res.zone || "other",
        loading: false,
      };
      state.dirChildrenCache.set(relPath, item);
      return item;
    } catch {
      if (expectedSeq != null && expectedSeq !== state.dirLoadSeq) return null;
      const item = { entries: [], zone: "other", loading: false, error: true };
      state.dirChildrenCache.set(relPath, item);
      return item;
    }
  }

  function isDefaultExpandFolder(entry, parentPath) {
    if (!entry || entry.kind !== "folder") return false;
    if (state.dirCollapsedManual.has(entry.rel_path)) return false;
    // 阶段归档目录默认收起，避免占满根目录；用户可手动点箭头展开
    if (entry.zone === "milestone" || entry.milestone_info) return false;
    if (parentPath === "") {
      return (
        entry.zone === "models" ||
        entry.zone === "scripts" ||
        entry.zone === "images" ||
        entry.zone === "texts"
      );
    }
    return true;
  }

  async function autoExpandPreviewFolders(tree, seq) {
    if (!tree || state.dirViewMode !== "list") return;
    const entries = Array.isArray(tree.entries) ? tree.entries : [];
    const maxAuto = tree.path === "" ? 12 : 8;
    let expandedCount = 0;

    // 1. 收集当前层需要展开的目录（含默认展开 + 用户之前手动展开过的目录）
    const queue = [];
    entries.forEach((entry) => {
      if (entry.kind !== "folder") return;
      const shouldExpand =
        state.dirExpanded.has(entry.rel_path) ||
        (expandedCount < maxAuto && isDefaultExpandFolder(entry, tree.path || ""));
      if (shouldExpand) {
        state.dirExpanded.add(entry.rel_path);
        expandedCount += 1;
        queue.push({ entry, depth: 1 });
      }
    });

    if (queue.length === 0) return;

    // 先重绘一次显示展开箭头
    if (seq === state.dirLoadSeq && state.filesLevel === "directory" && state.dirViewMode === "list") {
      renderDirectoryTable(state.dirTree, state.dirTree.entries || []);
    }

    // 2. 逐层加载子目录内容（根目录最多自动展开 2 层，便于直接看到如 模型/单体/xxx.3dm）
    const maxAutoDepth = tree.path === "" ? 2 : 1;
    while (queue.length > 0) {
      if (seq !== state.dirLoadSeq) return;
      const current = queue.shift();
      const childData = await fetchFolderChildren(current.entry.rel_path, seq);
      if (seq !== state.dirLoadSeq || !childData) return;

      childData.entries.forEach((sub) => {
        if (sub.kind !== "folder") return;
        const alreadyExpanded = state.dirExpanded.has(sub.rel_path);
        const canAutoSub =
          current.depth < maxAutoDepth &&
          expandedCount < maxAuto &&
          !state.dirCollapsedManual.has(sub.rel_path) &&
          sub.zone !== "milestone" &&
          !sub.milestone_info;
        if (alreadyExpanded || canAutoSub) {
          state.dirExpanded.add(sub.rel_path);
          expandedCount += 1;
          if (current.depth < 4) {
            queue.push({ entry: sub, depth: current.depth + 1 });
          }
        }
      });

      if (state.filesLevel === "directory" && state.dirViewMode === "list" && state.dirTree) {
        renderDirectoryTable(state.dirTree, state.dirTree.entries || []);
      }
    }
  }

  async function toggleFolderExpand(entry) {
    if (!entry || entry.kind !== "folder") return;
    const relPath = entry.rel_path;
    if (state.dirExpanded.has(relPath)) {
      state.dirExpanded.delete(relPath);
      state.dirCollapsedManual.add(relPath);
      if (state.dirTree) renderDirectoryTable(state.dirTree, state.dirTree.entries || []);
      return;
    }
    state.dirCollapsedManual.delete(relPath);
    state.dirExpanded.add(relPath);
    if (state.dirTree) renderDirectoryTable(state.dirTree, state.dirTree.entries || []);
    if (!state.dirChildrenCache.has(relPath)) {
      const seq = state.dirLoadSeq;
      await fetchFolderChildren(relPath, seq);
      if (seq === state.dirLoadSeq && state.dirTree && state.dirViewMode === "list") {
        renderDirectoryTable(state.dirTree, state.dirTree.entries || []);
      }
    }
  }

  function hasAnyExpandedFolderInCurrentDir(entries) {
    return (entries || []).some((e) => e.kind === "folder" && state.dirExpanded.has(e.rel_path));
  }

  async function toggleExpandAllCurrentDir() {
    if (!state.dirTree) return;
    const entries = Array.isArray(state.dirTree.entries) ? state.dirTree.entries : [];
    const folders = entries.filter((e) => e.kind === "folder");
    if (folders.length === 0) return;

    if (hasAnyExpandedFolderInCurrentDir(entries)) {
      folders.forEach((f) => {
        state.dirExpanded.delete(f.rel_path);
        state.dirCollapsedManual.add(f.rel_path);
      });
      renderDirectoryView();
    } else {
      const seq = state.dirLoadSeq;
      folders.forEach((f) => {
        state.dirCollapsedManual.delete(f.rel_path);
        state.dirExpanded.add(f.rel_path);
      });
      renderDirectoryView();
      for (const f of folders) {
        if (seq !== state.dirLoadSeq) return;
        await fetchFolderChildren(f.rel_path, seq);
        if (seq === state.dirLoadSeq && state.dirTree && state.dirViewMode === "list") {
          renderDirectoryTable(state.dirTree, state.dirTree.entries || []);
        }
      }
    }
  }

  function renderBreadcrumbs(container, crumbs, { lastClickable = false, onClickPath }) {
    container.innerHTML = "";
    (crumbs || []).forEach((crumb, idx) => {
      if (idx > 0) {
        const sep = document.createElement("span");
        sep.className = "crumb-slash";
        sep.textContent = "/";
        container.appendChild(sep);
      }
      const isLast = idx === crumbs.length - 1;
      if (isLast && !lastClickable) {
        const span = document.createElement("span");
        span.className = "crumb-current";
        span.textContent = crumb.label;
        container.appendChild(span);
      } else {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "crumb-btn";
        btn.textContent = crumb.label;
        btn.addEventListener("click", () => onClickPath(crumb.path));
        container.appendChild(btn);
      }
    });
  }

  function buildDirBreadcrumbs(tree) {
    if (Array.isArray(tree.breadcrumbs) && tree.breadcrumbs.length > 0) {
      return tree.breadcrumbs;
    }
    const rootName = (state.workspace && state.workspace.name) || baseName(state.wsRoot) || "项目";
    const crumbs = [{ label: rootName, path: "" }];
    const parts = String(tree.path || "").split("/").filter(Boolean);
    let acc = "";
    parts.forEach((p) => {
      acc = acc ? `${acc}/${p}` : p;
      crumbs.push({ label: p, path: acc });
    });
    return crumbs;
  }

  function entryIconInfo(entry) {
    if (entry.kind === "folder") {
      if (entry.zone === "milestone" || entry.milestone_info) {
        return { icon: "#icon-archive", cls: "entry-icon-milestone" };
      }
      return { icon: "#icon-folder", cls: "entry-icon-folder" };
    }
    if (entry.kind === "model") return { icon: "#icon-cube", cls: "entry-icon-model" };
    if (entry.kind === "script") return { icon: "#icon-script", cls: "entry-icon-script" };
    if (entry.kind === "image") return { icon: "#icon-image", cls: "entry-icon-image" };
    if (entry.kind === "text") return { icon: "#icon-file-text", cls: "entry-icon-text" };
    return { icon: "#icon-file", cls: "entry-icon-file" };
  }

  function isStandardRootZoneFolder(entry, treeZone) {
    if (treeZone !== "root" || entry.kind !== "folder") return false;
    const zones = (state.workspace && state.workspace.zones) || {
      models: "模型",
      scripts: "脚本",
      images: "图片",
      texts: "文本",
    };
    const zoneNames = new Set(Object.values(zones));
    return zoneNames.has(entry.name);
  }

  function entryInlineNameBadge(entry, treeZone) {
    if (entry.kind === "folder") {
      if (entry.zone === "milestone" || entry.milestone_info) {
        return '<span class="mini-pill purple">阶段归档</span>';
      }
      if (isStandardRootZoneFolder(entry, treeZone)) {
        const pillCls = entry.zone === "scripts" ? "teal" : "info";
        return `<span class="mini-pill ${pillCls}">工作分区</span>`;
      }
      return "";
    }
    if (entry.kind === "model") {
      const mi = entry.model_info || {};
      if (!mi.trackable && !mi.in_milestone) {
        return '<span class="mini-pill neutral">未在模型分区</span>';
      }
    }
    if (entry.kind === "script") {
      const si = entry.script_info || {};
      if (!si.trackable && !si.in_milestone) {
        return '<span class="mini-pill neutral">未在脚本分区</span>';
      }
    }
    return "";
  }

  function entryMetaHtml(entry) {
    if (entry.kind === "folder") {
      const ms = entry.milestone_info;
      if (ms) {
        const note = ms.note ? `${escapeHtml(ms.note)} · ` : "";
        const mc = ms.model_count != null ? `含 ${ms.model_count} 个模型` : "";
        const sc = ms.script_count > 0 ? `${ms.script_count} 个脚本` : "";
        const fc = ms.file_count != null ? `${ms.file_count} 个文件` : "";
        const stats = [mc, sc, fc].filter(Boolean).join(" / ");
        return `<span class="entry-meta-msg">${note}${escapeHtml(stats || "阶段归档快照")}</span>`;
      }
      if (entry.zone === "models" && entry.rel_path === "模型") {
        return '<span class="entry-meta-msg text-muted">存放 .3dm 设计模型（自动识别版本追踪）</span>';
      }
      if (entry.zone === "scripts" && entry.rel_path === "脚本") {
        return '<span class="entry-meta-msg text-muted">存放 Grasshopper .gh / .ghx 参数化脚本（离线版本管理与参数恢复）</span>';
      }
      if (entry.zone === "images" && entry.rel_path === "图片") {
        return '<span class="entry-meta-msg text-muted">存放渲染图、分析图与参考图片</span>';
      }
      if (entry.zone === "texts" && entry.rel_path === "文本") {
        return '<span class="entry-meta-msg text-muted">存放设计说明、汇报文本与笔记</span>';
      }
      return '<span class="entry-meta-msg text-muted">文件夹</span>';
    }

    if (entry.kind === "model") {
      const mi = entry.model_info || {};
      if (mi.status_error) return "";
      if (mi.tracked) {
        return `
          <span class="ver-badge ver-badge-sm">${escapeHtml(mi.head || "v1")}</span>
          <span class="entry-meta-msg" title="${escapeHtml(mi.head_message || "")}">${escapeHtml(mi.head_message || "已提交版本")}</span>
        `;
      }
      if (mi.in_milestone) {
        const ver = mi.archived_version_id || mi.head;
        const verHtml = ver ? `<span class="ver-badge ver-badge-sm">${escapeHtml(ver)}</span>` : "";
        return `${verHtml}<span class="entry-meta-msg text-muted">阶段归档只读模型</span>`;
      }
      if (mi.trackable) {
        return '<span class="entry-meta-msg text-muted">未纳入版本管理</span>';
      }
      return '<span class="entry-meta-msg text-muted">Rhino 3D 模型</span>';
    }

    if (entry.kind === "script") {
      const si = entry.script_info || {};
      if (si.tracked) {
        const paramHint =
          si.named_param_count > 0
            ? `<span class="entry-param-hint tabular-nums">${escapeHtml(si.named_param_count)} 项命名参数</span>`
            : si.param_count > 0
              ? `<span class="entry-param-hint tabular-nums">${escapeHtml(si.param_count)} 项参数</span>`
              : "";
        return `
          <span class="ver-badge ver-badge-sm">${escapeHtml(si.head || "v1")}</span>
          <span class="entry-meta-msg" title="${escapeHtml(si.head_message || "")}">${escapeHtml(si.head_message || "已提交版本")}</span>
          ${paramHint}
        `;
      }
      if (si.in_milestone) {
        const ver = si.archived_version_id || si.head;
        const verHtml = ver ? `<span class="ver-badge ver-badge-sm">${escapeHtml(ver)}</span>` : "";
        const paramHint =
          si.named_param_count > 0
            ? `<span class="entry-param-hint tabular-nums">${escapeHtml(si.named_param_count)} 项命名参数</span>`
            : "";
        return `${verHtml}<span class="entry-meta-msg text-muted">阶段归档只读脚本</span>${paramHint}`;
      }
      if (si.trackable) {
        return '<span class="entry-meta-msg text-muted">未纳入版本管理</span>';
      }
      return '<span class="entry-meta-msg text-muted">Grasshopper 参数化脚本</span>';
    }

    const ext = fileExt(entry.name);
    if (entry.kind === "image") return `<span class="entry-meta-msg text-muted">图片文件 ${escapeHtml(ext.toUpperCase().replace(".", ""))}</span>`;
    if (entry.kind === "text") {
      return `<span class="entry-meta-msg text-muted">${ext === ".md" ? "Markdown 文档" : `文本文件 ${escapeHtml(ext.toUpperCase().replace(".", ""))}`}</span>`;
    }
    return `<span class="entry-meta-msg text-muted">${ext ? `${escapeHtml(ext.toUpperCase().replace(".", ""))} 文件` : "通用文件"}</span>`;
  }

  function entryStatusPillsHtml(entry) {
    if (entry.kind === "folder") {
      if (entry.zone === "milestone" || entry.milestone_info) {
        return '<span class="mini-pill neutral">只读归档</span>';
      }
      return "";
    }
    if (entry.kind === "script") {
      const si = entry.script_info || {};
      const pills = [];
      if (si.in_milestone) {
        pills.push('<span class="mini-pill neutral">只读归档</span>');
        return pills.join("");
      }
      if (si.tracked) {
        if (si.pending_restore_count > 0) {
          pills.push('<span class="mini-pill warn">待确认恢复</span>');
        }
        if (si.dirty) {
          pills.push('<span class="mini-pill warn">有未提交修改</span>');
        } else {
          pills.push('<span class="mini-pill ok">已同步</span>');
        }
      } else if (Array.isArray(si.rename_candidates) && si.rename_candidates.length > 0) {
        pills.push('<span class="mini-pill purple">疑似改名</span>');
      } else if (si.trackable) {
        pills.push('<span class="mini-pill neutral">未纳管</span>');
      }
      return pills.join("");
    }
    if (entry.kind !== "model") {
      if (entry.zone === "milestone") return '<span class="mini-pill neutral">只读归档</span>';
      return "";
    }

    const mi = entry.model_info || {};
    const pills = [];
    if (mi.status_error) {
      return `<span class="mini-pill warn" title="${escapeHtml(mi.status_error)}">模型状态无法读取</span>`;
    }
    if (mi.in_milestone) {
      pills.push('<span class="mini-pill neutral">只读归档</span>');
      return pills.join("");
    }
    if (mi.tracked) {
      if (mi.recovery_warning) {
        pills.push(`<span class="mini-pill warn" title="${escapeHtml(mi.recovery_warning)}">提交恢复待核对</span>`);
      }
      if (mi.pending_restore_count > 0) {
        pills.push('<span class="mini-pill warn">待确认恢复</span>');
      }
      if (mi.dirty) {
        pills.push('<span class="mini-pill warn">有未提交修改</span>');
      } else if (!mi.recovery_warning) {
        pills.push('<span class="mini-pill ok">已同步</span>');
      }
      const cks = Array.isArray(mi.checkouts) ? mi.checkouts : [];
      cks.forEach((ck) => {
        const who = ck.owner || "协作者";
        pills.push(renderCheckoutScope(ck, `<span>${escapeHtml(who)} 签出</span>`, " entry-checkout-scope"));
      });
    } else if (Array.isArray(mi.rename_candidates) && mi.rename_candidates.length > 0) {
      pills.push('<span class="mini-pill purple">疑似改名</span>');
    } else if (mi.trackable) {
      pills.push('<span class="mini-pill neutral">未纳管</span>');
    }
    return pills.join("");
  }

  function renderDirectoryView() {
    const tree = state.dirTree;
    if (!tree) return;

    const crumbs = buildDirBreadcrumbs(tree);
    renderBreadcrumbs(dom.dirBreadcrumbs, crumbs, {
      lastClickable: false,
      onClickPath: (p) => loadDirectory(p),
    });

    const zInfo = ZONE_META[tree.zone] || ZONE_META.other;
    dom.dirZonePill.textContent = zInfo.label;
    dom.dirZonePill.className = `mini-pill ${zInfo.pill}`;

    // 只读归档目录隐藏新建子文件夹
    dom.openMkdirModalBtn.classList.toggle("hidden", tree.zone === "milestone");

    // 视图切换按钮状态
    dom.dirViewListBtn.classList.toggle("active", state.dirViewMode === "list");
    dom.dirViewGalleryBtn.classList.toggle("active", state.dirViewMode === "gallery");
    dom.dirListCard.classList.toggle("hidden", state.dirViewMode !== "list");
    dom.dirGallerySection.classList.toggle("hidden", state.dirViewMode !== "gallery");

    // 阶段归档目录提示横幅
    if (tree.zone === "milestone" && tree.milestone) {
      const ms = tree.milestone;
      const noteText = ms.note ? ` — ${escapeHtml(ms.note)}` : "";
      dom.dirMilestoneBannerText.innerHTML = `
        <strong>阶段归档「${escapeHtml(ms.name)}」只读快照</strong> · 封存于 ${escapeHtml(formatFullTime(ms.created_at))}${noteText}
      `;
      dom.dirMilestoneBanner.classList.remove("hidden");
    } else {
      dom.dirMilestoneBanner.classList.add("hidden");
    }

    renderDirectoryModelWarnings(tree);

    // 同目录改名检测横幅
    renderDirectoryRenameBanner(tree);

    // 摘要栏
    const entries = Array.isArray(tree.entries) ? tree.entries : [];
    const folderCount = entries.filter((e) => e.kind === "folder").length;
    const fileCount = entries.length - folderCount;
    dom.dirSummaryText.textContent = `共 ${folderCount} 个文件夹 · ${fileCount} 个文件`;

    const quickPills = [];
    if (state.workspace && tree.zone === "root") {
      if (state.workspace.tracked_model_count != null) {
        quickPills.push(`<span class="mini-pill info tabular-nums">受管模型 ${state.workspace.tracked_model_count}</span>`);
      }
      if (state.workspace.tracked_script_count > 0) {
        quickPills.push(`<span class="mini-pill teal tabular-nums">受管脚本 ${state.workspace.tracked_script_count}</span>`);
      }
      const totalDirty = (state.workspace.dirty_model_count || 0) + (state.workspace.dirty_script_count || 0);
      if (totalDirty > 0) {
        quickPills.push(`<span class="mini-pill warn tabular-nums">待提交 ${totalDirty}</span>`);
      }
      if (state.workspace.milestone_count > 0) {
        quickPills.push(`<span class="mini-pill purple tabular-nums">阶段归档 ${state.workspace.milestone_count}</span>`);
      }
    }
    if (folderCount > 0 && state.dirViewMode === "list") {
      const anyExpanded = hasAnyExpandedFolderInCurrentDir(entries);
      quickPills.push(
        `<button type="button" class="tree-expand-all-btn" id="toggleExpandAllBtn">${anyExpanded ? "收起目录预览" : "展开目录预览"}</button>`
      );
    }
    dom.dirQuickPills.innerHTML = quickPills.join("");
    const toggleAllBtn = dom.dirQuickPills.querySelector("#toggleExpandAllBtn");
    if (toggleAllBtn) {
      toggleAllBtn.addEventListener("click", () => toggleExpandAllCurrentDir());
    }

    // 列表或缩略图渲染
    if (state.dirViewMode === "list") {
      renderDirectoryTable(tree, entries);
    } else {
      renderDirectoryGallery(tree, entries);
    }

    // README.md 卡片
    if (tree.readme && tree.readme.content != null) {
      dom.dirReadmeTitle.textContent = baseName(tree.readme.rel_path || "README.md");
      dom.dirReadmeBody.innerHTML = renderSafeMarkdown(tree.readme.content);
      dom.dirReadmeCard.classList.remove("hidden");
    } else {
      dom.dirReadmeCard.classList.add("hidden");
    }
  }

  function renderDirectoryModelWarnings(tree) {
    const banner = document.getElementById("dirModelWarnings");
    const warnings = tree.zone === "root" ? tree.workspace?.model_warnings || [] : [];
    banner.classList.toggle("hidden", warnings.length === 0);
    banner.replaceChildren();
    if (!warnings.length) return;
    const list = document.createElement("ul");
    list.className = "model-warning-list";
    for (const warning of warnings) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "text-btn";
      button.textContent = warning.rel_path;
      button.addEventListener("click", () => openFileDetail(warning.rel_path, "model"));
      item.append(button, ` · ${warning.status_error ? "模型状态无法读取" : "提交恢复待核对"}`);
      list.append(item);
    }
    banner.append(list);
  }

  function renderDirectoryRenameBanner(tree) {
    const entries = Array.isArray(tree.entries) ? tree.entries : [];
    const missingModels = Array.isArray(tree.missing_models) ? tree.missing_models : [];
    const missingScripts = Array.isArray(tree.missing_scripts) ? tree.missing_scripts : [];
    const candidatePairs = [];
    const coveredModelIds = new Set();
    const coveredScriptIds = new Set();

    entries.forEach((entry) => {
      const mCands =
        entry.model_info && Array.isArray(entry.model_info.rename_candidates)
          ? entry.model_info.rename_candidates
          : [];
      mCands.forEach((c) => {
        coveredModelIds.add(c.model_id);
        candidatePairs.push({
          kind: "model",
          target_id: c.model_id,
          old_filename: c.old_filename || baseName(c.old_rel_path || ""),
          new_filename: entry.name,
          new_rel_path: entry.rel_path,
          head: c.head || "",
          head_message: c.head_message || "",
          confidence: c.confidence || "same_dir",
        });
      });

      const sCands =
        entry.script_info && Array.isArray(entry.script_info.rename_candidates)
          ? entry.script_info.rename_candidates
          : [];
      sCands.forEach((c) => {
        coveredScriptIds.add(c.script_id);
        candidatePairs.push({
          kind: "script",
          target_id: c.script_id,
          old_filename: c.old_filename || baseName(c.old_rel_path || ""),
          new_filename: entry.name,
          new_rel_path: entry.rel_path,
          head: c.head || "",
          head_message: c.head_message || "",
          confidence: c.confidence || "same_dir",
        });
      });
    });

    const uncoveredMissingModels = missingModels.filter((m) => !coveredModelIds.has(m.model_id));
    const uncoveredMissingScripts = missingScripts.filter((s) => !coveredScriptIds.has(s.script_id));

    if (
      candidatePairs.length === 0 &&
      uncoveredMissingModels.length === 0 &&
      uncoveredMissingScripts.length === 0
    ) {
      dom.dirRenameBanner.classList.add("hidden");
      return;
    }

    const hasModels =
      candidatePairs.some((p) => p.kind === "model") || uncoveredMissingModels.length > 0;
    const hasScripts =
      candidatePairs.some((p) => p.kind === "script") || uncoveredMissingScripts.length > 0;
    if (hasScripts && !hasModels) {
      dom.dirRenameTitle.textContent = "检测到同目录内的脚本可能已改名";
      dom.dirRenameDesc.textContent =
        "原路径下的受管脚本文件已不在当前目录，以下新文件名可能是改名后的同一脚本。确认后可无缝延续原有版本记录与参数快照：";
    } else if (hasModels && !hasScripts) {
      dom.dirRenameTitle.textContent = "检测到同目录内的模型可能已改名";
      dom.dirRenameDesc.textContent =
        "原路径下的受管模型文件已不在当前目录，以下新文件名可能是改名后的同一模型。确认后可无缝延续原有版本记录与缩略图：";
    } else {
      dom.dirRenameTitle.textContent = "检测到同目录内的受管文件可能已改名";
      dom.dirRenameDesc.textContent =
        "原路径下的受管文件已不在当前目录，以下新文件名可能是改名后的同一文件。确认后可无缝延续原有版本记录与缩略图：";
    }

    dom.dirRenameBanner.classList.remove("hidden");
    dom.dirRenameList.innerHTML = "";

    candidatePairs.forEach((pair) => {
      const confPill =
        pair.confidence === "exact"
          ? '<span class="mini-pill ok">内容完全匹配</span>'
          : '<span class="mini-pill purple">同目录候选</span>';
      const kindPill =
        pair.kind === "script"
          ? '<span class="mini-pill teal">脚本</span>'
          : '<span class="mini-pill info">模型</span>';
      const row = document.createElement("div");
      row.className = "rename-candidate-row";
      row.innerHTML = `
        <div class="rename-candidate-info">
          <div class="rename-candidate-names">
            ${kindPill}
            <span class="rename-old-name">${escapeHtml(pair.old_filename)}</span>
            <span>→</span>
            <span>${escapeHtml(pair.new_filename)}</span>
            ${confPill}
          </div>
          <div class="rename-candidate-sub">
            原有历史：${escapeHtml(pair.head || "v1")}${pair.head_message ? ` · ${escapeHtml(pair.head_message)}` : ""}
          </div>
        </div>
        <button type="button" class="btn btn-primary btn-sm relink-action-btn">
          <svg class="icon icon-xs"><use href="#icon-link" /></svg>
          <span>关联历史版本</span>
        </button>
      `;
      row.querySelector(".relink-action-btn").addEventListener("click", (e) => {
        if (pair.kind === "script") {
          relinkRenamedScript(pair.target_id, pair.new_rel_path, e.currentTarget, { reloadDir: true });
        } else {
          relinkRenamedModel(pair.target_id, pair.new_rel_path, e.currentTarget, { reloadDir: true });
        }
      });
      dom.dirRenameList.appendChild(row);
    });

    uncoveredMissingModels.forEach((m) => {
      const row = document.createElement("div");
      row.className = "rename-candidate-row";
      row.innerHTML = `
        <div class="rename-candidate-info">
          <div class="rename-candidate-names">
            <span class="mini-pill info">模型</span>
            <span class="rename-old-name">${escapeHtml(m.filename || baseName(m.rel_path))}</span>
            <span class="mini-pill warn">原文件已移除或改名</span>
          </div>
          <div class="rename-candidate-sub">
            原有历史：${escapeHtml(m.head || "v1")}${m.head_message ? ` · ${escapeHtml(m.head_message)}` : ""}（若在同目录放入改名后的 .3dm，系统会自动提示关联历史）
          </div>
        </div>
      `;
      dom.dirRenameList.appendChild(row);
    });

    uncoveredMissingScripts.forEach((s) => {
      const row = document.createElement("div");
      row.className = "rename-candidate-row";
      row.innerHTML = `
        <div class="rename-candidate-info">
          <div class="rename-candidate-names">
            <span class="mini-pill teal">脚本</span>
            <span class="rename-old-name">${escapeHtml(s.filename || baseName(s.rel_path))}</span>
            <span class="mini-pill warn">原文件已移除或改名</span>
          </div>
          <div class="rename-candidate-sub">
            原有历史：${escapeHtml(s.head || "v1")}${s.head_message ? ` · ${escapeHtml(s.head_message)}` : ""}（若在同目录放入改名后的 .gh / .ghx，系统会自动提示关联历史）
          </div>
        </div>
      `;
      dom.dirRenameList.appendChild(row);
    });
  }

  function renderDirectoryTable(tree, entries) {
    dom.dirTableBody.innerHTML = "";

    // 子目录提供返回上级行
    if (tree.path) {
      const upTr = document.createElement("tr");
      upTr.className = "dir-row";
      upTr.innerHTML = `
        <td class="col-name">
          <div class="entry-name-cell">
            <svg class="entry-icon entry-icon-folder"><use href="#icon-folder" /></svg>
            <span class="entry-name-link">..</span>
          </div>
        </td>
        <td class="col-meta"><span class="text-muted">返回上一级目录</span></td>
        <td class="col-status"></td>
        <td class="col-time"></td>
      `;
      upTr.addEventListener("click", () => loadDirectory(parentRelPath(tree.path)));
      dom.dirTableBody.appendChild(upTr);
    }

    if (entries.length === 0) {
      const emptyHint =
        tree.zone === "models"
          ? "，可将 .3dm 设计模型放入此目录"
          : tree.zone === "scripts"
            ? "，可将 .gh / .ghx 脚本放入此目录"
            : "";
      const emptyTr = document.createElement("tr");
      emptyTr.innerHTML = `
        <td colspan="4" class="empty-cell">
          当前文件夹暂无文件${emptyHint}
        </td>
      `;
      dom.dirTableBody.appendChild(emptyTr);
      return;
    }

    function appendTreeEntries(list, depth, parentZone) {
      const depthCls = depth > 0 ? ` tree-depth-${Math.min(depth, 5)}` : "";
      list.forEach((entry) => {
        const isFolder = entry.kind === "folder";
        const isExpanded = isFolder && state.dirExpanded.has(entry.rel_path);
        const icon = entryIconInfo(entry);
        const inlineBadge = entryInlineNameBadge(entry, parentZone);
        const timeStr = entry.mtime ? formatRelativeTime(entry.mtime) : "—";
        const sizeStr = isFolder ? "" : formatBytes(entry.size);

        const toggleHtml = isFolder
          ? `<button type="button" class="tree-toggle-btn${isExpanded ? " expanded" : ""}" title="${isExpanded ? "收起子目录" : "展开目录预览"}" aria-label="${isExpanded ? "收起子目录" : "展开目录预览"}"><svg class="icon"><use href="#icon-chevron-right" /></svg></button>`
          : '<span class="tree-toggle-spacer" aria-hidden="true"></span>';

        const tr = document.createElement("tr");
        tr.className = `dir-row${depth > 0 ? " dir-row-nested" : ""}`;
        tr.innerHTML = `
          <td class="col-name">
            <div class="entry-name-cell${depthCls}">
              ${toggleHtml}
              <svg class="entry-icon ${icon.cls}"><use href="${icon.icon}" /></svg>
              <span class="entry-name-link" title="${escapeHtml(entry.name)}">${escapeHtml(entry.name)}</span>
              ${inlineBadge}
            </div>
          </td>
          <td class="col-meta">
            <div class="entry-meta-cell">${entryMetaHtml(entry)}</div>
          </td>
          <td class="col-status">
            <div class="entry-status-cell">${entryStatusPillsHtml(entry)}</div>
          </td>
          <td class="col-time tabular-nums">
            <div class="entry-time-main" title="${escapeHtml(formatFullTime(entry.mtime))}">${escapeHtml(timeStr)}</div>
            ${sizeStr ? `<div class="entry-time-sub">${escapeHtml(sizeStr)}</div>` : ""}
          </td>
        `;

        if (isFolder) {
          const toggleBtn = tr.querySelector(".tree-toggle-btn");
          if (toggleBtn) {
            toggleBtn.addEventListener("click", (ev) => {
              ev.stopPropagation();
              toggleFolderExpand(entry);
            });
          }
        }
        tr.addEventListener("click", () => handleEntryClick(entry));
        dom.dirTableBody.appendChild(tr);

        if (isExpanded && depth < 5) {
          const cached = state.dirChildrenCache.get(entry.rel_path);
          const childDepthCls = ` tree-depth-${Math.min(depth + 1, 5)}`;
          if (!cached || cached.loading) {
            const loadTr = document.createElement("tr");
            loadTr.className = "dir-row-empty-child";
            loadTr.innerHTML = `
              <td colspan="4">
                <div class="entry-name-cell${childDepthCls}">
                  <span class="tree-toggle-spacer" aria-hidden="true"></span>
                  <span class="tree-empty-label">正在展开目录预览…</span>
                </div>
              </td>
            `;
            dom.dirTableBody.appendChild(loadTr);
          } else if (cached.entries.length === 0) {
            const emptyChildTr = document.createElement("tr");
            emptyChildTr.className = "dir-row-empty-child";
            emptyChildTr.innerHTML = `
              <td colspan="4">
                <div class="entry-name-cell${childDepthCls}">
                  <span class="tree-toggle-spacer" aria-hidden="true"></span>
                  <span class="tree-empty-label">暂无文件</span>
                </div>
              </td>
            `;
            dom.dirTableBody.appendChild(emptyChildTr);
          } else {
            appendTreeEntries(cached.entries, depth + 1, cached.zone || entry.zone || parentZone);
          }
        }
      });
    }

    appendTreeEntries(entries, 0, tree.zone);

    // 同步顶部“展开/收起目录预览”按钮文字
    const toggleAllBtn = dom.dirQuickPills.querySelector("#toggleExpandAllBtn");
    if (toggleAllBtn) {
      toggleAllBtn.textContent = hasAnyExpandedFolderInCurrentDir(entries) ? "收起目录预览" : "展开目录预览";
    }
  }

  function renderDirectoryGallery(tree, entries) {
    dom.dirGalleryGrid.innerHTML = "";

    if (entries.length === 0) {
      dom.dirGalleryGrid.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">当前目录暂无文件</p>
          <p class="empty-desc">可在本地将模型、渲染图或说明文件放入此文件夹，然后点击右上角刷新。</p>
        </div>
      `;
      return;
    }

    entries.forEach((entry) => {
      const card = document.createElement("button");
      card.type = "button";
      card.className = "gallery-card";

      const mi = entry.model_info || {};
      const si = entry.script_info || {};
      const verBadge =
        entry.kind === "model" && mi.tracked && mi.head
          ? `<span class="ver-badge ver-badge-sm">${escapeHtml(mi.head)}</span>`
          : entry.kind === "script" && si.tracked && si.head
            ? `<span class="ver-badge ver-badge-sm">${escapeHtml(si.head)}</span>`
            : entry.kind === "script" && si.in_milestone && (si.archived_version_id || si.head)
              ? `<span class="ver-badge ver-badge-sm">${escapeHtml(si.archived_version_id || si.head)}</span>`
              : entry.kind === "folder" && (entry.zone === "milestone" || entry.milestone_info)
                ? '<span class="mini-pill purple">阶段归档</span>'
                : "";

      const statusHtml = entryStatusPillsHtml(entry);
      const scriptParamTag =
        entry.kind === "script" && si.named_param_count > 0
          ? `<span class="entry-param-hint tabular-nums">${escapeHtml(si.named_param_count)} 项命名参数</span>`
          : "";
      const timeText = entry.mtime ? formatRelativeTime(entry.mtime) : "";
      const sizeText = entry.kind !== "folder" ? formatBytes(entry.size) : "";

      card.innerHTML = `
        <div class="gallery-thumb"></div>
        <div class="gallery-card-body">
          <div class="gallery-card-title-row">
            <span class="gallery-card-title" title="${escapeHtml(entry.name)}">${escapeHtml(entry.name)}</span>
            ${verBadge}
          </div>
          <div class="gallery-card-foot tabular-nums">
            <div class="entry-status-cell">${statusHtml || `<span class="text-muted">${escapeHtml(sizeText || "文件夹")}</span>`}${scriptParamTag}</div>
            <span>${escapeHtml(timeText)}</span>
          </div>
        </div>
      `;

      const thumbEl = card.querySelector(".gallery-thumb");
      if (entry.kind === "image") {
        const img = document.createElement("img");
        img.src = rawFileUrl(entry.rel_path);
        img.alt = entry.name;
        img.loading = "lazy";
        img.addEventListener("error", () => {
          thumbEl.innerHTML = '<div class="gallery-thumb-placeholder"><svg class="icon icon-lg"><use href="#icon-image" /></svg><span>图片无法预览</span></div>';
        });
        thumbEl.appendChild(img);
      } else if (entry.kind === "model" && entry.preview_url) {
        renderPreviewImgInto(thumbEl, entry.preview_url, entry.name, "暂无缩略图");
      } else if (entry.kind === "script" && entry.preview_url) {
        renderPreviewImgInto(thumbEl, entry.preview_url, entry.name, "暂无画布预览", {
          iconId: "#icon-script",
          isSvg: true,
        });
      } else if (entry.kind === "folder") {
        const isMs = entry.zone === "milestone" || Boolean(entry.milestone_info);
        thumbEl.innerHTML = `
          <div class="gallery-thumb-placeholder ${isMs ? "is-milestone" : "is-folder"}">
            <svg class="icon icon-lg"><use href="${isMs ? "#icon-archive" : "#icon-folder"}" /></svg>
            <span>${isMs ? "阶段归档" : isStandardRootZoneFolder(entry, tree.zone) ? "标准工作分区" : "文件夹"}</span>
          </div>
        `;
      } else {
        const icon = entryIconInfo(entry);
        const typeLabel =
          entry.kind === "model"
            ? "3D 模型"
            : entry.kind === "script"
              ? "Grasshopper 脚本"
              : entry.kind === "text"
                ? "文本文档"
                : fileExt(entry.name).toUpperCase().replace(".", "") || "文件";
        thumbEl.innerHTML = `
          <div class="gallery-thumb-placeholder">
            <svg class="icon icon-lg ${icon.cls}"><use href="${icon.icon}" /></svg>
            <span>${escapeHtml(typeLabel)}</span>
          </div>
        `;
      }

      card.addEventListener("click", () => handleEntryClick(entry));
      dom.dirGalleryGrid.appendChild(card);
    });
  }

  function handleEntryClick(entry) {
    if (entry.kind === "folder") {
      loadDirectory(entry.rel_path);
      return;
    }
    openFileDetail(entry.rel_path, entry.kind, entry);
  }

  // ==================== 同目录改名关联历史 ====================
  async function relinkRenamedModel(modelId, newRelPath, triggerBtn = null, { reloadDir = false } = {}) {
    if (!state.wsRoot || !modelId || !newRelPath) return;
    setButtonBusy(triggerBtn, true, "正在关联历史…");
    try {
      const res = await apiRequest("/api/ws/model/relink", {
        method: "POST",
        body: { ws: state.wsRoot, model_id: modelId, new_path: newRelPath },
      });
      showToast(`已成功关联「${baseName(newRelPath)}」的原模型版本历史`, "ok");
      if (reloadDir) {
        await loadDirectory(state.dirPath, { silent: true });
      } else if (res.detail) {
        state.detailData = res.detail;
        renderModelDetail(res.detail);
      } else {
        await openFileDetail(newRelPath, "model");
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

  async function relinkRenamedScript(scriptId, newRelPath, triggerBtn = null, { reloadDir = false } = {}) {
    if (!state.wsRoot || !scriptId || !newRelPath) return;
    setButtonBusy(triggerBtn, true, "正在关联历史…");
    try {
      const res = await apiRequest("/api/ws/script/relink", {
        method: "POST",
        body: { ws: state.wsRoot, script_id: scriptId, new_path: newRelPath },
      });
      showToast(`已成功关联「${baseName(newRelPath)}」的原脚本版本历史`, "ok");
      if (reloadDir) {
        await loadDirectory(state.dirPath, { silent: true });
      } else if (res.detail) {
        state.detailData = res.detail;
        renderScriptDetail(res.detail);
      } else {
        await openFileDetail(newRelPath, "script");
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

export {
  autoExpandPreviewFolders, loadDirectory, relinkRenamedModel, relinkRenamedScript,
  renderBreadcrumbs, renderDirectoryView, showFilesLevel,
};
