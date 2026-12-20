import { apiRequest } from "./api.js";
import { collectWorkspaceModels, collectWorkspaceScripts } from "./archive.js";
import { openFileDetail } from "./file-detail.js";
import {
  checkoutScopeItemLabel, getCheckoutLocks, getCheckoutScopeItems,
  loadAllCheckoutsView, loadLatestVersionLayers, renderCheckoutLayerOptions, renderCheckoutScope,
  renderCheckoutStructureOption,
} from "./model-checkout.js";
import { renderTrackedModelDetail } from "./model-detail.js";
import { $, dom, getRememberedOwner, state } from "./state.js";
import { baseName, escapeHtml, makeUuid, stripGuidNoise } from "./utils.js";
import { loadDirectory } from "./workspace-tree.js";

  // ==================== 弹窗管理 ====================
  function openModal(id) {
    const el = $(id);
    if (el) el.classList.remove("hidden");
  }

  function closeModal(id) {
    if (id === "expandCheckoutModal") {
      if (dom.expandCheckoutSubmitBtn.dataset.origHtml) return;
      state.modalContext.expandCheckoutTarget = null;
    }
    const el = $(id);
    if (el) el.classList.add("hidden");
  }

  function closeAllModals() {
    [
      "mkdirModal",
      "recordModal",
      "applyRestoreModal",
      "discardRestoreModal",
      "expandCheckoutModal",
      "checkinModal",
      "releaseModal",
      "milestoneModal",
      "lightboxModal",
    ].forEach(closeModal);
  }

  function openLightbox(url, title) {
    if (!url) return;
    dom.lightboxTitle.textContent = title || "大图预览";
    dom.lightboxImg.src = url;
    openModal("lightboxModal");
  }

  function openMkdirModal() {
    if (!state.wsRoot) return;
    dom.mkdirNameInput.value = "";
    dom.mkdirParentHint.textContent = state.dirPath
      ? `将创建在「${state.dirPath}」目录下`
      : "将创建在项目根目录下";
    openModal("mkdirModal");
    dom.mkdirNameInput.focus();
  }

  function openRecordModal(kind = "model") {
    const d = state.detailData;
    if (!d || !d.tracked) return;
    const isScript = kind === "script" || state.detailKind === "script";
    state.modalContext.recordKind = isScript ? "script" : "model";
    state.modalContext.recordRequestId = makeUuid();
    const st = d.status || {};
    dom.recordModelHint.innerHTML = `
      <div><strong>${isScript ? "目标脚本" : "目标模型"}：</strong>${escapeHtml(d.name || baseName(d.rel_path))}</div>
      <div><strong>当前位置：</strong>${escapeHtml(st.head || "v1")} · <strong>路径：</strong>${escapeHtml(d.rel_path)}</div>
    `;
    dom.recordOwnerInput.value = getRememberedOwner();
    dom.recordMessageInput.value = isScript ? "" : (st.draft || "");
    dom.recordMessageInput.placeholder = isScript
      ? "例如：调整开窗密度至 0.52，优化表皮分组逻辑"
      : "例如：微调南立面窗框韵律，增加入口雨棚";
    dom.recordErrorBox.classList.add("hidden");
    openModal("recordModal");
    dom.recordMessageInput.focus();
  }

  function openApplyRestoreModal(detail, pr, kind = "model") {
    const isScript = kind === "script";
    state.modalContext.applyRestoreTarget = { kind: isScript ? "script" : "model", detail, pr };
    const isDirty = Boolean(detail.status && detail.status.working_file_dirty);
    if (isScript) {
      const summary = pr.summary || {};
      const label =
        summary.label ||
        (pr.mode === "full"
          ? "整版回滚"
          : summary.changed_param_count != null
            ? `仅恢复参数值（${summary.changed_param_count} 项参数）`
            : "仅恢复参数值");
      dom.applyRestoreSummary.innerHTML = `
        <div><strong>目标脚本：</strong>${escapeHtml(detail.name || baseName(detail.rel_path))}</div>
        <div><strong>恢复内容：</strong>${escapeHtml(label)}（自 ${escapeHtml(pr.source_version || "旧版本")}）</div>
        <div><strong>原文件状态：</strong>${isDirty ? "有未提交修改（将先自动创建备份版本）" : "与最新版一致"}</div>
      `;
      dom.applyRestoreSafetyNote.textContent =
        "安全保障：若当前原脚本存在未提交修改，系统会先自动提交一个备份版本，再原子替换原文件并记录恢复后的新版本（全程离线完成）。";
    } else {
      dom.applyRestoreSummary.innerHTML = `
        <div><strong>目标模型：</strong>${escapeHtml(detail.name || baseName(detail.rel_path))}</div>
        <div><strong>恢复内容：</strong>将「${escapeHtml(pr.layer_name || "所选图层")}」恢复至 ${escapeHtml(pr.source_version || "旧版本")}</div>
        <div><strong>原文件状态：</strong>${isDirty ? "有未提交修改（将先建立检查点）" : "与当前节点一致"}</div>
      `;
      dom.applyRestoreSafetyNote.textContent =
        "安全保障：若当前原模型存在未提交修改，系统会先建立检查点，再安全替换原文件并记录恢复后的新版本。";
    }
    dom.applyRestoreOwnerInput.value = getRememberedOwner();
    openModal("applyRestoreModal");
  }

  function openDiscardRestoreModal(detail, pr, kind = "model") {
    const isScript = kind === "script";
    state.modalContext.discardRestoreTarget = { kind: isScript ? "script" : "model", detail, pr };
    if (isScript) {
      const label = (pr.summary && pr.summary.label) || (pr.mode === "full" ? "整版回滚" : "仅恢复参数值");
      dom.discardRestoreDesc.textContent = `确认放弃「${label}（自 ${pr.source_version || "旧版本"}）」的脚本恢复确认副本吗？`;
    } else {
      dom.discardRestoreDesc.textContent = `确认放弃将「${pr.layer_name || "所选图层"}」恢复至 ${pr.source_version || "旧版本"} 的确认副本吗？`;
    }
    openModal("discardRestoreModal");
  }

  function renderCheckoutSummary({ modelName, checkout }, includeWorkCopy = false) {
    return `
      <div><strong>模型：</strong>${escapeHtml(modelName)}</div>
      <div><strong>持有人：</strong>${escapeHtml(checkout.owner || "未知")} · <strong>基线：</strong>${escapeHtml(checkout.baseline || checkout.base_version || "—")}</div>
      ${renderCheckoutScope(checkout, '<strong>签出范围：</strong>')}
      ${includeWorkCopy && checkout.work_copy ? `<div class="text-truncate" title="${escapeHtml(checkout.work_copy)}"><strong>工作副本：</strong>${escapeHtml(baseName(checkout.work_copy))}</div>` : ""}
    `;
  }

  function syncExpandCheckoutControls() {
    const online = state.health.rhino_online;
    dom.expandCheckoutOfflineHint.classList.toggle("hidden", online);
    dom.expandCheckoutSubmitBtn.disabled = !online
      || dom.expandCheckoutPicker.classList.contains("hidden")
      || Boolean(dom.expandCheckoutSubmitBtn.dataset.origHtml);
  }

  function showExpandCheckoutError(err) {
    const message = err.message || "未知错误";
    const conflict = err.status === 409 || err.code === "CONFLICT";
    let title = "无法扩展签出范围";
    let hint = "请根据提示调整所选图层或权限后再试。";
    if (conflict && /工作副本基线|基线落后/.test(message)) {
      title = "工作副本基线落后";
      hint = "目标图层在主线已有更新。请先基于最新版本重新签出，或与协作者协调后再合并。";
    } else if (conflict && /已由|占用|持有/.test(message)) {
      title = "签出范围冲突";
      hint = "请调整所选范围，或与持有人协调释放签出后再试。";
    } else if (conflict) {
      title = "签出范围冲突";
      hint = "请重新打开弹窗，查看最新图层和签出状态后再试。";
    } else if (err.code === "RHINO_OFFLINE" || err.status === 503) {
      title = "Rhino 8 当前离线";
      hint = "请连接 Rhino 8 后重试。";
    }
    dom.expandCheckoutErrorTitle.textContent = title;
    dom.expandCheckoutErrorMessage.textContent = message;
    dom.expandCheckoutErrorHint.textContent = hint;
    dom.expandCheckoutErrorBox.classList.toggle("alert-amber", conflict || err.status === 400);
    dom.expandCheckoutErrorBox.classList.remove("hidden");
    dom.expandCheckoutErrorBox.scrollIntoView({ block: "nearest" });
  }

  async function openExpandCheckoutModal({ modelPath, modelName, checkout }) {
    if (!state.wsRoot || !state.health.rhino_online) return;
    const target = { ws: state.wsRoot, modelPath, modelName, checkout };
    state.modalContext.expandCheckoutTarget = target;
    dom.expandCheckoutSummary.innerHTML = renderCheckoutSummary(target);
    dom.expandCheckoutLayerList.replaceChildren();
    dom.expandCheckoutStructureInput.checked = false;
    dom.expandCheckoutPicker.classList.add("hidden");
    dom.expandCheckoutErrorBox.classList.add("hidden");
    dom.expandCheckoutLoading.classList.remove("hidden");
    syncExpandCheckoutControls();
    openModal("expandCheckoutModal");
    dom.expandCheckoutModalTitle.focus();

    try {
      const detail = await apiRequest(`/api/ws/model/detail?ws=${encodeURIComponent(target.ws)}&path=${encodeURIComponent(modelPath)}`);
      if (state.modalContext.expandCheckoutTarget !== target) return;
      if (detail.status_error) throw new Error(detail.status_error);
      const checkouts = detail.status?.checkouts || [];
      const current = checkouts.find((item) => item.checkout_id === checkout.checkout_id);
      if (!current) throw new Error("此签出已结束。请关闭弹窗并刷新签出列表。");
      target.checkout = current;
      dom.expandCheckoutSummary.innerHTML = renderCheckoutSummary(target);
      const locks = getCheckoutLocks(checkouts);
      const layers = await loadLatestVersionLayers(detail, target.ws);
      if (state.modalContext.expandCheckoutTarget !== target) return;
      renderCheckoutLayerOptions(dom.expandCheckoutLayerList, layers || [], locks, current.checkout_id);
      renderCheckoutStructureOption(dom.expandCheckoutStructureInput, dom.expandCheckoutStructureBadge, locks.structure, current.checkout_id);
      dom.expandCheckoutPicker.classList.remove("hidden");
    } catch (err) {
      if (state.modalContext.expandCheckoutTarget === target) {
        showExpandCheckoutError(err);
        dom.expandCheckoutErrorHint.textContent = "请关闭弹窗并刷新签出列表后再试。";
      }
    } finally {
      if (state.modalContext.expandCheckoutTarget === target) {
        dom.expandCheckoutLoading.classList.add("hidden");
        syncExpandCheckoutControls();
      }
    }
  }

  async function refreshCheckoutViews(ws, path, detail) {
    if (state.wsRoot !== ws) return;
    if (state.filesLevel === "detail" && state.detailPath === path) {
      if (detail) {
        state.detailData = detail;
        renderTrackedModelDetail(detail);
      } else if (state.activeTab === "files") {
        await refreshCurrentDetail();
      }
    } else if (state.filesLevel === "directory" && state.activeTab === "files") {
      await loadDirectory(state.dirPath);
    }
    if (state.activeTab === "checkouts") await loadAllCheckoutsView({ silent: true });
  }

  function openCheckinModal(target) {
    state.modalContext.checkinTarget = target;
    state.modalContext.checkinRequestId = makeUuid();
    const ck = target.checkout;
    dom.checkinTargetSummary.innerHTML = renderCheckoutSummary(target, true);
    dom.checkinMessageInput.value = "";
    dom.checkinErrorBox.classList.add("hidden");
    dom.checkinOpenCopyBtn.disabled = !state.health.rhino_online || !ck.work_copy;
    openModal("checkinModal");
    dom.checkinMessageInput.focus();
  }

  function showStructuredCheckinError(err) {
    const msg = stripGuidNoise(err.message || "未知错误");
    let title = "签入未通过";
    let hint = "请根据上述提示检查工作副本后再试。";

    if (err.code === "RHINO_OFFLINE" || err.status === 503) {
      title = "Rhino 8 当前离线";
      hint = "请先启动 Rhino 8 并确保顶部显示已连接后再试。";
    } else if (msg.includes("三方冲突") || msg.includes("冲突")) {
      title = "检测到版本冲突，无法直接合并";
      hint = "当前基线之后已有冲突改动，请核对最新版本或协调同图层修改后再处理。";
    } else if (msg.includes("阻断") || msg.includes("超出") || msg.includes("波及") || msg.includes("未签出")) {
      title = "检测到越界修改或共用图块波及，已阻断签入";
      hint = "请点击左下角「在 Rhino 打开副本」检查是否误动了非签出图层或共用图块，撤销越界修改后再重新签入。";
    }

    const lines = msg.split(/[\n；;]+/).map((s) => s.trim()).filter(Boolean);
    dom.checkinErrorTitle.textContent = title;
    dom.checkinErrorList.innerHTML = (lines.length ? lines : [msg]).map((l) => `<li>${escapeHtml(l)}</li>`).join("");
    dom.checkinErrorHint.textContent = hint;
    dom.checkinErrorBox.classList.remove("hidden");
  }

  function openReleaseModal(target) {
    state.modalContext.releaseTarget = target;
    const ck = target.checkout;
    const scope = getCheckoutScopeItems(ck).map(checkoutScopeItemLabel).join("、");
    dom.releaseConfirmDesc.textContent = `确认撤销「${ck.owner}」对「${target.modelName}」的签出（${scope}）吗？`;
    openModal("releaseModal");
  }

  async function openMilestoneModal() {
    if (!state.wsRoot) return;
    dom.msNameInput.value = "";
    dom.msNoteInput.value = "";
    dom.msOwnerInput.value = getRememberedOwner();
    dom.msErrorBox.classList.add("hidden");
    document.querySelectorAll(".ms-zone-checkbox").forEach((cb) => {
      cb.checked = true;
    });
    state.msAutoRecordUserTouched = false;
    dom.msAutoRecordDirty.checked = state.health.rhino_online;
    dom.msDirtySummaryBox.classList.add("hidden");
    openModal("milestoneModal");
    dom.msNameInput.focus();

    // 扫描有未提交修改的受管模型与受管脚本
    try {
      const [models, scripts] = await Promise.all([
        collectWorkspaceModels(),
        collectWorkspaceScripts(),
      ]);
      state.dirtyModelsCache = models.filter((m) => m.model_info && m.model_info.dirty);
      state.dirtyScriptsCache = scripts.filter((s) => s.script_info && s.script_info.dirty);
      if (!state.msAutoRecordUserTouched) {
        // 仅当存在未提交修改的 .3dm 模型且 Rhino 离线时默认取消勾选；受管脚本离线即可自动提交
        dom.msAutoRecordDirty.checked =
          state.health.rhino_online ||
          (state.dirtyModelsCache.length === 0 && state.dirtyScriptsCache.length > 0);
      }
      updateMilestoneDirtyNotice();
    } catch (_) {
      state.dirtyModelsCache = [];
      state.dirtyScriptsCache = [];
      updateMilestoneDirtyNotice();
    }
  }

  function updateMilestoneDirtyNotice() {
    const dirtyModels = state.dirtyModelsCache || [];
    const dirtyScripts = state.dirtyScriptsCache || [];
    const totalDirty = dirtyModels.length + dirtyScripts.length;
    if (totalDirty === 0) {
      dom.msDirtySummaryBox.classList.add("hidden");
      return;
    }
    dom.msDirtySummaryBox.classList.remove("hidden");
    dom.msDirtyCountPill.textContent = `${totalDirty} 个`;
    const itemsHtml = [
      ...dirtyModels.map(
        (m) =>
          `<li>[模型] ${escapeHtml(m.name)}（当前最新版 ${escapeHtml((m.model_info && m.model_info.head) || "v1")}，有未提交修改）</li>`
      ),
      ...dirtyScripts.map(
        (s) =>
          `<li>[脚本] ${escapeHtml(s.name)}（当前最新版 ${escapeHtml((s.script_info && s.script_info.head) || "v1")}，有未提交修改 · 可离线自动提交）</li>`
      ),
    ];
    dom.msDirtyList.innerHTML = itemsHtml.join("");
    const online = state.health.rhino_online;
    // 仅当存在未提交修改的 .3dm 模型且 Rhino 离线时才提示离线受限
    dom.msDirtyOfflineNote.classList.toggle(
      "hidden",
      online || dirtyModels.length === 0 || !dom.msAutoRecordDirty.checked
    );
  }

  async function refreshCurrentDetail() {
    if (state.filesLevel === "detail" && state.detailPath) {
      await openFileDetail(state.detailPath, state.detailKind);
    }
  }

export {
  closeAllModals, closeModal, openApplyRestoreModal, openCheckinModal, openDiscardRestoreModal,
  openExpandCheckoutModal, openLightbox, openMilestoneModal, openMkdirModal, openRecordModal,
  openReleaseModal, refreshCheckoutViews, refreshCurrentDetail, showExpandCheckoutError,
  showStructuredCheckinError, syncExpandCheckoutControls, updateMilestoneDirtyNotice,
};
