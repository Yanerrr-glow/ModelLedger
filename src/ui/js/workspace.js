import { apiRequest, setButtonBusy } from "./api.js";
import { syncExpandCheckoutControls, updateMilestoneDirtyNotice } from "./modals.js";
import { renderAllCheckoutsList } from "./model-checkout.js";
import { renderModelDetailOnlineState } from "./model-detail.js";
import { renderScriptDetailOnlineState } from "./script-detail.js";
import { dom, state } from "./state.js";
import { baseName, escapeHtml, formatRelativeTime, shortRhinoVersion, showToast } from "./utils.js";
import { loadDirectory } from "./workspace-tree.js";
import { resetIssues, loadIssues } from "./issues.js";

  // ==================== 顶部栏 & 健康检测 ====================
  function normalizeHealth(data) {
    const rhinoObj = data.rhino || {};
    const online = typeof rhinoObj.online === "boolean" ? rhinoObj.online : Boolean(data.rhino_online);
    const version = rhinoObj.version || data.rhino_version || "";
    const activeDoc = rhinoObj.active_document || data.active_doc || "";
    const modified = Boolean(rhinoObj.modified);

    const recentRaw = Array.isArray(data.recent_workspaces) ? data.recent_workspaces : [];
    const recentWorkspaces = recentRaw
      .map((item) => {
        if (typeof item === "string") {
          return { path: item, name: baseName(item), last_opened: "", model_count: null, milestone_count: null };
        }
        return {
          path: item.path || "",
          name: item.name || baseName(item.path || ""),
          last_opened: item.last_opened || "",
          model_count: item.model_count != null ? item.model_count : null,
          milestone_count: item.milestone_count != null ? item.milestone_count : null,
        };
      })
      .filter((item) => item.path);

    return {
      rhino_online: online,
      rhino_listening: Boolean(rhinoObj.listening),
      rhino_version: version,
      active_doc: activeDoc,
      doc_modified: modified,
      recent_workspaces: recentWorkspaces,
      default_workspace: data.default_workspace || null,
      desktop_managed: Boolean(data.desktop_managed),
    };
  }

  // Rhino 端口已开但还没响应时自动重试。端口没开则不轮询。
  let startingTimer = 0;
  let startingTries = 0;
  function retryWhileStarting() {
    clearTimeout(startingTimer);
    state.health.rhino_timed_out = false;
    if (state.health.rhino_online || !state.health.rhino_listening) {
      startingTries = 0;
    } else if (startingTries < 20) {
      startingTries += 1;
      startingTimer = setTimeout(() => loadHealth({ silent: true }), 1500);
    } else {
      state.health.rhino_timed_out = true;
    }
  }

  async function loadHealth({ silent = false } = {}) {
    if (!silent) {
      clearTimeout(startingTimer);
      startingTries = 0;
    }
    try {
      const data = await apiRequest("/api/health");
      state.health = normalizeHealth(data);
      retryWhileStarting();
      renderHealthUI();
      renderWelcomeView();
      if (state.workspace) {
        syncOnlineDependentUI();
      }
    } catch (err) {
      if (state.health.rhino_listening) {
        retryWhileStarting();
        renderHealthUI();
        if (state.workspace) syncOnlineDependentUI();
      }
      if (!silent) showToast(err.message, "error");
    }
  }

  function renderHealthUI() {
    const { rhino_online, rhino_listening, rhino_timed_out, rhino_version, active_doc, doc_modified } = state.health;
    dom.rhinoStatusBtn.classList.toggle("online", rhino_online);
    dom.rhinoStatusBtn.classList.toggle("offline", !rhino_online);
    dom.rhinoStatusLabel.textContent = rhino_online
      ? `${shortRhinoVersion(rhino_version)} 已连接`
        : rhino_timed_out ? "Rhino 响应超时" : rhino_listening ? "正在等待 Rhino" : "离线预览模式";

    dom.rhinoPopoverBadge.textContent = rhino_online ? "已连接" : rhino_timed_out ? "响应超时" : rhino_listening ? "等待响应" : "离线";
    dom.rhinoPopoverBadge.className = `mini-pill ${rhino_online ? "ok" : "neutral"}`;
    dom.rhinoPopoverVersion.textContent = rhino_online ? (rhino_version || "Rhino 8") : "未连接";
    dom.rhinoPopoverDoc.textContent = active_doc ? baseName(active_doc) : "无";
    dom.rhinoPopoverDoc.title = active_doc || "";
    dom.rhinoModifiedRow.classList.toggle("hidden", !(rhino_online && doc_modified));
  }

  function renderTopbarNavigation() {
    const hasWs = Boolean(state.workspace);
    const inWorkspace = state.view === "workspace" && hasWs;

    dom.projectBreadcrumb.classList.toggle("hidden", !hasWs);
    dom.mainNav.classList.toggle("hidden", !inWorkspace);
    dom.topPackageMilestoneBtn.classList.toggle("hidden", !inWorkspace || Boolean(state.workspace?.issues_only));
    dom.switchProjectBtn.classList.toggle("hidden", !hasWs);

    if (hasWs) {
      dom.projectTitleText.textContent = state.workspace.name || baseName(state.wsRoot) || "未命名项目";
      dom.switchProjectLabel.textContent = inWorkspace ? "切换项目" : "返回项目";

      const msCount = state.workspace.milestone_count != null
        ? state.workspace.milestone_count
        : (state.workspace.milestones || []).length;
      dom.milestoneCountBadge.textContent = String(msCount);
      dom.milestoneCountBadge.classList.toggle("hidden", msCount === 0);

      const ckCount = state.workspace.active_checkout_count != null
        ? state.workspace.active_checkout_count
        : state.allCheckouts.length;
      const unknownCheckouts = state.workspace.model_warnings?.some((warning) => warning.status_error);
      dom.checkoutCountBadge.textContent = unknownCheckouts ? (ckCount ? `${ckCount}+` : "?") : String(ckCount);
      dom.checkoutCountBadge.title = unknownCheckouts ? "部分模型的签出情况未知" : "";
      dom.checkoutCountBadge.classList.toggle("hidden", ckCount === 0 && !unknownCheckouts);
    }

    document.querySelectorAll(".segmented-btn").forEach((btn) => {
      btn.classList.toggle("hidden", Boolean(state.workspace?.issues_only) && btn.dataset.tab !== "issues");
      const active = btn.dataset.tab === state.activeTab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
  }

  function updateVisibleViews() {
    const inWelcome = state.view === "welcome" || !state.workspace;
    dom.viewWelcome.classList.toggle("hidden", !inWelcome);
    dom.viewFiles.classList.toggle("hidden", inWelcome || state.activeTab !== "files");
    dom.viewMilestones.classList.toggle("hidden", inWelcome || state.activeTab !== "milestones");
    dom.viewCheckouts.classList.toggle("hidden", inWelcome || state.activeTab !== "checkouts");
    document.getElementById("viewIssues").classList.toggle("hidden", inWelcome || state.activeTab !== "issues");
    renderTopbarNavigation();
  }

  function syncOnlineDependentUI() {
    const online = state.health.rhino_online;
    dom.filesOfflineBanner.classList.toggle("hidden", online);
    dom.filesBannerStarting.classList.toggle("hidden", !state.health.rhino_listening || state.health.rhino_timed_out);
    dom.filesBannerTimeout.classList.toggle("hidden", !state.health.rhino_timed_out);
    dom.filesBannerOffline.classList.toggle("hidden", state.health.rhino_listening);
    dom.allCheckoutsOfflineBanner.classList.toggle("hidden", online);

    if (state.filesLevel === "detail" && state.detailKind === "model" && state.detailData) {
      renderModelDetailOnlineState();
    }
    if (state.filesLevel === "detail" && state.detailKind === "script" && state.detailData) {
      renderScriptDetailOnlineState();
    }
    if (state.activeTab === "checkouts") {
      renderAllCheckoutsList();
    }
    syncExpandCheckoutControls();
    if (!dom.milestoneModal.classList.contains("hidden")) {
      updateMilestoneDirtyNotice();
    }
  }

  // ==================== 视图 0：欢迎与项目启动台 ====================
  function renderWelcomeView() {
    const { rhino_online, recent_workspaces } = state.health;
    dom.backToWorkspaceBtn.classList.toggle("hidden", !state.workspace);
    dom.welcomeOfflineNotice.classList.toggle("hidden", rhino_online);
    // 重要：Rhino 离线时绝不禁用初始化或打开项目按钮
    dom.initWsSubmitBtn.disabled = false;
    dom.openWsSubmitBtn.disabled = false;

    if (!recent_workspaces || recent_workspaces.length === 0) {
      dom.recentWorkspacesList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">暂无最近打开的项目</p>
          <p class="empty-desc">在右侧初始化项目文件夹，或在下方打开已有项目即可开始。</p>
        </div>
      `;
      return;
    }

    dom.recentWorkspacesList.innerHTML = recent_workspaces
      .map((item, idx) => {
        const name = item.name || baseName(item.path) || "未命名项目";
        const timePill = item.last_opened
          ? `<span class="mini-pill neutral">${escapeHtml(formatRelativeTime(item.last_opened))}</span>`
          : "";
        const statParts = [];
        if (item.model_count != null) statParts.push(`${item.model_count} 个模型`);
        if (item.milestone_count != null) statParts.push(`${item.milestone_count} 个阶段归档`);
        const statsLine = statParts.length
          ? `<div class="recent-stats-row tabular-nums">${statParts.map((s) => `<span>${escapeHtml(s)}</span>`).join("<span>·</span>")}</div>`
          : "";
        return `
          <div class="recent-item">
            <div class="recent-item-main">
              <div class="recent-item-title">
                <span>${escapeHtml(name)}</span>
                ${timePill}
              </div>
              <div class="recent-item-meta">
                ${statsLine}
                <span class="recent-path" title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</span>
              </div>
            </div>
            <button type="button" class="btn btn-secondary btn-sm recent-open-btn" data-recent-idx="${idx}">打开</button>
          </div>
        `;
      })
      .join("");

    dom.recentWorkspacesList.querySelectorAll(".recent-open-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = recent_workspaces[Number(btn.dataset.recentIdx)];
        if (item && item.path) openWorkspace(item.path, btn);
      });
    });
  }

  // ==================== 打开 / 初始化项目工作空间 ====================
  async function openWorkspace(rootPath, triggerBtn = null) {
    const clean = String(rootPath || "").trim();
    if (!clean) {
      showToast("请输入或选择项目根目录路径", "error");
      return;
    }
    setButtonBusy(triggerBtn, true, "打开中…");
    try {
      const res = await apiRequest("/api/ws/open", {
        method: "POST",
        body: { root: clean },
      });
      await enterWorkspace(res.workspace || { root: clean, name: baseName(clean) });
      showToast(`已打开项目「${(res.workspace && res.workspace.name) || baseName(clean)}」`, "ok");
      loadHealth({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

  async function initWorkspace(rootPath, name, createZones, triggerBtn = null) {
    const clean = String(rootPath || "").trim();
    if (!clean) {
      showToast("请填写或选择项目根目录路径", "error");
      return;
    }
    setButtonBusy(triggerBtn, true, "正在初始化…");
    try {
      const body = { root: clean, create_zones: Boolean(createZones) };
      if (name) body.name = name;
      const res = await apiRequest("/api/ws/init", {
        method: "POST",
        body,
      });
      await enterWorkspace(res.workspace || { root: clean, name: name || baseName(clean) });
      showToast(`项目「${(res.workspace && res.workspace.name) || baseName(clean)}」已初始化`, "ok");
      loadHealth({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

  async function enterWorkspace(wsSummary) {
    state.wsRoot = wsSummary.root;
    state.workspace = wsSummary;
    state.view = "workspace";
    state.activeTab = wsSummary.issues_only ? "issues" : "files";
    resetIssues();
    state.filesLevel = "directory";
    state.dirPath = "";
    state.detailPath = "";
    state.detailKind = "";
    state.detailData = null;
    state.versionLayers.clear();
    state.compare.compareSeq += 1;
    state.compare.restoreSeq += 1;
    state.compare.loadedPairKey = "";
    state.compare.modelPath = "";
    state.script.diffCache.clear();
    state.script.loadedPairKey = "";
    state.script.scriptPath = "";
    state.dirExpanded.clear();
    state.dirCollapsedManual.clear();
    state.dirChildrenCache.clear();
    state.milestones = Array.isArray(wsSummary.milestones) ? wsSummary.milestones : [];
    state.allCheckouts = [];
    state.allCheckoutsLoadSeq += 1;

    updateVisibleViews();
    syncOnlineDependentUI();
    if (wsSummary.issues_only) await loadIssues();
    else await loadDirectory("");
  }

export {
  initWorkspace, loadHealth, openWorkspace, renderTopbarNavigation, renderWelcomeView,
  updateVisibleViews,
};
