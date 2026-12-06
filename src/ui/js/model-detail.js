import { openPathInRhino } from "./api.js";
import { hideAllDetailCases } from "./file-detail.js";
import { openApplyRestoreModal, openDiscardRestoreModal } from "./modals.js";
import {
  checkoutLayerValue, checkoutLockLabel, getCheckoutLocks, getLatestCachedLayersFromDetail,
  renderCheckoutInputMode, renderModelCheckoutsPane,
} from "./model-checkout.js";
import { populateModelCompareSelectors } from "./model-compare.js";
import { dom, getRememberedOwner, state } from "./state.js";
import {
  baseName, escapeHtml, formatBytes, formatFullTime, formatRelativeTime, makeUuid,
  previewUrlForVersion, renderPreviewImgInto, sortedVersionsNewestFirst, unitInfo, versionMeta,
} from "./utils.js";
import { relinkRenamedModel } from "./workspace-tree.js";

  // ==================== Case A / B / C / D：模型文件详情 ====================
  function renderModelDetail(detail) {
    hideAllDetailCases();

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
    if (!d) return;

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
    dom.tmRecordBtn.disabled = !online;
    dom.tmOpenVersionRhinoBtn.disabled = !online;
    dom.tmUseAsRestoreSourceBtn.disabled = !online;
    dom.tmCompareOfflineGate.classList.toggle("hidden", online);
    dom.tmCompareActiveArea.classList.toggle("hidden", !online);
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
    const versions = sortedVersionsNewestFirst(st.versions || []);
    const isSameModel = state.compare.modelPath === detail.rel_path;

    if (!isSameModel) {
      state.compare.modelPath = detail.rel_path;
      state.compare.layers = [];
      state.compare.selectedLayerId = "";
      state.compare.diff = null;
      state.compare.preview = null;
      state.compare.loadedPairKey = "";
      state.modelSubtab = "history";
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
      dom.tmDirtyPill.textContent = "与最新版一致";
      dom.tmDirtyPill.className = "mini-pill ok";
    }
    const metaParts = [detail.rel_path, `共 ${versions.length} 个历史版本`];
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
    container.innerHTML = layers
      .map((layer, idx) => {
        const lockLabel = checkoutLockLabel(locks.layer(layer));
        const canSelect = allowCheckout && latestLayers.has(checkoutLayerValue(layer));
        return `
        <div class="cached-layer-row">
          <div class="cached-layer-name">${escapeHtml(layer.full_path || layer.name || "未命名图层")}</div>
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

  function renderTrackedVersionList(detail) {
    const st = detail.status || {};
    const versions = sortedVersionsNewestFirst(st.versions || []);
    dom.tmVersionCountPill.textContent = `${versions.length} 版`;

    if (versions.length === 0) {
      dom.tmVersionList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">暂无版本记录</p>
          <p class="empty-desc">点击右上角「+ 提交版本」保存模型快照。</p>
        </div>
      `;
      return;
    }

    dom.tmVersionList.innerHTML = "";
    versions.forEach((v) => {
      const isHead = v.version_id === st.head;
      const isSel = v.version_id === state.selectedVersionId;
      const meta = versionMeta(v);
      const layers = Array.isArray(meta.layers) ? meta.layers : [];
      const layerCount = meta.layer_count != null ? meta.layer_count : (layers.length || "—");
      const objCount = meta.object_count != null ? meta.object_count : "—";

      const card = document.createElement("button");
      card.type = "button";
      card.className = `version-card${isSel ? " selected" : ""}`;
      card.dataset.versionId = v.version_id;
      card.innerHTML = `
        <div class="version-thumb-frame"></div>
        <div class="version-card-head">
          <div class="version-card-badges">
            <span class="ver-badge ver-badge-sm">${escapeHtml(v.version_id)}</span>
            ${isHead ? '<span class="mini-pill ok">当前</span>' : ""}
          </div>
          <span class="version-time" title="${escapeHtml(formatFullTime(v.created_at))}">${escapeHtml(formatRelativeTime(v.created_at))}</span>
        </div>
        <div class="version-message">${escapeHtml(v.message || "无备注说明")}</div>
        <div class="version-stats tabular-nums">
          <span>${escapeHtml(v.committer || "未知记录人")}</span>
          <span>${escapeHtml(layerCount)} 图层 · ${escapeHtml(objCount)} 构件</span>
        </div>
      `;
      renderPreviewImgInto(card.querySelector(".version-thumb-frame"), previewUrlForVersion(detail, v), `${v.version_id} 预览`, "暂无缩略图");
      card.addEventListener("click", () => {
        state.selectedVersionId = v.version_id;
        dom.tmVersionList.querySelectorAll(".version-card").forEach((el) => {
          el.classList.toggle("selected", el.dataset.versionId === v.version_id);
        });
        renderTrackedSelectedVersion(detail);
      });
      dom.tmVersionList.appendChild(card);
    });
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
    dom.tmPreviewVerId.textContent = v.version_id;
    dom.tmPreviewHeadTag.classList.toggle("hidden", !isHead);
    dom.tmPreviewMessage.textContent = v.message || "无备注说明";
    dom.tmPreviewMetaLine.textContent = `由 ${v.committer || "未知"} 记录于 ${formatFullTime(v.created_at)}`;

    const url = previewUrlForVersion(detail, v);
    renderPreviewImgInto(dom.tmLargePreviewStage, url, `${v.version_id} 预览图`, "该版本暂未生成预览图");

    const meta = versionMeta(v);
    renderStatsTilesInto(dom.tmStatsGrid, meta);
    renderCachedLayersInto(dom.tmCachedLayersList, meta, { allowCheckout: true });

    dom.tmTechContent.innerHTML = `
      <div class="tech-row"><span class="tech-key">版本号</span><span class="tech-val">${escapeHtml(v.version_id)}</span></div>
      <div class="tech-row"><span class="tech-key">父版本</span><span class="tech-val">${escapeHtml(v.parent_id || "无（初始版本）")}</span></div>
      <div class="tech-row"><span class="tech-key">内容校验指纹</span><span class="tech-val">${escapeHtml(v.sha256 || "—")}</span></div>
      <div class="tech-row"><span class="tech-key">模型工作路径</span><span class="tech-val">${escapeHtml(detail.abs_path || st.working_file || "—")}</span></div>
    `;
  }

export {
  getSelectedTrackedVersion, renderModelDetail, renderModelDetailOnlineState,
  renderModelSubtabVisibility, renderPendingRestoresBanner, renderTrackedModelDetail,
};
