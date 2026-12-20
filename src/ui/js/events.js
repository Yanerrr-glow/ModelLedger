import {
  apiRequest, openPathInRhino, openScriptInGh, openTrackedVersionInRhino, pickLocalPath,
  setButtonBusy,
} from "./api.js";
import { loadMilestonesView } from "./archive.js";
import { bindIssueEvents, loadIssues } from "./issues.js";
import { openFileDetail, updateTextViewerBody } from "./file-detail.js";
import {
  closeAllModals, closeModal, openLightbox, openMilestoneModal, openMkdirModal, openRecordModal,
  refreshCheckoutViews, refreshCurrentDetail, showExpandCheckoutError, showStructuredCheckinError,
  syncExpandCheckoutControls, updateMilestoneDirtyNotice,
} from "./modals.js";
import {
  loadAllCheckoutsView, renderCheckoutInputMode, renderModelCheckoutsPane, selectedCheckoutLayers,
} from "./model-checkout.js";
import {
  pairKey, renderDiffAndPreview, resetModelCompare, runCompareLayers, stageRestoreCurrentLayer,
} from "./model-compare.js";
import {
  buildLayerIndexes, getSelectedTrackedVersion, renderModelDetail, renderModelSubtabVisibility,
  renderPendingRestoresBanner, renderTrackedModelDetail,
} from "./model-detail.js";
import {
  normalizeScriptDiffParam, renderScriptDiffView, runScriptDiff, runScriptRestorePreview,
  stageScriptRestore, syncScriptRestoreModeUI, updateScriptRestorePlanBar,
} from "./script-compare.js";
import {
  getSelectedTrackedScriptVersion, renderScriptDetail, renderScriptDetailOnlineState,
  renderScriptParametersTable, renderScriptPendingRestoresBanner, renderScriptSubtabVisibility,
  renderTrackedScriptDetail, renderTrackedScriptSelectedVersion,
} from "./script-detail.js";
import { dom, rememberOwner, saveDirViewMode, state } from "./state.js";
import {
  baseName, copyText, makeUuid, parentRelPath, previewUrlForScriptVersion, previewUrlForVersion,
  rawFileUrl, shortRhinoVersion, showToast,
} from "./utils.js";
import { autoExpandPreviewFolders, loadDirectory, renderDirectoryView } from "./workspace-tree.js";
import {
  initWorkspace, loadHealth, openWorkspace, renderTopbarNavigation, renderWelcomeView,
  updateVisibleViews,
} from "./workspace.js";

  // ==================== 事件绑定 ====================
  function bindEvents() {
    bindIssueEvents();
    // 顶部栏导航
    const openLauncher = () => {
      state.view = "welcome";
      updateVisibleViews();
      renderWelcomeView();
      loadHealth({ silent: true });
    };

    dom.brandHomeBtn.addEventListener("click", openLauncher);
    dom.projectTitleBtn.addEventListener("click", () => {
      if (!state.workspace) return;
      state.view = "workspace";
      state.activeTab = state.workspace.issues_only ? "issues" : "files";
      updateVisibleViews();
      if (state.workspace.issues_only) loadIssues();
      else loadDirectory("");
    });
    dom.switchProjectBtn.addEventListener("click", () => {
      if (state.view === "welcome" && state.workspace) {
        state.view = "workspace";
        updateVisibleViews();
      } else {
        openLauncher();
      }
    });
    dom.backToWorkspaceBtn.addEventListener("click", () => {
      if (!state.workspace) return;
      state.view = "workspace";
      updateVisibleViews();
    });

    // 中央 3 分段标签切换
    document.querySelectorAll(".segmented-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextTab = btn.dataset.tab;
        if (!nextTab) return;
        state.activeTab = nextTab;
        updateVisibleViews();
        if (nextTab === "files") {
          if (state.filesLevel === "directory") {
            loadDirectory(state.dirPath, { silent: true });
          }
        } else if (nextTab === "milestones") {
          loadMilestonesView();
        } else if (nextTab === "checkouts") {
          loadAllCheckoutsView();
        } else if (nextTab === "issues") {
          loadIssues();
        }
      });
    });

    // 顶部 & 归档页：创建阶段归档按钮
    dom.topPackageMilestoneBtn.addEventListener("click", openMilestoneModal);
    dom.milestonesCreateBtn.addEventListener("click", openMilestoneModal);
    dom.refreshMilestonesBtn.addEventListener("click", () => loadMilestonesView());
    dom.refreshAllCheckoutsBtn.addEventListener("click", () => loadAllCheckoutsView());

    // Rhino 状态浮层
    async function syncAutoRecord(enabled) {
      const button = dom.autoRecordSwitch;
      if (button.getAttribute("aria-busy") === "true") return;
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      dom.autoRecordState.textContent = enabled === undefined ? "读取中" : "保存中";
      try {
        const options = enabled === undefined ? {} : { method: "POST", body: { enabled } };
        const saved = await apiRequest("/api/config/rhino-auto-record", options);
        button.setAttribute("aria-checked", String(saved.enabled));
        dom.autoRecordState.textContent = saved.enabled ? "已开启" : "已关闭";
        button.disabled = false;
        if (enabled !== undefined) {
          showToast(saved.enabled ? "ModelLedger 将从下次编辑起接管 Agent 编辑" : "已停止接管 Agent 编辑，已有恢复点保留", "ok");
        }
      } catch (err) {
        dom.autoRecordState.textContent = "请重新打开面板";
        showToast(err.message, "error");
      } finally {
        button.removeAttribute("aria-busy");
      }
    }

    dom.autoRecordSwitch.addEventListener("click", () => {
      syncAutoRecord(dom.autoRecordSwitch.getAttribute("aria-checked") !== "true");
    });
    dom.rhinoStatusBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = dom.rhinoPopover.classList.contains("hidden");
      dom.rhinoPopover.classList.toggle("hidden", !willOpen);
      dom.rhinoStatusBtn.setAttribute("aria-expanded", willOpen ? "true" : "false");
      if (willOpen) syncAutoRecord();
    });

    document.addEventListener("click", (e) => {
      const settings = document.getElementById("tmHistorySettings");
      if (settings.open && !settings.contains(e.target)) settings.open = false;
      if (!dom.rhinoPopover.classList.contains("hidden")) {
        if (!dom.rhinoPopover.contains(e.target) && !dom.rhinoStatusBtn.contains(e.target)) {
          dom.rhinoPopover.classList.add("hidden");
          dom.rhinoStatusBtn.setAttribute("aria-expanded", "false");
        }
      }
    });

    const retryHealth = async (event) => {
      const button = event.currentTarget;
      setButtonBusy(button, true, "检测中…");
      try {
        await loadHealth();
        // Rhino 刚启动时首次响应较慢，端口已开就再等几次，不让用户重复点击。
        for (let i = 0; i < 5 && state.health.rhino_listening; i += 1) {
          await new Promise((resolve) => setTimeout(resolve, 800));
          await loadHealth({ silent: true });
        }
      } finally {
        setButtonBusy(button, false);
      }
      showToast(
        state.health.rhino_online
          ? `已检测到 ${shortRhinoVersion(state.health.rhino_version)}`
          : state.health.rhino_timed_out ? "Rhino 响应超时，请重新检测"
          : state.health.rhino_listening ? "Rhino 暂时没有响应，会继续自动重试" : "Rhino 8 仍处于离线状态",
        state.health.rhino_online ? "ok" : "info"
      );
      if (state.health.rhino_online && state.filesLevel === "detail" && state.modelSubtab === "compare"
          && dom.compareNewSelect.value === "working") {
        runCompareLayers({ silent: true });
      }
    };
    dom.refreshHealthBtn.addEventListener("click", retryHealth);
    dom.filesBannerRetryBtn.addEventListener("click", retryHealth);

    // 欢迎页表单
    dom.refreshRecentBtn.addEventListener("click", () => loadHealth());
    dom.pickOpenWsBtn.addEventListener("click", () => pickLocalPath("folder", dom.openWsPathInput, dom.pickOpenWsBtn));
    dom.pickInitWsRootBtn.addEventListener("click", () => pickLocalPath("folder", dom.initWsRootInput, dom.pickInitWsRootBtn));

    dom.openWsForm.addEventListener("submit", (e) => {
      e.preventDefault();
      openWorkspace(dom.openWsPathInput.value, dom.openWsSubmitBtn);
    });

    dom.initWsForm.addEventListener("submit", (e) => {
      e.preventDefault();
      initWorkspace(
        dom.initWsRootInput.value,
        dom.initWsNameInput.value.trim(),
        dom.initWsCreateZones.checked,
        dom.initWsSubmitBtn
      );
    });

    // 目录工具条
    dom.dirViewListBtn.addEventListener("click", () => {
      state.dirViewMode = "list";
      saveDirViewMode("list");
      renderDirectoryView();
      if (state.dirTree) autoExpandPreviewFolders(state.dirTree, state.dirLoadSeq);
    });
    dom.dirViewGalleryBtn.addEventListener("click", () => {
      state.dirViewMode = "gallery";
      saveDirViewMode("gallery");
      renderDirectoryView();
    });
    dom.openMkdirModalBtn.addEventListener("click", openMkdirModal);
    dom.refreshDirBtn.addEventListener("click", () => loadDirectory(state.dirPath));
    dom.openReadmeDetailBtn.addEventListener("click", () => {
      if (state.dirTree && state.dirTree.readme && state.dirTree.readme.rel_path) {
        openFileDetail(state.dirTree.readme.rel_path, "text");
      }
    });

    // 文件详情顶部导航
    dom.detailBackToDirBtn.addEventListener("click", () => {
      loadDirectory(parentRelPath(state.detailPath));
    });
    dom.refreshDetailBtn.addEventListener("click", () => refreshCurrentDetail());

    // Case A：受管模型按钮
    dom.tmOpenRhinoBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.abs_path) {
        openPathInRhino(state.detailData.abs_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.tmRecordBtn.addEventListener("click", () => openRecordModal("model"));

    document.querySelectorAll("[data-model-subtab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.modelSubtab;
        if (!next) return;
        state.modelSubtab = next;
        renderModelSubtabVisibility();
        if (next === "checkouts" && state.detailData?.tracked) renderModelCheckoutsPane(state.detailData);
        if (next === "compare") {
          const curKey = pairKey(state.detailPath, dom.compareOldSelect.value, dom.compareNewSelect.value);
          if (state.compare.loadedPairKey !== curKey) {
            runCompareLayers({ silent: true });
          }
        }
      });
    });

    dom.tmBuildLayerIndexBtn.addEventListener("click", () => buildLayerIndexes(false));
    dom.tmBuildMissingIndexesBtn.addEventListener("click", () => buildLayerIndexes(true));

    dom.tmLargePreviewStage.addEventListener("click", () => {
      const v = getSelectedTrackedVersion(state.detailData);
      const url = previewUrlForVersion(state.detailData, v);
      if (url) openLightbox(url, `${v.version_id} — ${v.message || "模型预览"}`);
    });

    dom.tmOpenVersionRhinoBtn.addEventListener("click", (e) => {
      const v = getSelectedTrackedVersion(state.detailData);
      if (v) openTrackedVersionInRhino(state.detailData, v.version_id, e.currentTarget);
    });

    dom.tmUseAsRestoreSourceBtn.addEventListener("click", () => {
      const v = getSelectedTrackedVersion(state.detailData);
      if (!v) return;
      dom.compareOldSelect.value = v.version_id;
      dom.compareNewSelect.value = "working";
      state.modelSubtab = "compare";
      renderModelSubtabVisibility();
      runCompareLayers();
    });

    // 图层对比
    dom.runCompareLayersBtn.addEventListener("click", () => runCompareLayers());
    dom.compareOldSelect.addEventListener("change", () => runCompareLayers());
    dom.compareNewSelect.addEventListener("change", () => runCompareLayers());
    dom.filterAllBtn.addEventListener("click", () => {
      state.compare.filterChangedOnly = false;
      renderDiffAndPreview();
    });
    dom.filterChangedBtn.addEventListener("click", () => {
      state.compare.filterChangedOnly = true;
      renderDiffAndPreview();
    });
    dom.stageRestoreBtn.addEventListener("click", stageRestoreCurrentLayer);

    // 模型内签出表单
    dom.tmToggleCustomLayerBtn.addEventListener("click", () => {
      state.modelCheckoutCustomMode = !state.modelCheckoutCustomMode;
      renderCheckoutInputMode();
      if (state.modelCheckoutCustomMode) dom.tmCheckoutLayerCustomInput.focus();
    });
    document.querySelectorAll("[data-owner-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        dom.tmCheckoutOwnerInput.value = btn.dataset.ownerPreset || "";
      });
    });
    dom.tmCheckoutForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const { wsRoot: ws, detailPath: path } = state;
      if (!ws || !path || dom.tmCheckoutSubmitBtn.disabled) return;
      const containers = state.modelCheckoutCustomMode
        ? [...new Set(dom.tmCheckoutLayerCustomInput.value.split(/[,，、\r\n]+/).map((part) => part.trim()).filter(Boolean))]
        : selectedCheckoutLayers(dom.tmCheckoutLayerList);
      const includeStructure = !dom.tmCheckoutStructureInput.disabled && dom.tmCheckoutStructureInput.checked;
      const owner = dom.tmCheckoutOwnerInput.value.trim();
      if (!containers.length && !includeStructure) {
        showToast("请至少选择或输入一个图层，或勾选图层结构权限。", "error");
        return;
      }
      if (!owner) {
        showToast("请输入操作者名称", "error");
        return;
      }
      rememberOwner(owner);
      setButtonBusy(dom.tmCheckoutSubmitBtn, true, "正在生成工作副本…");
      try {
        const res = await apiRequest("/api/ws/model/checkout", {
          method: "POST",
          body: { ws, path, owner, containers, include_structure: includeStructure },
        });
        if (state.wsRoot === ws && state.detailPath === path) {
          dom.tmCheckoutLayerList.querySelectorAll("input:checked").forEach((input) => { input.checked = false; });
          dom.tmCheckoutLayerCustomInput.value = "";
          dom.tmCheckoutStructureInput.checked = false;
        }
        showToast(`已由 ${owner} 签出所选范围并生成工作副本`, "ok");
        await refreshCheckoutViews(ws, path, res.detail);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.tmCheckoutSubmitBtn, false);
        dom.tmCheckoutSubmitBtn.disabled = !state.health.rhino_online;
      }
    });

    // Case B：未追踪模型纳入版本管理
    dom.utOpenRhinoBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.abs_path) {
        openPathInRhino(state.detailData.abs_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.utTrackForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.wsRoot || !state.detailPath) return;
      const owner = dom.utOwnerInput.value.trim() || "本机设计师";
      const message = dom.utMessageInput.value.trim() || "初始版本";
      rememberOwner(owner);
      if (!state.modalContext.trackRequestId) state.modalContext.trackRequestId = makeUuid();
      setButtonBusy(dom.utTrackSubmitBtn, true, "正在记录第 1 版…");
      try {
        const res = await apiRequest("/api/ws/model/track", {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: state.detailPath,
            owner,
            message,
            request_id: state.modalContext.trackRequestId,
          },
        });
        state.modalContext.trackRequestId = "";
        if (res.detail) {
          state.detailData = res.detail;
          renderModelDetail(res.detail);
        } else {
          await refreshCurrentDetail();
        }
        showToast("已纳入版本管理并创建初始版本 v1", "ok");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.utTrackSubmitBtn, false);
      }
    });

    // Case C：阶段归档模型
    dom.amOpenRhinoBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.abs_path) {
        openPathInRhino(state.detailData.abs_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.amJumpWorkingBtn.addEventListener("click", () => {
      if (state.detailData && state.detailData.source_model_rel_path) {
        openFileDetail(state.detailData.source_model_rel_path, "model");
      }
    });
    dom.amPreviewStage.addEventListener("click", () => {
      if (state.detailData && state.detailData.archived_preview_url) {
        openLightbox(state.detailData.archived_preview_url, `${state.detailData.name} — 封存预览`);
      }
    });

    // Case D：分区外模型
    dom.omOpenRhinoBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.abs_path) {
        openPathInRhino(state.detailData.abs_path, state.detailData.name, e.currentTarget);
      }
    });

    // Case S1：已纳管 Grasshopper 脚本
    dom.tsOpenGhBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.rel_path) {
        openScriptInGh(state.detailData.rel_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.tsRecordBtn.addEventListener("click", () => openRecordModal("script"));

    document.querySelectorAll("[data-script-subtab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.scriptSubtab;
        if (!next) return;
        state.script.subtab = next;
        renderScriptSubtabVisibility();
        if (next === "compare") {
          const curKey = pairKey(
            state.detailPath,
            dom.scriptCompareOldSelect.value,
            dom.scriptCompareNewSelect.value
          );
          if (state.script.loadedPairKey !== curKey) {
            runScriptDiff({ silent: true });
          }
        }
      });
    });

    dom.tsLargePreviewStage.addEventListener("click", () => {
      const v = getSelectedTrackedScriptVersion(state.detailData);
      const url = previewUrlForScriptVersion(state.detailData, v);
      if (url) openLightbox(url, `${v.version_id} — ${v.message || "画布拓扑预览"}`);
    });

    dom.tsUseAsRestoreSourceBtn.addEventListener("click", () => {
      const v = getSelectedTrackedScriptVersion(state.detailData);
      if (!v) return;
      dom.scriptCompareOldSelect.value = v.version_id;
      dom.scriptCompareNewSelect.value = "working";
      state.script.oldVersion = v.version_id;
      state.script.newVersion = "working";
      state.script.subtab = "compare";
      renderScriptSubtabVisibility();
      runScriptDiff();
    });

    dom.tsSourceSnapshotBtn.addEventListener("click", () => {
      state.script.paramSource = "snapshot";
      if (state.detailData) renderTrackedScriptSelectedVersion(state.detailData);
    });
    dom.tsSourceWorkingBtn.addEventListener("click", () => {
      state.script.paramSource = "working";
      if (state.detailData) renderTrackedScriptSelectedVersion(state.detailData);
    });
    dom.tsParamFilterBtn.addEventListener("click", () => {
      state.script.showAllParams = !state.script.showAllParams;
      if (state.detailData) renderTrackedScriptSelectedVersion(state.detailData);
    });

    // 脚本对比与局部恢复
    dom.runScriptDiffBtn.addEventListener("click", () => runScriptDiff());
    dom.scriptCompareOldSelect.addEventListener("change", () => runScriptDiff());
    dom.scriptCompareNewSelect.addEventListener("change", () => runScriptDiff());

    dom.scriptDiffFilterSmartBtn.addEventListener("click", () => {
      state.script.diffFilter = "smart";
      renderScriptDiffView();
    });
    dom.scriptDiffFilterChangedBtn.addEventListener("click", () => {
      state.script.diffFilter = "changed";
      renderScriptDiffView();
    });
    dom.scriptDiffFilterAllBtn.addEventListener("click", () => {
      state.script.diffFilter = "all";
      renderScriptDiffView();
    });

    dom.scriptDiffSelectAllCb.addEventListener("change", () => {
      if (!state.script.diff) return;
      const normParams = (Array.isArray(state.script.diff.parameters) ? state.script.diff.parameters : []).map(
        normalizeScriptDiffParam
      );
      if (dom.scriptDiffSelectAllCb.checked) {
        state.script.selectedParamGuids = new Set(normParams.filter((p) => p.restorable).map((p) => p.guid));
      } else {
        state.script.selectedParamGuids = new Set();
      }
      state.script.restorePreview = null;
      dom.scriptRestorePreviewBox.classList.add("hidden");
      renderScriptDiffView();
    });

    const handleScriptRestoreModeChange = (mode) => {
      state.script.restoreMode = mode;
      state.script.restorePreview = null;
      dom.scriptRestorePreviewBox.classList.add("hidden");
      syncScriptRestoreModeUI();
      updateScriptRestorePlanBar();
    };
    dom.scriptRestoreModeParams.addEventListener("change", () => {
      if (dom.scriptRestoreModeParams.checked) handleScriptRestoreModeChange("params");
    });
    dom.scriptRestoreModeFull.addEventListener("change", () => {
      if (dom.scriptRestoreModeFull.checked) handleScriptRestoreModeChange("full");
    });

    dom.scriptRestorePreviewBtn.addEventListener("click", runScriptRestorePreview);
    dom.scriptRestoreStageBtn.addEventListener("click", stageScriptRestore);

    // Case S2：未纳管脚本纳入版本管理（完全离线可用）
    dom.utsOpenGhBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.rel_path) {
        openScriptInGh(state.detailData.rel_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.utsParamFilterBtn.addEventListener("click", () => {
      state.script.untrackedShowAllParams = !state.script.untrackedShowAllParams;
      if (state.detailData) {
        renderScriptParametersTable({
          meta: state.detailData.working_summary || {},
          showAll: state.script.untrackedShowAllParams,
          tbody: dom.utsParamTableBody,
          filterBtn: dom.utsParamFilterBtn,
          emptyNote: dom.utsParamEmptyNote,
          emptyNoteText: dom.utsParamEmptyNoteText,
        });
      }
    });
    dom.utsTrackForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.wsRoot || !state.detailPath) return;
      const owner = dom.utsOwnerInput.value.trim() || "本机设计师";
      const message = dom.utsMessageInput.value.trim() || "初始版本";
      rememberOwner(owner);
      if (!state.modalContext.scriptTrackRequestId) state.modalContext.scriptTrackRequestId = makeUuid();
      setButtonBusy(dom.utsTrackSubmitBtn, true, "正在纳入版本管理…");
      try {
        const res = await apiRequest("/api/ws/script/track", {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: state.detailPath,
            owner,
            message,
            request_id: state.modalContext.scriptTrackRequestId,
          },
        });
        state.modalContext.scriptTrackRequestId = "";
        if (res.detail) {
          state.detailData = res.detail;
          renderScriptDetail(res.detail);
        } else {
          await refreshCurrentDetail();
        }
        showToast("脚本已纳入版本管理并创建初始版本 v1", "ok");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.utsTrackSubmitBtn, false);
      }
    });

    // Case S3：阶段归档脚本
    dom.asOpenGhBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.rel_path) {
        openScriptInGh(state.detailData.rel_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.asJumpWorkingBtn.addEventListener("click", () => {
      if (state.detailData && state.detailData.source_script_rel_path) {
        openFileDetail(state.detailData.source_script_rel_path, "script");
      }
    });
    dom.asPreviewStage.addEventListener("click", () => {
      if (state.detailData && state.detailData.archived_preview_url) {
        openLightbox(state.detailData.archived_preview_url, `${state.detailData.name} — 封存画布预览`);
      }
    });
    dom.asParamFilterBtn.addEventListener("click", () => {
      state.script.archivedShowAllParams = !state.script.archivedShowAllParams;
      if (state.detailData) {
        const meta = state.detailData.archived_meta || state.detailData.working_summary || {};
        renderScriptParametersTable({
          meta,
          showAll: state.script.archivedShowAllParams,
          tbody: dom.asParamTableBody,
          filterBtn: dom.asParamFilterBtn,
          emptyNote: dom.asParamEmptyNote,
          emptyNoteText: dom.asParamEmptyNoteText,
        });
      }
    });

    // Case S4：分区外脚本
    dom.osOpenGhBtn.addEventListener("click", (e) => {
      if (state.detailData && state.detailData.rel_path) {
        openScriptInGh(state.detailData.rel_path, state.detailData.name, e.currentTarget);
      }
    });
    dom.osParamFilterBtn.addEventListener("click", () => {
      state.script.outsideShowAllParams = !state.script.outsideShowAllParams;
      if (state.detailData) {
        renderScriptParametersTable({
          meta: state.detailData.working_summary || {},
          showAll: state.script.outsideShowAllParams,
          tbody: dom.osParamTableBody,
          filterBtn: dom.osParamFilterBtn,
          emptyNote: dom.osParamEmptyNote,
          emptyNoteText: dom.osParamEmptyNoteText,
        });
      }
    });

    // Case E：图片详情
    dom.imgViewerStage.addEventListener("click", () => {
      if (state.detailPath) {
        openLightbox(rawFileUrl(state.detailPath), baseName(state.detailPath));
      }
    });
    dom.imgPrevBtn.addEventListener("click", () => {
      const idx = state.imageSiblings.findIndex((s) => s.rel_path === state.detailPath);
      if (idx > 0) {
        const target = state.imageSiblings[idx - 1];
        openFileDetail(target.rel_path, "image", target);
      }
    });
    dom.imgNextBtn.addEventListener("click", () => {
      const idx = state.imageSiblings.findIndex((s) => s.rel_path === state.detailPath);
      if (idx >= 0 && idx < state.imageSiblings.length - 1) {
        const target = state.imageSiblings[idx + 1];
        openFileDetail(target.rel_path, "image", target);
      }
    });

    // Case F：文本详情
    dom.txtModeRenderedBtn.addEventListener("click", () => {
      state.textViewMode = "rendered";
      updateTextViewerBody();
    });
    dom.txtModeRawBtn.addEventListener("click", () => {
      state.textViewMode = "raw";
      updateTextViewerBody();
    });
    dom.txtCopyBtn.addEventListener("click", () => {
      if (state.detailData && state.detailData.content != null) {
        copyText(state.detailData.content, "文本内容");
      }
    });

    // 弹窗提交：新建子文件夹
    dom.mkdirForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = dom.mkdirNameInput.value.trim();
      if (!name) {
        showToast("请输入文件夹名称", "error");
        return;
      }
      setButtonBusy(dom.mkdirSubmitBtn, true, "创建中…");
      try {
        await apiRequest("/api/ws/mkdir", {
          method: "POST",
          body: { ws: state.wsRoot, parent: state.dirPath || "", name },
        });
        closeModal("mkdirModal");
        showToast(`已创建文件夹「${name}」`, "ok");
        await loadDirectory(state.dirPath, { silent: true });
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.mkdirSubmitBtn, false);
      }
    });

    // 弹窗提交：提交版本（支持受管模型与受管脚本）
    dom.recordForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const owner = dom.recordOwnerInput.value.trim() || "本机设计师";
      const message = dom.recordMessageInput.value.trim();
      if (!message) {
        showToast("请填写一句版本备注", "error");
        return;
      }
      rememberOwner(owner);
      const isScript = state.modalContext.recordKind === "script";
      dom.recordErrorBox.classList.add("hidden");
      setButtonBusy(dom.recordSubmitBtn, true, "正在提交版本并生成预览…");
      try {
        const endpoint = isScript ? "/api/ws/script/record" : "/api/ws/model/record";
        const res = await apiRequest(endpoint, {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: state.detailPath,
            owner,
            message,
            request_id: state.modalContext.recordRequestId,
          },
        });
        if (isScript) {
          state.script.diffCache.clear();
          state.script.loadedPairKey = "";
          closeModal("recordModal");
          if (res.detail) {
            state.detailData = res.detail;
            if (res.detail.status && res.detail.status.head) {
              state.script.selectedVersionId = res.detail.status.head;
            }
            renderTrackedScriptDetail(res.detail);
          } else {
            await refreshCurrentDetail();
          }
        } else {
          resetModelCompare();
          closeModal("recordModal");
          if (res.detail) {
            state.detailData = res.detail;
            if (res.detail.status && res.detail.status.head) {
              state.selectedVersionId = res.detail.status.head;
            }
            renderTrackedModelDetail(res.detail);
          } else {
            await refreshCurrentDetail();
          }
        }
        const verId = (res.version && res.version.version_id) || (res.detail && res.detail.status && res.detail.status.head) || "";
        showToast(`已提交新版本 ${verId}`, "ok");
      } catch (err) {
        dom.recordErrorTitle.textContent = err.code === "RHINO_OFFLINE" ? "Rhino 8 未连接" : "提交未成功";
        dom.recordErrorMsg.textContent = err.message;
        dom.recordErrorBox.classList.remove("hidden");
      } finally {
        setButtonBusy(dom.recordSubmitBtn, false);
      }
    });

    // 弹窗提交：应用局部恢复确认副本（支持受管模型与受管脚本）
    dom.applyRestoreForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const target = state.modalContext.applyRestoreTarget;
      if (!target) return;
      const isScript = target.kind === "script";
      const owner = dom.applyRestoreOwnerInput.value.trim() || "本机设计师";
      rememberOwner(owner);
      setButtonBusy(dom.confirmApplyRestoreBtn, true, "正在安全应用…");
      try {
        const endpoint = isScript ? "/api/ws/script/restore/apply" : "/api/ws/model/restore/apply";
        const res = await apiRequest(endpoint, {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: target.detail.rel_path,
            restore_id: target.pr.restore_id,
            owner,
          },
        });
        if (isScript) {
          state.script.diffCache.clear();
          state.script.loadedPairKey = "";
          state.script.restorePreview = null;
          dom.scriptRestorePreviewBox.classList.add("hidden");
          closeModal("applyRestoreModal");
          if (res.detail) {
            state.detailData = res.detail;
            if (res.new_version) state.script.selectedVersionId = res.new_version;
            renderTrackedScriptDetail(res.detail);
          } else {
            await refreshCurrentDetail();
          }
        } else {
          resetModelCompare();
          closeModal("applyRestoreModal");
          if (res.detail) {
            state.detailData = res.detail;
            if (res.new_version) state.selectedVersionId = res.new_version;
            renderTrackedModelDetail(res.detail);
          } else {
            await refreshCurrentDetail();
          }
        }
        const fmtVerId = (v) => (typeof v === "string" ? v : v && v.version_id ? String(v.version_id) : "");
        const backupId = fmtVerId(res.backup_version);
        const newId = fmtVerId(res.new_version);
        const backupNote = backupId ? `（原未提交改动已自动备份为 ${backupId}）` : "";
        showToast(`恢复副本已安全应用到原文件${newId ? `，新版本 ${newId}` : ""}${backupNote}`, "ok");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.confirmApplyRestoreBtn, false);
      }
    });

    // 弹窗提交：放弃局部恢复确认副本（支持受管模型与受管脚本）
    dom.confirmDiscardRestoreBtn.addEventListener("click", async () => {
      const target = state.modalContext.discardRestoreTarget;
      if (!target) return;
      const isScript = target.kind === "script";
      setButtonBusy(dom.confirmDiscardRestoreBtn, true, "正在放弃…");
      try {
        const endpoint = isScript ? "/api/ws/script/restore/discard" : "/api/ws/model/restore/discard";
        const res = await apiRequest(endpoint, {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: target.detail.rel_path,
            restore_id: target.pr.restore_id,
          },
        });
        closeModal("discardRestoreModal");
        if (res.detail) {
          state.detailData = res.detail;
          if (isScript) {
            renderScriptPendingRestoresBanner(res.detail);
            renderScriptDetailOnlineState();
          } else {
            renderPendingRestoresBanner(res.detail);
          }
        } else {
          await refreshCurrentDetail();
        }
        showToast("已放弃恢复确认副本", "ok");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.confirmDiscardRestoreBtn, false);
      }
    });

    // 弹窗提交：扩展签出范围
    dom.expandCheckoutForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const target = state.modalContext.expandCheckoutTarget;
      if (!target || dom.expandCheckoutSubmitBtn.disabled) return;
      const containers = selectedCheckoutLayers(dom.expandCheckoutLayerList);
      const includeStructure = !dom.expandCheckoutStructureInput.disabled && dom.expandCheckoutStructureInput.checked;
      if (!containers.length && !includeStructure) {
        showExpandCheckoutError({ status: 400, message: "请至少选择一个可追加的图层或勾选图层结构权限。" });
        return;
      }
      const { ws, modelPath: path, checkout } = target;
      dom.expandCheckoutErrorBox.classList.add("hidden");
      dom.expandCheckoutPicker.disabled = true;
      setButtonBusy(dom.expandCheckoutSubmitBtn, true, "正在扩展范围…");
      let result;
      try {
        result = await apiRequest("/api/ws/model/expand-checkout", {
          method: "POST",
          body: { ws, path, checkout_id: checkout.checkout_id, owner: checkout.owner, containers, include_structure: includeStructure },
        });
      } catch (err) {
        showExpandCheckoutError(err);
        return;
      } finally {
        dom.expandCheckoutPicker.disabled = false;
        setButtonBusy(dom.expandCheckoutSubmitBtn, false);
        syncExpandCheckoutControls();
      }
      closeModal("expandCheckoutModal");
      showToast("已扩展签出范围", "ok");
      await refreshCheckoutViews(ws, path, result.detail);
    });

    // 弹窗提交：签入工作副本
    dom.checkinOpenCopyBtn.addEventListener("click", (e) => {
      const target = state.modalContext.checkinTarget;
      if (target && target.checkout && target.checkout.work_copy) {
        openPathInRhino(target.checkout.work_copy, `${target.modelName} 工作副本`, e.currentTarget);
      }
    });

    dom.checkinForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const target = state.modalContext.checkinTarget;
      if (!target) return;
      const message = dom.checkinMessageInput.value.trim();
      if (!message) {
        showToast("请填写本次修改说明", "error");
        return;
      }
      dom.checkinErrorBox.classList.add("hidden");
      setButtonBusy(dom.checkinSubmitBtn, true, "正在校验并合并…");
      try {
        const res = await apiRequest("/api/ws/model/checkin", {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: target.modelPath,
            checkout_id: target.checkout.checkout_id,
            owner: target.checkout.owner,
            message,
            request_id: state.modalContext.checkinRequestId,
          },
        });
        resetModelCompare();
        closeModal("checkinModal");
        showToast(`「${target.modelName}」的工作副本已签入`, "ok");
        if (state.activeTab === "checkouts") {
          await loadAllCheckoutsView({ silent: true });
        } else if (state.filesLevel === "detail" && state.detailPath === target.modelPath) {
          if (res.detail) {
            state.detailData = res.detail;
            renderTrackedModelDetail(res.detail);
          } else {
            await refreshCurrentDetail();
          }
        }
      } catch (err) {
        showStructuredCheckinError(err);
      } finally {
        setButtonBusy(dom.checkinSubmitBtn, false);
      }
    });

    // 弹窗提交：撤销签出
    dom.confirmReleaseBtn.addEventListener("click", async () => {
      const target = state.modalContext.releaseTarget;
      if (!target) return;
      setButtonBusy(dom.confirmReleaseBtn, true, "正在撤销…");
      try {
        const res = await apiRequest("/api/ws/model/release", {
          method: "POST",
          body: {
            ws: state.wsRoot,
            path: target.modelPath,
            checkout_id: target.checkout.checkout_id,
            owner: target.checkout.owner,
          },
        });
        closeModal("releaseModal");
        showToast(`已撤销「${target.modelName}」的所选签出`, "ok");
        if (state.activeTab === "checkouts") {
          await loadAllCheckoutsView({ silent: true });
        } else if (state.filesLevel === "detail" && state.detailPath === target.modelPath) {
          if (res.detail) {
            state.detailData = res.detail;
            renderTrackedModelDetail(res.detail);
          } else {
            await refreshCurrentDetail();
          }
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        setButtonBusy(dom.confirmReleaseBtn, false);
      }
    });

    // 弹窗提交：创建阶段归档
    dom.msAutoRecordDirty.addEventListener("change", () => {
      state.msAutoRecordUserTouched = true;
      updateMilestoneDirtyNotice();
    });
    dom.milestoneForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = dom.msNameInput.value.trim();
      const note = dom.msNoteInput.value.trim();
      const owner = dom.msOwnerInput.value.trim() || "本机设计师";
      const zones = [...document.querySelectorAll(".ms-zone-checkbox")]
        .filter((cb) => cb.checked)
        .map((cb) => cb.value);

      if (!name) {
        showToast("请输入阶段名称", "error");
        return;
      }
      if (zones.length === 0) {
        showToast("请至少选择一个要归档的工作分区", "error");
        return;
      }
      rememberOwner(owner);
      dom.msErrorBox.classList.add("hidden");
      setButtonBusy(dom.msSubmitBtn, true, "正在创建阶段归档…");
      try {
        const res = await apiRequest("/api/ws/milestones/create", {
          method: "POST",
          body: {
            ws: state.wsRoot,
            name,
            note,
            zones,
            auto_record_dirty: Boolean(dom.msAutoRecordDirty.checked),
            owner,
          },
        });
        if (res.workspace) {
          state.workspace = res.workspace;
          if (Array.isArray(res.workspace.milestones)) {
            state.milestones = res.workspace.milestones;
          }
        }
        closeModal("milestoneModal");
        renderTopbarNavigation();
        const autoCnt = Array.isArray(res.auto_recorded) ? res.auto_recorded.length : 0;
        const autoNote = autoCnt > 0 ? `（已自动为 ${autoCnt} 个改动文件提交版本）` : "";
        showToast(`阶段归档「${name}」已创建完成${autoNote}`, "ok");

        const msFolder = (res.milestone && res.milestone.folder) || name;
        state.activeTab = "files";
        updateVisibleViews();
        await loadDirectory(msFolder, { silent: true });
      } catch (err) {
        dom.msErrorMsg.textContent = err.message;
        dom.msErrorBox.classList.remove("hidden");
      } finally {
        setButtonBusy(dom.msSubmitBtn, false);
      }
    });

    // 弹窗关闭（关闭按钮 / 遮罩点击 / Esc）
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });
    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) closeModal(backdrop.id);
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeAllModals();
        document.getElementById("tmHistorySettings").open = false;
        dom.rhinoPopover.classList.add("hidden");
        dom.rhinoStatusBtn.setAttribute("aria-expanded", "false");
      }
    });
  }

export { bindEvents };
