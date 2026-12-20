import { apiRequest } from "./api.js";
import { renderModelDetail } from "./model-detail.js";
import { renderScriptDetail } from "./script-detail.js";
import { dom, state } from "./state.js";
import {
  baseName, fileExt, formatBytes, formatFullTime, parentRelPath, rawFileUrl, renderSafeMarkdown,
  showToast,
} from "./utils.js";
import { loadDirectory, renderBreadcrumbs, showFilesLevel } from "./workspace-tree.js";
import { updateVisibleViews } from "./workspace.js";

  // ==================== Level 2：文件详情路由 ====================
  function hideAllDetailCases() {
    [
      dom.detailLoadingCard,
      dom.detailUnavailableModel,
      dom.detailTrackedModel,
      dom.detailUntrackedModel,
      dom.detailArchivedModel,
      dom.detailOutsideModel,
      dom.detailTrackedScript,
      dom.detailUntrackedScript,
      dom.detailArchivedScript,
      dom.detailOutsideScript,
      dom.detailImageFile,
      dom.detailTextFile,
      dom.detailGenericFile,
    ].forEach((el) => el.classList.add("hidden"));
  }

  function buildFileBreadcrumbs(relPath) {
    const rootName = (state.workspace && state.workspace.name) || baseName(state.wsRoot) || "项目";
    const crumbs = [{ label: rootName, path: "" }];
    const parts = String(relPath || "").split("/").filter(Boolean);
    let acc = "";
    parts.forEach((p) => {
      acc = acc ? `${acc}/${p}` : p;
      crumbs.push({ label: p, path: acc });
    });
    return crumbs;
  }

  async function openFileDetail(relPath, kindHint = "", entryMeta = null) {
    if (!state.wsRoot || !relPath) return;
    const cleanPath = String(relPath).replace(/^\/+|\/+$/g, "");
    const seq = ++state.detailLoadSeq;
    state.detailPath = cleanPath;
    state.detailKind = kindHint || inferFileKind(cleanPath);
    state.detailData = null;

    state.activeTab = "files";
    updateVisibleViews();
    showFilesLevel("detail");

    const crumbs = buildFileBreadcrumbs(cleanPath);
    renderBreadcrumbs(dom.detailBreadcrumbs, crumbs, {
      lastClickable: false,
      onClickPath: (p) => loadDirectory(p),
    });

    hideAllDetailCases();
    dom.detailLoadingCard.classList.remove("hidden");

    try {
      if (state.detailKind === "model") {
        const detail = await apiRequest(`/api/ws/model/detail?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(cleanPath)}`);
        if (seq !== state.detailLoadSeq) return;
        state.detailData = detail;
        renderModelDetail(detail);
      } else if (state.detailKind === "script") {
        const detail = await apiRequest(`/api/ws/script/detail?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(cleanPath)}`);
        if (seq !== state.detailLoadSeq) return;
        state.detailData = detail;
        renderScriptDetail(detail);
      } else if (state.detailKind === "image") {
        await loadAndRenderImageDetail(cleanPath, entryMeta, seq);
      } else if (state.detailKind === "text") {
        const txt = await apiRequest(`/api/ws/file/text?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(cleanPath)}`);
        if (seq !== state.detailLoadSeq) return;
        state.detailData = txt;
        renderTextFileDetail(txt);
      } else {
        const meta = entryMeta || await lookupEntryMeta(cleanPath);
        if (seq !== state.detailLoadSeq) return;
        state.detailData = meta || { name: baseName(cleanPath), rel_path: cleanPath, size: null, mtime: "" };
        renderGenericFileDetail(state.detailData);
      }
    } catch (err) {
      if (seq !== state.detailLoadSeq) return;
      hideAllDetailCases();
      showToast(err.message, "error");
      loadDirectory(parentRelPath(cleanPath), { silent: true });
    }
  }

  function inferFileKind(relPath) {
    const ext = fileExt(relPath);
    if (ext === ".3dm") return "model";
    if (ext === ".gh" || ext === ".ghx") return "script";
    if ([".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"].includes(ext)) return "image";
    if ([".md", ".txt", ".json", ".csv", ".yaml", ".yml", ".ini", ".log"].includes(ext)) return "text";
    return "file";
  }

  async function lookupEntryMeta(relPath) {
    const parent = parentRelPath(relPath);
    if (state.dirTree && (state.dirTree.path || "") === parent) {
      const found = (state.dirTree.entries || []).find((e) => e.rel_path === relPath);
      if (found) return found;
    }
    try {
      const tree = await apiRequest(`/api/ws/tree?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(parent)}`);
      return (tree.entries || []).find((e) => e.rel_path === relPath) || null;
    } catch (_) {
      return null;
    }
  }

  // ==================== Case E：图片文件详情 ====================
  async function loadAndRenderImageDetail(relPath, entryMeta, seq) {
    const parent = parentRelPath(relPath);
    let siblings = [];
    let currentEntry = entryMeta;

    if (state.dirTree && (state.dirTree.path || "") === parent) {
      siblings = (state.dirTree.entries || []).filter((e) => e.kind === "image");
      if (!currentEntry) currentEntry = siblings.find((e) => e.rel_path === relPath) || null;
    } else {
      try {
        const tree = await apiRequest(`/api/ws/tree?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(parent)}`);
        if (seq !== state.detailLoadSeq) return;
        siblings = (tree.entries || []).filter((e) => e.kind === "image");
        if (!currentEntry) currentEntry = siblings.find((e) => e.rel_path === relPath) || null;
      } catch (_) {}
    }

    state.imageSiblings = siblings;
    state.detailData = currentEntry || { name: baseName(relPath), rel_path: relPath, size: null, mtime: "" };

    hideAllDetailCases();
    dom.detailImageFile.classList.remove("hidden");

    const name = state.detailData.name || baseName(relPath);
    dom.imgFileName.textContent = name;
    const metaParts = [];
    if (state.detailData.size != null) metaParts.push(formatBytes(state.detailData.size));
    if (state.detailData.mtime) metaParts.push(`修改于 ${formatFullTime(state.detailData.mtime)}`);
    dom.imgFileMeta.textContent = metaParts.join(" · ") || relPath;

    const url = rawFileUrl(relPath);
    dom.imgViewerEl.src = url;
    dom.imgViewerEl.alt = name;

    const idx = siblings.findIndex((s) => s.rel_path === relPath);
    if (siblings.length > 1 && idx >= 0) {
      dom.imgCounterPill.textContent = `${idx + 1} / ${siblings.length}`;
      dom.imgCounterPill.classList.remove("hidden");
      dom.imgPrevBtn.disabled = idx <= 0;
      dom.imgNextBtn.disabled = idx >= siblings.length - 1;
      dom.imgPrevBtn.classList.remove("hidden");
      dom.imgNextBtn.classList.remove("hidden");
    } else {
      dom.imgCounterPill.classList.add("hidden");
      dom.imgPrevBtn.classList.add("hidden");
      dom.imgNextBtn.classList.add("hidden");
    }
  }

  // ==================== Case F：文本 / Markdown 文件详情 ====================
  function renderTextFileDetail(txt) {
    hideAllDetailCases();
    dom.detailTextFile.classList.remove("hidden");

    const name = txt.name || baseName(txt.rel_path);
    const isMd = (txt.ext || fileExt(name)).toLowerCase() === ".md";
    dom.txtFileName.textContent = name;
    const metaParts = [];
    if (txt.size != null) metaParts.push(formatBytes(txt.size));
    if (txt.mtime) metaParts.push(`修改于 ${formatFullTime(txt.mtime)}`);
    dom.txtFileMeta.textContent = metaParts.join(" · ");

    dom.txtTruncatedBanner.classList.toggle("hidden", !txt.truncated);
    dom.txtMdToggle.classList.toggle("hidden", !isMd);
    state.textViewMode = isMd ? "rendered" : "raw";
    updateTextViewerBody();
  }

  function updateTextViewerBody() {
    const txt = state.detailData;
    if (!txt) return;
    const isRendered = state.textViewMode === "rendered";
    dom.txtModeRenderedBtn.classList.toggle("active", isRendered);
    dom.txtModeRawBtn.classList.toggle("active", !isRendered);
    if (isRendered) {
      dom.txtRenderedBody.innerHTML = renderSafeMarkdown(txt.content || "");
      dom.txtRenderedBody.classList.remove("hidden");
      dom.txtRawBody.classList.add("hidden");
    } else {
      dom.txtRawBody.textContent = txt.content || "";
      dom.txtRawBody.classList.remove("hidden");
      dom.txtRenderedBody.classList.add("hidden");
    }
  }

  // ==================== Case G：其他通用文件详情 ====================
  function renderGenericFileDetail(meta) {
    hideAllDetailCases();
    dom.detailGenericFile.classList.remove("hidden");
    const name = meta.name || baseName(meta.rel_path);
    const ext = fileExt(name);
    dom.gfFileName.textContent = name;
    dom.gfExtPill.textContent = ext ? ext.toUpperCase().replace(".", "") : "文件";
    dom.gfFileMeta.textContent = meta.rel_path || "";
    dom.gfRelPath.textContent = meta.rel_path || "—";
    dom.gfSize.textContent = meta.size != null ? formatBytes(meta.size) : "—";
    dom.gfMtime.textContent = meta.mtime ? formatFullTime(meta.mtime) : "—";
  }

export { hideAllDetailCases, openFileDetail, updateTextViewerBody };
