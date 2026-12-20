import { apiRequest, invalidateVersionLayers, loadVersionLayers, modelVersionQuery, openPathInRhino, setButtonBusy } from "./api.js";
import { hideAllDetailCases } from "./file-detail.js";
import { openApplyRestoreModal, openDiscardRestoreModal, refreshCurrentDetail } from "./modals.js";
import {
  checkoutLayerValue, checkoutLockLabel, getCheckoutLocks, getLatestCachedLayersFromDetail, getOrderedLayerRows,
  renderCheckoutInputMode, renderModelCheckoutsPane,
} from "./model-checkout.js";
import { fetchSavedLayerChanges, populateModelCompareSelectors, renderCompareOnlineState,
  renderLayerChanges, resetModelCompare } from "./model-compare.js";
import { dom, getRememberedOwner, state } from "./state.js";
import {
  baseName, escapeHtml, formatBytes, formatFullTime, formatRelativeTime, makeUuid,
  previewUrlForVersion, renderPreviewImgInto, showToast, unitInfo, versionMeta,
} from "./utils.js";
import { ARCHIVE_KEY, ROW_HEIGHT, versionGraph, comparisonBase, drawGraph, laneX } from "./version-tree.js";
import { relinkRenamedModel } from "./workspace-tree.js";

  // ==================== Case A / B / C / D：模型文件详情 ====================
  function renderModelDetail(detail) {
    hideAllDetailCases();

    if (detail.status_error) {
      dom.detailUnavailableModel.textContent = detail.status_error;
      dom.detailUnavailableModel.classList.remove("hidden");
      return;
    }
    if (detail.in_milestone) {
      renderArchivedModelDetail(detail);
      return;
    }
    if (detail.trackable && detail.tracked) {
      renderTrackedModelDetail(detail);
      return;
    }
    if (detail.trackable && !detail.tracked) {
      renderUntrackedModelDetail(detail);
      return;
    }
    renderOutsideModelDetail(detail);
  }

  function renderModelDetailOnlineState() {
    const online = state.health.rhino_online;
    const d = state.detailData;
    if (!d || d.status_error) return;

    if (d.in_milestone) {
      dom.amOpenRhinoBtn.disabled = !online;
      return;
    }
    if (!d.trackable) {
      dom.omOpenRhinoBtn.disabled = !online;
      return;
    }
    if (!d.tracked) {
      dom.utOpenRhinoBtn.disabled = !online;
      dom.utTrackSubmitBtn.disabled = !online;
      dom.utOfflineHint.classList.toggle("hidden", online);
      return;
    }

    // Tracked model
    dom.tmOpenRhinoBtn.disabled = !online;
    dom.tmRecordBtn.disabled = !online || Boolean(d.status?.recovery_warning);
    const unavailable = !online || Boolean(getSelectedTrackedVersion(d)?.expired);
    dom.tmOpenVersionRhinoBtn.disabled = unavailable;
    dom.tmUseAsRestoreSourceBtn.disabled = unavailable;
    dom.tmPaneHistory.querySelectorAll("[data-requires-rhino]").forEach(btn => { btn.disabled = !online; });
    renderCompareOnlineState();
    renderLayerIndexButtons(d);
    renderSaveWatchError(d);
    dom.tmCheckoutSubmitBtn.disabled = !online || Boolean(dom.tmCheckoutSubmitBtn.dataset.origHtml);
    dom.tmCheckoutOfflineHint.classList.toggle("hidden", online);

    dom.pendingRestoreSection.querySelectorAll(".pr-open-btn, .pr-apply-btn").forEach((btn) => {
      btn.disabled = !online;
    });
    dom.tmCachedLayersList.querySelectorAll(".quick-checkout-layer-btn").forEach((btn) => {
      btn.disabled = !online;
    });
    dom.tmCheckoutsList.querySelectorAll(".ck-open-btn, .ck-checkin-btn, .ck-expand-btn").forEach((btn) => {
      btn.disabled = !online;
    });
  }

  function renderSaveWatchError(detail) {
    const box = document.getElementById("tmSaveWatchError");
    const problem = detail.save_watch_error;
    box.classList.toggle("hidden", !problem);
    box.textContent = problem ? `手动保存暂未建立检查点：${problem}。处理后会自动重试。` : "";
  }

  // Case B: 未追踪的 .3dm（位于 模型/ 内）
  function renderUntrackedModelDetail(detail) {
    dom.detailUntrackedModel.classList.remove("hidden");
    dom.utFileName.textContent = detail.name || baseName(detail.rel_path);
    const metaParts = [detail.rel_path];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`修改于 ${formatFullTime(detail.mtime)}`);
    dom.utFileMeta.textContent = metaParts.join(" · ");

    dom.utOwnerInput.value = getRememberedOwner();
    if (!dom.utMessageInput.value.trim()) dom.utMessageInput.value = "初始版本";
    state.modalContext.trackRequestId = makeUuid();

    const cands = Array.isArray(detail.rename_candidates) ? detail.rename_candidates : [];
    if (cands.length > 0) {
      dom.utRenameCard.classList.remove("hidden");
      dom.utRenameList.innerHTML = "";
      cands.forEach((c) => {
        const confPill = c.confidence === "exact"
          ? '<span class="mini-pill ok">内容完全匹配</span>'
          : '<span class="mini-pill purple">同目录候选</span>';
        const row = document.createElement("div");
        row.className = "rename-candidate-row";
        row.innerHTML = `
          <div class="rename-candidate-info">
            <div class="rename-candidate-names">
              <span class="rename-old-name">${escapeHtml(c.old_filename || baseName(c.old_rel_path || ""))}</span>
              <span>→</span>
              <span>${escapeHtml(detail.name)}</span>
              ${confPill}
            </div>
            <div class="rename-candidate-sub">
              原有历史：${escapeHtml(c.head || "v1")}${c.head_message ? ` · ${escapeHtml(c.head_message)}` : ""}
            </div>
          </div>
          <button type="button" class="btn btn-primary btn-sm ut-relink-btn">
            <svg class="icon icon-xs"><use href="#icon-link" /></svg>
            <span>关联历史版本</span>
          </button>
        `;
        row.querySelector(".ut-relink-btn").addEventListener("click", (e) => {
          relinkRenamedModel(c.model_id, detail.rel_path, e.currentTarget, { reloadDir: false });
        });
        dom.utRenameList.appendChild(row);
      });
    } else {
      dom.utRenameCard.classList.add("hidden");
    }

    renderModelDetailOnlineState();
  }

  // Case C: 阶段归档目录中的只读 .3dm
  function renderArchivedModelDetail(detail) {
    dom.detailArchivedModel.classList.remove("hidden");
    dom.amFileName.textContent = detail.name || baseName(detail.rel_path);

    const ms = detail.milestone || {};
    dom.amMilestoneBadge.textContent = `阶段归档 · ${ms.name || "历史阶段"} · 只读快照`;

    const archVer = detail.archived_version || {};
    const verId = detail.archived_version_id || archVer.version_id || "";
    if (verId) {
      dom.amVersionBadge.textContent = `封存版本 ${verId}`;
      dom.amVersionBadge.classList.remove("hidden");
    } else {
      dom.amVersionBadge.classList.add("hidden");
    }

    const metaParts = [detail.rel_path];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`修改于 ${formatFullTime(detail.mtime)}`);
    dom.amMetaSub.textContent = metaParts.join(" · ");

    dom.amJumpWorkingBtn.classList.toggle("hidden", !detail.source_model_rel_path);

    renderPreviewImgInto(dom.amPreviewStage, detail.archived_preview_url || "", detail.name, "该归档快照暂无缩略图");

    const msg = archVer.message || detail.archived_message || (verId ? `封存快照 ${verId}` : "阶段归档只读文件");
    dom.amVersionMessage.textContent = msg;
    const t = archVer.created_at || ms.created_at || detail.mtime;
    dom.amVersionTime.textContent = t ? `封存时间：${formatFullTime(t)}` : "阶段归档只读快照";

    const meta = detail.archived_meta || archVer.meta || archVer.summary || {};
    renderStatsTilesInto(dom.amStatsGrid, meta);
    renderCachedLayersInto(dom.amLayersList, meta, { allowCheckout: false });
    renderModelDetailOnlineState();
  }

  // Case D: 模型分区之外的 .3dm
  function renderOutsideModelDetail(detail) {
    dom.detailOutsideModel.classList.remove("hidden");
    dom.omFileName.textContent = detail.name || baseName(detail.rel_path);
    const metaParts = [detail.rel_path];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`修改于 ${formatFullTime(detail.mtime)}`);
    dom.omFileMeta.textContent = metaParts.join(" · ");
    renderModelDetailOnlineState();
  }

  // Case A: 已追踪的受管模型详情
  function renderTrackedModelDetail(detail) {
    dom.detailTrackedModel.classList.remove("hidden");
    const st = detail.status || {};
    const recovery = document.getElementById("tmRecoveryWarning");
    recovery.textContent = st.recovery_warning || "";
    recovery.classList.toggle("hidden", !st.recovery_warning);
    const versions = st.versions || [];
    const isSameModel = state.compare.workspace === state.wsRoot
      && state.compare.modelId === detail.model_id && state.compare.modelPath === detail.rel_path;

    if (!isSameModel) {
      expandedSessions.clear();
      compareFrom = "";
      state.compare.modelPath = detail.rel_path;
      state.compare.modelId = detail.model_id;
      state.compare.workspace = state.wsRoot;
      resetModelCompare();
      state.modelSubtab = "history";
      revealSelected = true;
      state.modelCheckoutCustomMode = false;
      dom.tmCheckoutLayerList.replaceChildren();
      dom.tmCheckoutLayerCustomInput.value = "";
      dom.tmCheckoutStructureInput.checked = false;
    }

    const hasSel = versions.some((v) => v.version_id === state.selectedVersionId);
    if (!isSameModel || !hasSel) {
      state.selectedVersionId = st.head || (versions[0] ? versions[0].version_id : "");
    }

    // 顶部信息条
    dom.tmFileName.textContent = detail.name || baseName(detail.rel_path);
    dom.tmHeadBadge.textContent = `HEAD ${st.head || "v1"}`;
    if (st.working_file_dirty) {
      dom.tmDirtyPill.textContent = "有未提交修改";
      dom.tmDirtyPill.className = "mini-pill warn";
    } else {
      dom.tmDirtyPill.textContent = "与当前节点一致";
      dom.tmDirtyPill.className = "mini-pill ok";
    }
    const metaParts = [detail.rel_path, `${versions.filter(v => v.kind !== "checkpoint").length} 个正式版本`];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`更新于 ${formatRelativeTime(detail.mtime)}`);
    dom.tmMetaSub.textContent = metaParts.join(" · ");

    const ckCount = (st.checkouts || []).length;
    dom.tmCheckoutBadge.textContent = String(ckCount);
    dom.tmCheckoutBadge.classList.toggle("hidden", ckCount === 0);

    // 待确认局部恢复横幅
    renderPendingRestoresBanner(detail);

    // 3 个子标签内容
    renderModelSubtabVisibility();
    renderTrackedVersionList(detail);
    renderTrackedSelectedVersion(detail);
    populateModelCompareSelectors(detail, { preserveCompare: isSameModel });
    renderModelCheckoutsPane(detail);
    renderModelDetailOnlineState();
  }

  function renderPendingRestoresBanner(detail) {
    const list = Array.isArray(detail.pending_restores) ? detail.pending_restores : [];
    if (list.length === 0) {
      dom.pendingRestoreSection.classList.add("hidden");
      dom.pendingRestoreSection.innerHTML = "";
      return;
    }

    const online = state.health.rhino_online;
    dom.pendingRestoreSection.classList.remove("hidden");
    dom.pendingRestoreSection.innerHTML = "";

    list.forEach((pr) => {
      const layerLabel = pr.layer_name || "所选图层";
      const srcVer = pr.source_version || "旧版本";
      const summary = pr.summary || {};
      const changedText = summary.changed_count != null ? ` · 涉及 ${summary.changed_count} 件变动` : "";

      const card = document.createElement("div");
      card.className = "pending-restore-card";
      card.innerHTML = `
        <div class="pending-restore-left">
          <div class="pending-restore-icon">
            <svg class="icon icon-sm"><use href="#icon-restore" /></svg>
          </div>
          <div>
            <div class="pending-restore-title">
              已生成局部恢复确认副本（将「${escapeHtml(layerLabel)}」恢复至 ${escapeHtml(srcVer)}），尚未改动原文件
            </div>
            <div class="pending-restore-sub tabular-nums">
              生成于 ${escapeHtml(formatRelativeTime(pr.created_at))}${escapeHtml(changedText)} · 建议先在 Rhino 中打开检查效果，确认无误后再应用
            </div>
          </div>
        </div>
        <div class="pending-restore-actions">
          <button type="button" class="btn btn-secondary btn-sm pr-open-btn"${online ? "" : " disabled"}>
            <svg class="icon icon-xs"><use href="#icon-external" /></svg>
            <span>在 Rhino 中打开确认</span>
          </button>
          <button type="button" class="btn btn-primary btn-sm pr-apply-btn"${online ? "" : " disabled"}>
            <svg class="icon icon-xs"><use href="#icon-check-circle" /></svg>
            <span>确认无误，应用到原文件</span>
          </button>
          <button type="button" class="btn btn-danger-ghost btn-sm pr-discard-btn">放弃此副本</button>
        </div>
      `;

      card.querySelector(".pr-open-btn").addEventListener("click", (e) => {
        openPathInRhino(pr.staged_path, `局部恢复确认副本（${layerLabel}）`, e.currentTarget);
      });
      card.querySelector(".pr-apply-btn").addEventListener("click", () => openApplyRestoreModal(detail, pr));
      card.querySelector(".pr-discard-btn").addEventListener("click", () => openDiscardRestoreModal(detail, pr));
      dom.pendingRestoreSection.appendChild(card);
    });
  }

  function renderModelSubtabVisibility() {
    document.querySelectorAll("[data-model-subtab]").forEach((btn) => {
      const active = btn.dataset.modelSubtab === state.modelSubtab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    dom.tmPaneHistory.classList.toggle("hidden", state.modelSubtab !== "history");
    dom.tmPaneCompare.classList.toggle("hidden", state.modelSubtab !== "compare");
    dom.tmPaneCheckouts.classList.toggle("hidden", state.modelSubtab !== "checkouts");
  }

  function renderStatsTilesInto(container, meta) {
    const m = meta || {};
    const uInfo = unitInfo(m.units);
    const layers = Array.isArray(m.layers) ? m.layers : [];
    const layerCount = m.layer_count != null ? m.layer_count : layers.length;
    const objCount = m.object_count != null ? m.object_count : "—";
    const blockCount = m.block_count != null ? m.block_count : (m.block_definition_count != null ? m.block_definition_count : "—");

    container.innerHTML = `
      <div class="stat-tile">
        <div class="stat-tile-label">模型图层</div>
        <div class="stat-tile-value">${escapeHtml(layerCount)} 个</div>
      </div>
      <div class="stat-tile">
        <div class="stat-tile-label">顶层构件</div>
        <div class="stat-tile-value">${escapeHtml(objCount)} 件</div>
      </div>
      <div class="stat-tile">
        <div class="stat-tile-label">图块定义</div>
        <div class="stat-tile-value">${escapeHtml(blockCount)} 个</div>
      </div>
      <div class="stat-tile">
        <div class="stat-tile-label">模型单位</div>
        <div class="stat-tile-value">${escapeHtml(uInfo.cn)}${uInfo.abbr ? ` (${escapeHtml(uInfo.abbr)})` : ""}</div>
      </div>
    `;
  }

  function renderCachedLayersInto(container, meta, { allowCheckout = true } = {}) {
    const layers = Array.isArray((meta || {}).layers) ? meta.layers : [];
    if (layers.length === 0) {
      container.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">暂无缓存图层清单</p>
          <p class="empty-desc">连接 Rhino 后重新记录版本将自动生成缩略图与图层缓存。</p>
        </div>
      `;
      return;
    }

    const online = state.health.rhino_online;
    const detail = allowCheckout ? state.detailData : null;
    const latestLayers = new Set(getLatestCachedLayersFromDetail(detail).map(checkoutLayerValue));
    const locks = getCheckoutLocks(detail?.status?.checkouts || []);
    const ordered = getOrderedLayerRows(layers);
    container.innerHTML = ordered
      .map(({ layer, idx, path, name, depth, childrenEnd }) => {
        const lockLabel = checkoutLockLabel(locks.layer(layer));
        const canSelect = allowCheckout && latestLayers.has(checkoutLayerValue(layer));
        return `
        <div class="cached-layer-row" data-layer-depth="${depth}">
          <div class="cached-layer-name-group">
            ${childrenEnd ? `<button type="button" class="cached-layer-toggle" aria-expanded="true" aria-label="切换 ${escapeHtml(name)} 的子图层"></button>` : ""}
            <div class="cached-layer-name" title="${escapeHtml(path)}">${escapeHtml(name)}</div>
          </div>
          <div class="cached-layer-right">
            <span class="count-pill tabular-nums">${escapeHtml(layer.object_count != null ? layer.object_count : 0)} 件</span>
            ${
              canSelect && !lockLabel
                ? `<button type="button" class="text-btn quick-checkout-layer-btn" data-layer-idx="${idx}" ${online ? "" : "disabled"}>签出图层</button>`
                : ""
            }
            ${canSelect && lockLabel ? `<span class="mini-pill warn">${escapeHtml(lockLabel)}</span>` : ""}
          </div>
        </div>
      `;
      })
      .join("");

    container.querySelectorAll("[data-layer-depth]").forEach((el) => {
      el.style.setProperty("--layer-depth", el.dataset.layerDepth);
    });

    const rows = Array.from(container.querySelectorAll(".cached-layer-row"));
    const toggles = rows.map((row) => row.querySelector(".cached-layer-toggle"));
    toggles.forEach((toggle) => {
      toggle?.addEventListener("click", () => {
        toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") !== "true"));
        let hiddenUntil = 0;
        rows.forEach((row, index) => {
          row.hidden = index < hiddenUntil;
          if (!row.hidden && toggles[index]?.getAttribute("aria-expanded") === "false") {
            hiddenUntil = ordered[index].childrenEnd;
          }
        });
      });
    });

    if (allowCheckout) {
      container.querySelectorAll(".quick-checkout-layer-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const layer = layers[Number(btn.dataset.layerIdx)];
          if (!layer) return;
          const option = Array.from(dom.tmCheckoutLayerList.querySelectorAll("input:not(:disabled)"))
            .find((input) => input.value === checkoutLayerValue(layer));
          if (!option) return;
          state.modelSubtab = "checkouts";
          state.modelCheckoutCustomMode = false;
          renderModelSubtabVisibility();
          renderCheckoutInputMode();
          option.checked = true;
          dom.tmCheckoutForm.scrollIntoView({ block: "start" });
          option.focus();
        });
      });
    }
  }

  const expandedSessions = new Set();
  let compareFrom = "", historyBusy = false, revealSelected = false, detailTimer = 0;

  async function historyAction(detail, action, fields = {}) {
    if (historyBusy || state.detailData !== detail) return;
    const ws = state.wsRoot;
    historyBusy = true;
    dom.tmPaneHistory.setAttribute("aria-busy", "true");
    try {
      const result = await apiRequest("/api/ws/model/history", {
        method: "POST", body: { ws, rel_path: detail.rel_path, action, owner: getRememberedOwner(), ...fields },
      });
      if (state.wsRoot !== ws || state.detailData?.model_id !== detail.model_id) return;
      resetModelCompare();
      compareFrom = "";
      if (action === "switch" || action === "promote") {
        state.selectedVersionId = result.version?.version_id || result.detail?.status?.head || "";
        revealSelected = true;
      }
      if (result.detail) {
        state.detailData = result.detail;
        renderTrackedModelDetail(result.detail);
      } else await refreshCurrentDetail();
      if (result.warnings?.length) return showToast(result.warnings.join(" · "), "warning");
      showToast(({ switch: "已切换工作文件", promote: "已提交正式版本", edit: "节点已更新",
        preview: "预览已生成", clean: "已检查并清理到期检查点", settings: "已保存检查点设置" })[action], "ok");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      historyBusy = false;
      dom.tmPaneHistory.removeAttribute("aria-busy");
    }
  }

  function treeButton(container, text, click, online = false) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn btn-secondary btn-sm";
    b.textContent = text;
    if (online) {
      b.dataset.requiresRhino = "true";
      b.disabled = !state.health.rhino_online;
    }
    b.addEventListener("click", click);
    container.appendChild(b);
    return b;
  }

  function continueAt(detail, node) {
    if (window.confirm(`从 ${node.version_id} 继续？将替换当前工作文件。磁盘上尚未记录的修改会先保存为检查点。`)) {
      historyAction(detail, "switch", { version: node.version_id });
    }
  }

  function renderHistorySettings(detail, graph) {
    const st = detail.status;
    document.getElementById("tmCheckpointCount").textContent = `${graph.count} 个检查点待提交`;
    const box = document.getElementById("tmHistorySettings");
    const toggle = box.querySelector("input");
    toggle.checked = st.manual_save !== false;
    toggle.onchange = () => {
      const enabled = toggle.checked;
      toggle.checked = !enabled;
      historyAction(detail, "settings", { enabled });
    };
    box.querySelector(".usage").textContent = `检查点占用 ${formatBytes(st.checkpoint_bytes || 0)}`;
    const retention = box.querySelector(".retention");
    retention.textContent = `收录后保留 ${st.retention_days ?? 7} 天`;
    retention.onclick = () => {
      const days = Number(window.prompt("被正式版本收录后保留天数（1–36500）", st.retention_days ?? 7));
      if (!days) return;
      if (!Number.isInteger(days) || days < 1 || days > 36500) return showToast("请填写 1–36500 的整数", "error");
      historyAction(detail, "settings", { days });
    };
    box.querySelector(".clean").disabled = Boolean(st.recovery_warning);
    box.querySelector(".clean").onclick = () => {
      if (window.confirm("立即清理已到期且未受保护的检查点文件？此操作无法撤销。")) historyAction(detail, "clean");
    };
  }

  function renderNodeActions(detail, v) {
    const box = document.getElementById("tmNodeActions");
    box.replaceChildren();
    const version = v.version_id;
    if (!v.expired) {
      treeButton(box, "从这里继续", () => continueAt(detail, v), true).className = "btn btn-primary btn-sm";
      if (!v.has_preview) treeButton(box, "生成预览", () => historyAction(detail, "preview", { version }), true);
      if (v.kind === "checkpoint" && !detail.status.recovery_warning) {
        treeButton(box, "提交为正式版本", () => {
          const message = window.prompt(`从检查点 ${version} 提交正式版本，请填写说明`, detail.status.draft || v.message || "");
          if (message?.trim()) historyAction(detail, "promote", { version, message: message.trim() });
        }, true);
        treeButton(box, v.pinned ? "取消钉住" : "钉住", () => historyAction(detail, "edit", { version, pinned: !v.pinned }));
      }
    }
    function edit(key, text, initial) {
      treeButton(box, text, () => {
        const value = window.prompt(text, initial || "");
        if (value === null || value.trim() === (initial || "")) return;
        if (key === "parent_id" && !window.confirm("仅修改树上的父节点关系，快照和已有 Git 提交不变。确认修改？")) return;
        historyAction(detail, "edit", { version, [key]: value.trim() });
      });
    }
    if (!v.expired && !detail.status.recovery_warning) {
      edit("message", "编辑说明", v.message);
      edit("branch_label", "修改分支名", v.branch_label);
      if (v.parent_id) edit("parent_id", "修改父节点", v.parent_id);
    }
    treeButton(box, compareFrom ? "退出双选" : "设为比较起点", () => {
      compareFrom = compareFrom ? "" : version;
      renderTrackedVersionList(detail);
      renderTrackedSelectedVersion(detail);
    });
  }

  // Older Router notes are an ID plus every layer path. Summarize them like edit_message in rhino_recovery.py.
  function versionNote(v) {
    const message = v.message || "无备注说明";
    const old = /^Rhino MCP [0-9a-f]{32} · (.*)$/s.exec(message);
    if (!old) return message;
    if (old[1] === "编辑前") return "编辑前自动存档";
    const body = old[1].replace(/^[^·]*· /, "").replace(/ \[含异常调用\]$/, "").replace(/ ?\[共享资源\]$/, "");
    const layers = body.split("、").filter(Boolean);
    if (!layers.length) return "未填说明：材质、图块等共享资源";
    if (layers.length === 1) return `未填说明：${layers[0].split("::").at(-1)}`;
    const places = new Map();
    for (const path of layers) {
      const place = path.split("::").at(-2) || path;
      places.set(place, (places.get(place) || 0) + 1);
    }
    const [top] = [...places].sort((a, b) => b[1] - a[1])[0];
    return `未填说明：${top}${places.size > 1 ? `等 ${places.size} 处` : ""}，${layers.length} 个图层`;
  }

  function selectVersion(detail, version, { redraw = false, reveal = false, delay = 0 } = {}) {
    state.selectedVersionId = version;
    hideVersionPeek();
    if (reveal) revealSelected = true;
    if (redraw) renderTrackedVersionList(detail);
    else markSelectedNode();
    clearTimeout(detailTimer);
    const show = () => { if (state.detailData === detail) renderTrackedSelectedVersion(detail); };
    if (delay) detailTimer = setTimeout(show, delay);
    else show();
  }

  function markSelectedNode() {
    const list = dom.tmVersionList;
    for (const node of list.querySelectorAll(".tree-node")) {
      const selected = node.dataset.versionId === state.selectedVersionId;
      node.parentElement.classList.toggle("selected", selected);
      node.setAttribute("aria-pressed", String(selected));
      node.tabIndex = selected ? 0 : -1;
      if (!selected || !revealSelected) continue;
      const top = node.parentElement.offsetTop;
      if (top < list.scrollTop || top + ROW_HEIGHT > list.scrollTop + list.clientHeight) {
        list.scrollTop = top - (list.clientHeight - ROW_HEIGHT) / 2;
      }
    }
    revealSelected = false;
  }

  let peek, peekTimer = 0;
  function hideVersionPeek() {
    clearTimeout(peekTimer);
    peek?.classList.add("hidden");
  }

  function showVersionPeek(detail, v, row) {
    if (!row.isConnected) return;
    if (!peek) {
      peek = document.createElement("div");
      peek.className = "version-peek";
      peek.setAttribute("aria-hidden", "true");
      document.body.appendChild(peek);
      window.addEventListener("scroll", hideVersionPeek, { passive: true });
    }
    const meta = versionMeta(v);
    const layers = meta.layer_count ?? (Array.isArray(meta.layers) && meta.layers.length ? meta.layers.length : null);
    const facts = [
      v.kind === "checkpoint" ? "检查点" : "正式版本", v.pinned && "已钉住", v.expired && "快照已清理",
      v.absorbed_by && `已收录至 ${v.absorbed_by}`, layers != null && `${layers} 图层`,
      meta.object_count != null && `${meta.object_count} 构件`,
    ].filter(Boolean).join(" · ");
    peek.innerHTML = `
      <div class="version-thumb-frame"></div>
      <div class="version-peek-text"><strong>${escapeHtml(v.version_id)}</strong> ${escapeHtml(versionNote(v))}</div>
      <div class="version-peek-sub">${escapeHtml(facts)}</div>
      <div class="version-peek-sub">${escapeHtml(v.committer || "未知记录人")} · ${escapeHtml(formatFullTime(v.created_at))}</div>
    `;
    const url = previewUrlForVersion(detail, v);
    const frame = peek.querySelector(".version-thumb-frame");
    if (url) renderPreviewImgInto(frame, url, `${v.version_id} 预览`, "暂无缩略图");
    else frame.remove();
    peek.classList.remove("hidden");
    const box = row.getBoundingClientRect();
    const right = dom.tmVersionList.getBoundingClientRect().right + 12;
    const fits = right + peek.offsetWidth <= window.innerWidth - 8;
    const left = fits ? right : Math.max(8, window.innerWidth - peek.offsetWidth - 8);
    const below = box.bottom + 6;
    const top = fits ? box.top - 8 : below + peek.offsetHeight > window.innerHeight ? box.top - peek.offsetHeight - 6 : below;
    peek.style.left = `${left}px`;
    peek.style.top = `${Math.max(8, Math.min(top, window.innerHeight - peek.offsetHeight - 8))}px`;
  }

  function moveInTree(detail, event) {
    if (!event.target.classList.contains("tree-node")) return;
    const nodes = [...dom.tmVersionList.querySelectorAll(".tree-node")];
    const index = nodes.indexOf(event.target);
    const next = { ArrowUp: index - 1, ArrowDown: index + 1, Home: 0, End: nodes.length - 1 }[event.key];
    if (next == null) return;
    event.preventDefault();
    const node = nodes[next];
    if (!node) return;
    selectVersion(detail, node.dataset.versionId, { reveal: true, delay: 150 });
    node.focus({ preventScroll: true });
  }

  function renderTrackedVersionList(detail) {
    const st = detail.status || {};
    const versions = st.versions || [];
    const graph = versionGraph(st, expandedSessions, state.selectedVersionId);
    renderHistorySettings(detail, graph);
    hideVersionPeek();
    const formal = versions.filter((v) => v.kind !== "checkpoint").length;
    dom.tmVersionCountPill.textContent = compareFrom ? `从 ${compareFrom} 对比` : `${formal} 版`;
    dom.tmVersionCountPill.title = `${formal} 个正式版本，${versions.length - formal} 个检查点`;
    const current = document.getElementById("tmGoHeadBtn");
    current.disabled = !versions.length;
    current.onclick = () => selectVersion(detail, st.head, { redraw: true, reveal: true });

    if (versions.length === 0) {
      dom.tmVersionList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">暂无版本记录</p>
          <p class="empty-desc">点击右上角「+ 提交版本」保存模型快照。</p>
        </div>
      `;
      return;
    }

    const list = dom.tmVersionList;
    const scroll = list.scrollTop;
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.focusKey : "";
    list.innerHTML = '<div class="tree-canvas"><svg aria-hidden="true"></svg></div>';
    list.onkeydown = (event) => moveInTree(detail, event);
    list.onscroll = hideVersionPeek;
    const canvas = list.firstElementChild;
    canvas.style.setProperty("--row", `${ROW_HEIGHT}px`);

    function toggle(row, className, text, title, open, key, click) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = className;
      b.textContent = `${open ? "▾" : "▸"} ${text}`;
      b.title = title;
      b.dataset.focusKey = `toggle:${key}`;
      b.setAttribute("aria-expanded", String(open));
      b.setAttribute("aria-label", title);
      b.addEventListener("click", click);
      row.appendChild(b);
    }
    // Collapsing around the selected node moves the selection to `fallback`.
    function flip(key, present, hidden, fallback) {
      if (present) expandedSessions.add(key);
      else expandedSessions.delete(key);
      if (hidden) selectVersion(detail, fallback, { redraw: true });
      else renderTrackedVersionList(detail);
    }

    graph.items.forEach((item, index) => {
      const row = document.createElement("div");
      row.className = "tree-row";
      row.style.paddingLeft = `${laneX(item.lane) + 11}px`;
      canvas.appendChild(row);

      if (item.type === "archive") {
        toggle(row, "tree-branch", `迁移恢复存档 · ${item.size} 份`,
          `${item.open ? "收起" : "展开"}迁移恢复存档：从旧恢复目录导入的副本，到期自动清理，可钉住保留`, item.open, ARCHIVE_KEY,
          () => flip(ARCHIVE_KEY, !item.open, item.open && graph.archive.some((v) => v.version_id === state.selectedVersionId), st.head));
        return;
      }
      if (item.type === "branch") {
        const inside = () => {
          const shown = graph.items.slice(index + 1);
          const end = shown.findIndex((next) => next.lane < item.lane);
          return shown.slice(0, end < 0 ? shown.length : end).some((next) => next.v?.version_id === state.selectedVersionId);
        };
        toggle(row, "tree-branch", `分支 ${item.label} · ${item.size}`,
          `${item.open ? "收起" : "展开"}分支「${item.label}」，从 ${item.from} 分出，${item.size} 个节点，末端 ${item.tip.version_id}`,
          item.open, item.key, () => flip(item.key, item.open, item.open && inside(), item.from));
        return;
      }

      const { v, fold } = item;
      const isHead = v.version_id === st.head;
      row.classList.toggle("checkpoint", v.kind === "checkpoint");
      row.classList.toggle("expired", Boolean(v.expired));
      row.classList.toggle("head", isHead);
      row.classList.toggle("compare-from", compareFrom === v.version_id);
      const node = document.createElement("button");
      node.type = "button";
      node.className = "tree-node";
      node.dataset.versionId = v.version_id;
      node.dataset.focusKey = `node:${v.version_id}`;
      const message = (v.branch_label ? `${v.branch_label} · ` : "") + versionNote(v);
      const time = formatRelativeTime(v.created_at).replace(/ \d\d:\d\d$/, "");
      node.innerHTML = `
        <span class="tree-id">${escapeHtml(v.version_id)}</span>
        <span class="tree-message">${escapeHtml(message)}</span>
        ${v.pinned ? '<span class="tree-mark">钉住</span>' : ""}
        ${isHead ? '<span class="tree-mark current">当前</span>' : `<span class="tree-time">${escapeHtml(time)}</span>`}
      `;
      node.addEventListener("click", () => selectVersion(detail, v.version_id));
      node.addEventListener("mouseenter", () => {
        clearTimeout(peekTimer);
        peekTimer = setTimeout(() => showVersionPeek(detail, v, row), 250);
      });
      node.addEventListener("mouseleave", hideVersionPeek);
      row.appendChild(node);
      if (fold) {
        toggle(row, "tree-fold", String(fold.size), `${fold.open ? "收起" : "展开"} ${v.version_id} 之前的 ${fold.size} 个检查点`,
          fold.open, fold.key, () => {
            const inside = graph.items.slice(index + 1, index + 1 + fold.size)
              .some((next) => next.v?.version_id === state.selectedVersionId);
            flip(fold.key, !fold.open, fold.open && inside, v.version_id);
          });
      }
    });
    drawGraph(canvas.firstElementChild, graph);
    list.scrollTop = scroll;
    markSelectedNode();
    if (focused) [...list.querySelectorAll("button")].find((b) => b.dataset.focusKey === focused)?.focus({ preventScroll: true });
  }

  function getSelectedTrackedVersion(detail) {
    const versions = (detail && detail.status && detail.status.versions) || [];
    return versions.find((v) => v.version_id === state.selectedVersionId) || versions[0] || null;
  }

  function renderTrackedSelectedVersion(detail) {
    const v = getSelectedTrackedVersion(detail);
    const st = detail.status || {};
    if (!v) return;

    const isHead = v.version_id === st.head;
    renderNodeActions(detail, v);
    dom.tmOpenVersionRhinoBtn.disabled = dom.tmUseAsRestoreSourceBtn.disabled = !state.health.rhino_online || !!v.expired;
    dom.tmPreviewVerId.textContent = v.version_id;
    dom.tmPreviewHeadTag.classList.toggle("hidden", !isHead);
    dom.tmPreviewMessage.textContent = (v.expired ? "快照已清理 · " : "") + versionNote(v);
    dom.tmPreviewMessage.title = v.message || "";
    dom.tmPreviewMessage.classList.remove("expanded");
    dom.tmPreviewMessage.onclick = () => dom.tmPreviewMessage.classList.toggle("expanded");
    dom.tmPreviewMetaLine.textContent = `由 ${v.committer || "未知"} 记录于 ${formatFullTime(v.created_at)}`;

    const url = previewUrlForVersion(detail, v);
    renderPreviewImgInto(dom.tmLargePreviewStage, url, `${v.version_id} 预览图`, "该版本暂未生成预览图");

    const meta = versionMeta(v);
    renderStatsTilesInto(dom.tmStatsGrid, meta);
    renderTrackedLayerData(detail, v);
    renderLayerIndexButtons(detail);

    dom.tmTechContent.innerHTML = `
      <div class="tech-row"><span class="tech-key">版本号</span><span class="tech-val">${escapeHtml(v.version_id)}</span></div>
      <div class="tech-row"><span class="tech-key">父版本</span><span class="tech-val">${escapeHtml(v.parent_id || "无（初始版本）")}</span></div>
      <div class="tech-row"><span class="tech-key">内容校验指纹</span><span class="tech-val">${escapeHtml(v.sha256 || "—")}</span></div>
      <div class="tech-row"><span class="tech-key">模型工作路径</span><span class="tech-val">${escapeHtml(detail.abs_path || st.working_file || "—")}</span></div>
    `;
  }

  function renderTrackedLayerData(detail, version) {
    const seq = ++state.versionRenderSeq;
    const current = () => state.detailData === detail && state.versionRenderSeq === seq;
    dom.tmCachedLayersList.textContent = "正在读取图层清单…";
    loadVersionLayers(detail, version).then((layers) => {
      if (!current()) return;
      if (version.version_id === detail.status.head) renderModelCheckoutsPane(detail);
      renderCachedLayersInto(dom.tmCachedLayersList, { layers });
    }).catch((error) => {
      if (current()) dom.tmCachedLayersList.textContent = `图层清单读取失败，${error.message}`;
    });

    const base = compareFrom || comparisonBase(detail.status.versions, version);
    if (base === version.version_id) {
      dom.tmParentChangesTitle.textContent = `比较起点 · ${base}`;
      dom.tmParentChanges.textContent = "请在版本树选择另一个节点作为终点，可跨分支比较。";
      return;
    }
    if (!base) {
      dom.tmParentChangesTitle.textContent = "相对父版本的图层变化";
      dom.tmParentChanges.textContent = "初始版本，无父版本";
      return;
    }
    dom.tmParentChangesTitle.textContent = `${base} → ${version.version_id} 的图层变化`;
    dom.tmParentChanges.textContent = "正在读取图层变化…";
    fetchSavedLayerChanges(detail, base, version.version_id).then((result) => {
      if (current()) renderLayerChanges(dom.tmParentChanges, result);
    }).catch((error) => {
      if (current()) dom.tmParentChanges.textContent = `图层变化读取失败，${error.message}`;
    });
  }

  function renderLayerIndexButtons(detail) {
    const version = getSelectedTrackedVersion(detail);
    const buttons = [dom.tmBuildLayerIndexBtn, dom.tmBuildMissingIndexesBtn];
    dom.tmDeferredIndex.classList.toggle("hidden", !version?.layer_index_deferred || Boolean(version.expired || version.has_layer_index));
    buttons[0].classList.toggle("hidden", !version || Boolean(version.expired || version.has_layer_index));
    buttons[1].classList.toggle("hidden", !detail.status?.versions?.some((row) => !row.expired && !row.has_layer_index));
    for (const button of buttons) {
      button.disabled = state.layerIndexBusy || !state.health.rhino_online;
      button.title = state.health.rhino_online ? "" : "连接 Rhino 后才能补建图层索引";
    }
  }

  async function buildLayerIndexes(all) {
    const detail = state.detailData;
    const version = getSelectedTrackedVersion(detail);
    if (!detail?.tracked || !version || state.layerIndexBusy || !state.health.rhino_online) return;
    const ws = state.wsRoot;
    const sameModel = () => state.wsRoot === ws && state.detailData?.model_id === detail.model_id;
    const button = all ? dom.tmBuildMissingIndexesBtn : dom.tmBuildLayerIndexBtn;
    state.layerIndexBusy = true;
    renderLayerIndexButtons(detail);
    setButtonBusy(button, true, all ? "检查缺失索引…" : "补建中…");
    try {
      let versions = [version.version_id];
      if (all) {
        const plan = await apiRequest(`/api/ws/model/layer-index-plan?${modelVersionQuery(detail, {}, ws)}`);
        versions = plan.versions.filter(id => !detail.status.versions.find(row => row.version_id === id)?.expired);
        if (!sameModel()) return;
        if (!versions.length) {
          showToast("所有版本均已建立图层索引", "info");
          await refreshCurrentDetail();
          return;
        }
        if (!window.confirm(`补建 ${versions.length} 个版本的图层索引？预计约 ${plan.estimated_seconds} 秒，耗时随模型大小而变。`)) return;
      }
      const failures = [];
      let complete = 0;
      for (const versionId of versions) {
        if (all) setButtonBusy(button, true, `补建中（${complete + failures.length + 1}/${versions.length}）…`);
        try {
          await apiRequest("/api/ws/model/layer-index", {
            method: "POST", body: { ws, model_id: detail.model_id, version: versionId },
          });
          const row = detail.status.versions.find((item) => item.version_id === versionId);
          if (row) invalidateVersionLayers(detail, row, ws);
          complete++;
        } catch (error) {
          failures.push(`${versionId} ${error.message}`);
          if (error.status === 503 || !error.status) break;
        }
      }
      if (sameModel()) {
        resetModelCompare();
        await refreshCurrentDetail();
      }
      showToast(failures.length
        ? `已就绪 ${complete}/${versions.length} 个索引。${failures.join("；")}`
        : `已就绪 ${complete} 个版本的图层索引`, failures.length ? "error" : "ok");
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      state.layerIndexBusy = false;
      setButtonBusy(button, false);
      if (state.detailData?.tracked) renderLayerIndexButtons(state.detailData);
    }
  }

export {
  buildLayerIndexes, getSelectedTrackedVersion, renderModelDetail, renderModelDetailOnlineState,
  renderModelSubtabVisibility, renderPendingRestoresBanner, renderTrackedModelDetail,
};
