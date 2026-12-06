import { openScriptInGh } from "./api.js";
import { hideAllDetailCases } from "./file-detail.js";
import { openApplyRestoreModal, openDiscardRestoreModal } from "./modals.js";
import { populateScriptCompareSelectors } from "./script-compare.js";
import { PARAM_TYPE_LABELS, dom, getRememberedOwner, state } from "./state.js";
import {
  baseName, escapeHtml, fileExt, formatBytes, formatFullTime, formatRelativeTime, makeUuid,
  previewUrlForScriptVersion, renderPreviewImgInto, sortedVersionsNewestFirst, versionMeta,
} from "./utils.js";
import { relinkRenamedScript } from "./workspace-tree.js";

  // ==================== Case S1 / S2 / S3 / S4：Grasshopper 脚本详情 ====================
  function formatScriptFormatLabel(detail) {
    const raw = (detail && detail.format) || fileExt((detail && (detail.name || detail.rel_path)) || "").replace(".", "");
    return `.${String(raw || "gh").toUpperCase()}`;
  }

  function formatParamTypeInfo(paramType) {
    const key = String(paramType || "").toLowerCase();
    return PARAM_TYPE_LABELS[key] || { label: paramType || "参数", pill: "neutral" };
  }

  function formatDeltaNumber(num) {
    const abs = Math.abs(num);
    if (Number.isInteger(num)) return String(num);
    if (abs >= 100) return Number(num.toFixed(1)).toString();
    if (abs >= 1) return Number(num.toFixed(2)).toString();
    return Number(num.toFixed(3)).toString();
  }

  function renderScriptStatsTilesInto(container, meta) {
    const m = meta || {};
    const params = Array.isArray(m.parameters) ? m.parameters : [];
    const objCount = m.object_count != null ? `${m.object_count} 个` : "—";
    const groupCount =
      m.group_count != null
        ? `${m.group_count} 组`
        : Array.isArray(m.groups)
          ? `${m.groups.length} 组`
          : "—";
    const namedCount =
      m.named_param_count != null ? m.named_param_count : params.filter((p) => p.is_named).length;
    const totalParamCount = m.param_count != null ? m.param_count : params.length;
    const paramText = totalParamCount > 0 ? `${namedCount} / ${totalParamCount} 项` : "0 项";
    const wireCount = m.wire_count != null ? `${m.wire_count} 条` : "—";

    container.innerHTML = `
      <div class="stat-tile">
        <div class="stat-tile-label">画布电池</div>
        <div class="stat-tile-value">${escapeHtml(objCount)}</div>
      </div>
      <div class="stat-tile">
        <div class="stat-tile-label">Group 分组</div>
        <div class="stat-tile-value">${escapeHtml(groupCount)}</div>
      </div>
      <div class="stat-tile">
        <div class="stat-tile-label">已命名参数</div>
        <div class="stat-tile-value">${escapeHtml(paramText)}</div>
      </div>
      <div class="stat-tile">
        <div class="stat-tile-label">连线数量</div>
        <div class="stat-tile-value">${escapeHtml(wireCount)}</div>
      </div>
    `;
  }

  function renderParamGroupsHtml(groupNames) {
    const list = Array.isArray(groupNames) ? groupNames.filter(Boolean) : [];
    if (list.length === 0) return '<span class="text-muted">—</span>';
    return `<div class="param-group-chips">${list
      .map((g) => `<span class="param-group-chip">${escapeHtml(g)}</span>`)
      .join("")}</div>`;
  }

  function renderParamValueHtml(p) {
    const pType = String(p.param_type || "").toLowerCase();
    const meta = p.meta || {};
    const disp = p.display_value != null && p.display_value !== "" ? String(p.display_value) : p.value != null ? String(p.value) : "—";

    if (pType === "toggle") {
      const isOn = p.value === true || String(p.value).toLowerCase() === "true";
      return isOn
        ? '<span class="mini-pill ok">开</span>'
        : '<span class="mini-pill neutral">关</span>';
    }
    if (pType === "slider") {
      const rangeHtml =
        meta.min != null && meta.max != null
          ? `<span class="param-range-hint">范围 ${escapeHtml(meta.min)} .. ${escapeHtml(meta.max)}</span>`
          : "";
      return `<div class="param-val-box"><span class="param-val-main tabular-nums">${escapeHtml(disp)}</span>${rangeHtml}</div>`;
    }
    if (pType === "panel") {
      const rawTitle = p.value != null ? String(p.value) : disp;
      return `<span class="param-snippet" title="${escapeHtml(rawTitle)}">${escapeHtml(disp)}</span>`;
    }
    return `<span class="param-val-main">${escapeHtml(disp)}</span>`;
  }

  function renderScriptParametersTable({ meta, showAll, tbody, filterBtn, emptyNote, emptyNoteText }) {
    const params = Array.isArray((meta || {}).parameters) ? meta.parameters : [];
    const namedParams = params.filter((p) => Boolean(p.is_named));
    const unnamedCount = params.length - namedParams.length;

    if (params.length === 0) {
      filterBtn.classList.add("hidden");
      emptyNote.classList.add("hidden");
      tbody.innerHTML = `
        <tr>
          <td colspan="4" class="empty-cell">当前脚本未发现可识别的参数节点（滑块 / 开关 / 面板 / 选项列表）</td>
        </tr>
      `;
      return;
    }

    let visible = params;
    if (namedParams.length === 0) {
      filterBtn.classList.add("hidden");
      emptyNoteText.textContent = `当前脚本暂无自定义命名的参数节点，已自动显示全部 ${params.length} 个参数。`;
      emptyNote.classList.remove("hidden");
      visible = params;
    } else {
      emptyNote.classList.add("hidden");
      if (unnamedCount > 0) {
        filterBtn.classList.remove("hidden");
        filterBtn.textContent = showAll
          ? `仅看已命名参数（${namedParams.length}）`
          : `显示全部 ${params.length} 个参数（含 ${unnamedCount} 个未命名）`;
      } else {
        filterBtn.classList.add("hidden");
      }
      visible = showAll ? params : namedParams;
    }

    tbody.innerHTML = visible
      .map((p) => {
        const typeInfo = formatParamTypeInfo(p.param_type);
        const title = p.nickname || p.name || "未命名参数";
        const unnamedTag = !p.is_named ? '<span class="param-unnamed-tag">未命名</span>' : "";
        const readonlyTag =
          p.can_restore_value === false ? '<span class="param-readonly-tag">只读输出</span>' : "";
        return `
          <tr>
            <td>
              <div class="param-name-cell">
                <div class="param-name-main">
                  <span>${escapeHtml(title)}</span>
                  ${unnamedTag}
                  ${readonlyTag}
                </div>
              </div>
            </td>
            <td><span class="mini-pill ${typeInfo.pill}">${escapeHtml(typeInfo.label)}</span></td>
            <td>${renderParamGroupsHtml(p.group_names)}</td>
            <td>${renderParamValueHtml(p)}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderScriptDetail(detail) {
    hideAllDetailCases();

    if (detail.in_milestone) {
      renderArchivedScriptDetail(detail);
      return;
    }
    if (detail.trackable && detail.tracked) {
      renderTrackedScriptDetail(detail);
      return;
    }
    if (detail.trackable && !detail.tracked) {
      renderUntrackedScriptDetail(detail);
      return;
    }
    renderOutsideScriptDetail(detail);
  }

  function renderScriptDetailOnlineState() {
    const online = state.health.rhino_online;
    const d = state.detailData;
    if (!d) return;

    // 重要：所有脚本版本提交、差异对比、局部恢复与整版回滚均 100% 离线可用！
    // 仅有「在 Grasshopper 中打开」需要 Rhino 8 在线。
    if (d.in_milestone) {
      dom.asOpenGhBtn.disabled = !online;
      return;
    }
    if (!d.trackable) {
      dom.osOpenGhBtn.disabled = !online;
      return;
    }
    if (!d.tracked) {
      dom.utsOpenGhBtn.disabled = !online;
      return;
    }
    dom.tsOpenGhBtn.disabled = !online;
    dom.tsPendingRestoreSection.querySelectorAll(".spr-open-btn").forEach((btn) => {
      btn.disabled = !online;
    });
  }

  // Case S1: 已纳管脚本详情
  function renderTrackedScriptDetail(detail) {
    dom.detailTrackedScript.classList.remove("hidden");
    const st = detail.status || {};
    const versions = sortedVersionsNewestFirst(st.versions || []);
    const isSameScript = state.script.scriptPath === detail.rel_path;

    if (!isSameScript) {
      state.script.scriptPath = detail.rel_path;
      state.script.subtab = "history";
      state.script.paramSource = "snapshot";
      state.script.showAllParams = false;
      state.script.diff = null;
      state.script.diffFilter = "smart";
      state.script.selectedParamGuids = new Set();
      state.script.restoreMode = "params";
      state.script.restorePreview = null;
      state.script.loadedPairKey = "";
    }

    const hasSel = versions.some((v) => v.version_id === state.script.selectedVersionId);
    if (!isSameScript || !hasSel) {
      state.script.selectedVersionId = st.head || (versions[0] ? versions[0].version_id : "");
    }

    dom.tsFileName.textContent = detail.name || baseName(detail.rel_path);
    dom.tsFormatPill.textContent = formatScriptFormatLabel(detail);
    dom.tsHeadBadge.textContent = `HEAD ${st.head || "v1"}`;
    if (st.working_file_dirty) {
      dom.tsDirtyPill.textContent = "有未提交修改";
      dom.tsDirtyPill.className = "mini-pill warn";
    } else {
      dom.tsDirtyPill.textContent = "与最新版一致";
      dom.tsDirtyPill.className = "mini-pill ok";
    }

    const metaParts = [detail.rel_path, `共 ${versions.length} 个历史版本`];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`更新于 ${formatRelativeTime(detail.mtime)}`);
    dom.tsMetaSub.textContent = metaParts.join(" · ");

    renderScriptPendingRestoresBanner(detail);
    renderScriptSubtabVisibility();
    renderTrackedScriptVersionList(detail);
    renderTrackedScriptSelectedVersion(detail);
    populateScriptCompareSelectors(detail, { preserveCompare: isSameScript });
    renderScriptDetailOnlineState();
  }

  function renderScriptPendingRestoresBanner(detail) {
    const list = Array.isArray(detail.pending_restores) ? detail.pending_restores : [];
    if (list.length === 0) {
      dom.tsPendingRestoreSection.classList.add("hidden");
      dom.tsPendingRestoreSection.innerHTML = "";
      return;
    }

    const online = state.health.rhino_online;
    dom.tsPendingRestoreSection.classList.remove("hidden");
    dom.tsPendingRestoreSection.innerHTML = "";

    list.forEach((pr) => {
      const summary = pr.summary || {};
      const defaultLabel =
        pr.mode === "full"
          ? "整版回滚"
          : summary.changed_param_count != null
            ? `仅恢复参数值（${summary.changed_param_count} 项参数）`
            : "仅恢复参数值";
      const label = summary.label || defaultLabel;
      const srcVer = pr.source_version || "旧版本";

      const card = document.createElement("div");
      card.className = "pending-restore-card";
      card.innerHTML = `
        <div class="pending-restore-left">
          <div class="pending-restore-icon">
            <svg class="icon icon-sm"><use href="#icon-restore" /></svg>
          </div>
          <div>
            <div class="pending-restore-title">
              已生成脚本恢复确认副本：${escapeHtml(label)}（自 ${escapeHtml(srcVer)}），尚未改动原文件
            </div>
            <div class="pending-restore-sub tabular-nums">
              生成于 ${escapeHtml(formatRelativeTime(pr.created_at))} · 确认应用后将安全替换原脚本并提交新版本（离线即可完成）
            </div>
          </div>
        </div>
        <div class="pending-restore-actions">
          ${
            pr.staged_path
              ? `<button type="button" class="btn btn-secondary btn-sm spr-open-btn"${online ? "" : " disabled"}>
                  <svg class="icon icon-xs"><use href="#icon-external" /></svg>
                  <span>在 Grasshopper 中打开确认</span>
                </button>`
              : ""
          }
          <button type="button" class="btn btn-primary btn-sm spr-apply-btn">
            <svg class="icon icon-xs"><use href="#icon-check-circle" /></svg>
            <span>确认应用到原文件</span>
          </button>
          <button type="button" class="btn btn-danger-ghost btn-sm spr-discard-btn">放弃此副本</button>
        </div>
      `;

      const openBtn = card.querySelector(".spr-open-btn");
      if (openBtn) {
        openBtn.addEventListener("click", (e) => {
          openScriptInGh(pr.staged_path, `恢复确认副本（${label}）`, e.currentTarget);
        });
      }
      card.querySelector(".spr-apply-btn").addEventListener("click", () => {
        openApplyRestoreModal(detail, pr, "script");
      });
      card.querySelector(".spr-discard-btn").addEventListener("click", () => {
        openDiscardRestoreModal(detail, pr, "script");
      });
      dom.tsPendingRestoreSection.appendChild(card);
    });
  }

  function renderScriptSubtabVisibility() {
    document.querySelectorAll("[data-script-subtab]").forEach((btn) => {
      const active = btn.dataset.scriptSubtab === state.script.subtab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    dom.tsPaneHistory.classList.toggle("hidden", state.script.subtab !== "history");
    dom.tsPaneCompare.classList.toggle("hidden", state.script.subtab !== "compare");
  }

  function getSelectedTrackedScriptVersion(detail) {
    const versions = (detail && detail.status && detail.status.versions) || [];
    return versions.find((v) => v.version_id === state.script.selectedVersionId) || versions[0] || null;
  }

  function renderTrackedScriptVersionList(detail) {
    const st = detail.status || {};
    const versions = sortedVersionsNewestFirst(st.versions || []);
    dom.tsVersionCountPill.textContent = `${versions.length} 版`;

    if (versions.length === 0) {
      dom.tsVersionList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">暂无版本记录</p>
          <p class="empty-desc">点击右上角「+ 提交版本」保存脚本快照。</p>
        </div>
      `;
      return;
    }

    dom.tsVersionList.innerHTML = "";
    versions.forEach((v) => {
      const isHead = v.version_id === st.head;
      const isSel = v.version_id === state.script.selectedVersionId;
      const meta = versionMeta(v);
      const objCount = meta.object_count != null ? meta.object_count : "—";
      const namedCount =
        meta.named_param_count != null
          ? meta.named_param_count
          : Array.isArray(meta.parameters)
            ? meta.parameters.filter((p) => p.is_named).length
            : "—";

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
          <span>${escapeHtml(v.owner || v.committer || "未知记录人")}</span>
          <span>${escapeHtml(objCount)} 电池 · ${escapeHtml(namedCount)} 命名参数</span>
        </div>
      `;
      renderPreviewImgInto(
        card.querySelector(".version-thumb-frame"),
        previewUrlForScriptVersion(detail, v),
        `${v.version_id} 画布预览`,
        "暂无画布预览",
        { iconId: "#icon-script", isSvg: true }
      );
      card.addEventListener("click", () => {
        state.script.selectedVersionId = v.version_id;
        state.script.paramSource = "snapshot";
        dom.tsVersionList.querySelectorAll(".version-card").forEach((el) => {
          el.classList.toggle("selected", el.dataset.versionId === v.version_id);
        });
        renderTrackedScriptSelectedVersion(detail);
      });
      dom.tsVersionList.appendChild(card);
    });
  }

  function renderTrackedScriptSelectedVersion(detail) {
    const v = getSelectedTrackedScriptVersion(detail);
    const st = detail.status || {};
    if (!v) return;

    const isHead = v.version_id === st.head;
    dom.tsPreviewVerId.textContent = v.version_id;
    dom.tsPreviewHeadTag.classList.toggle("hidden", !isHead);
    dom.tsPreviewMessage.textContent = v.message || "无备注说明";
    dom.tsPreviewMetaLine.textContent = `由 ${v.owner || v.committer || "未知"} 提交于 ${formatFullTime(v.created_at)}`;

    const url = previewUrlForScriptVersion(detail, v);
    renderPreviewImgInto(dom.tsLargePreviewStage, url, `${v.version_id} 画布拓扑预览`, "该版本暂未生成画布预览图", {
      iconId: "#icon-script",
      isSvg: true,
    });

    const snapMeta = versionMeta(v);
    const canToggleWorking = Boolean(isHead && st.working_file_dirty && detail.working_summary);
    if (!canToggleWorking) {
      state.script.paramSource = "snapshot";
    }
    const viewingWorking = canToggleWorking && state.script.paramSource === "working";
    const activeMeta = viewingWorking ? detail.working_summary : snapMeta;

    renderScriptStatsTilesInto(dom.tsStatsGrid, activeMeta);

    dom.tsTechContent.innerHTML = `
      <div class="tech-row"><span class="tech-key">版本号</span><span class="tech-val">${escapeHtml(v.version_id)}</span></div>
      <div class="tech-row"><span class="tech-key">父版本</span><span class="tech-val">${escapeHtml(v.parent_id || "无（初始版本）")}</span></div>
      <div class="tech-row"><span class="tech-key">文件格式</span><span class="tech-val">${escapeHtml(formatScriptFormatLabel(detail))}</span></div>
      <div class="tech-row"><span class="tech-key">内容校验指纹</span><span class="tech-val">${escapeHtml(v.sha256 || snapMeta.sha256 || "—")}</span></div>
      <div class="tech-row"><span class="tech-key">脚本工作路径</span><span class="tech-val">${escapeHtml(detail.abs_path || st.working_file || "—")}</span></div>
    `;

    dom.tsParamDirtyTag.classList.toggle("hidden", !canToggleWorking);
    dom.tsParamSourceToggle.classList.toggle("hidden", !canToggleWorking);
    if (canToggleWorking) {
      dom.tsSourceSnapshotBtn.textContent = `查看 ${v.version_id} 快照参数`;
      dom.tsSourceSnapshotBtn.classList.toggle("active", !viewingWorking);
      dom.tsSourceWorkingBtn.classList.toggle("active", viewingWorking);
      dom.tsParamPanelSubtitle.textContent = viewingWorking
        ? "正在展示磁盘当前工作文件的实时解析参数（尚未提交版本）"
        : `正在展示 ${v.version_id} 快照封存的参数值`;
    } else {
      dom.tsParamPanelSubtitle.textContent = `展示 ${v.version_id} 快照参数，默认优先呈现已命名参数`;
    }

    renderScriptParametersTable({
      meta: activeMeta,
      showAll: state.script.showAllParams,
      tbody: dom.tsParamTableBody,
      filterBtn: dom.tsParamFilterBtn,
      emptyNote: dom.tsParamEmptyNote,
      emptyNoteText: dom.tsParamEmptyNoteText,
    });
  }

  // Case S2: 未纳管的 .gh / .ghx（位于 脚本/ 内）
  function renderUntrackedScriptDetail(detail) {
    dom.detailUntrackedScript.classList.remove("hidden");
    state.script.untrackedShowAllParams = false;

    dom.utsFileName.textContent = detail.name || baseName(detail.rel_path);
    dom.utsFormatPill.textContent = formatScriptFormatLabel(detail);
    const metaParts = [detail.rel_path];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`修改于 ${formatFullTime(detail.mtime)}`);
    dom.utsFileMeta.textContent = metaParts.join(" · ");

    dom.utsOwnerInput.value = getRememberedOwner();
    if (!dom.utsMessageInput.value.trim()) dom.utsMessageInput.value = "初始版本";
    state.modalContext.scriptTrackRequestId = makeUuid();

    const cands = Array.isArray(detail.rename_candidates) ? detail.rename_candidates : [];
    if (cands.length > 0) {
      dom.utsRenameCard.classList.remove("hidden");
      dom.utsRenameList.innerHTML = "";
      cands.forEach((c) => {
        const confPill =
          c.confidence === "exact"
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
          <button type="button" class="btn btn-primary btn-sm uts-relink-btn">
            <svg class="icon icon-xs"><use href="#icon-link" /></svg>
            <span>关联历史版本</span>
          </button>
        `;
        row.querySelector(".uts-relink-btn").addEventListener("click", (e) => {
          relinkRenamedScript(c.script_id, detail.rel_path, e.currentTarget, { reloadDir: false });
        });
        dom.utsRenameList.appendChild(row);
      });
    } else {
      dom.utsRenameCard.classList.add("hidden");
    }

    const wsSummary = detail.working_summary || {};
    renderScriptStatsTilesInto(dom.utsStatsGrid, wsSummary);
    renderScriptParametersTable({
      meta: wsSummary,
      showAll: state.script.untrackedShowAllParams,
      tbody: dom.utsParamTableBody,
      filterBtn: dom.utsParamFilterBtn,
      emptyNote: dom.utsParamEmptyNote,
      emptyNoteText: dom.utsParamEmptyNoteText,
    });
    renderScriptDetailOnlineState();
  }

  // Case S3: 阶段归档目录中的只读 .gh / .ghx
  function renderArchivedScriptDetail(detail) {
    dom.detailArchivedScript.classList.remove("hidden");
    state.script.archivedShowAllParams = false;

    dom.asFileName.textContent = detail.name || baseName(detail.rel_path);
    const ms = detail.milestone || {};
    dom.asMilestoneBadge.textContent = `阶段归档 · ${ms.name || "历史阶段"} · 只读快照`;

    const verId = detail.archived_version_id || "";
    if (verId) {
      dom.asVersionBadge.textContent = `封存版本 ${verId}`;
      dom.asVersionBadge.classList.remove("hidden");
    } else {
      dom.asVersionBadge.classList.add("hidden");
    }

    const metaParts = [detail.rel_path];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`修改于 ${formatFullTime(detail.mtime)}`);
    dom.asMetaSub.textContent = metaParts.join(" · ");

    dom.asJumpWorkingBtn.classList.toggle("hidden", !detail.source_script_rel_path);

    renderPreviewImgInto(
      dom.asPreviewStage,
      detail.archived_preview_url || "",
      detail.name,
      "该归档快照暂无画布预览图",
      { iconId: "#icon-script", isSvg: true }
    );

    const msg = detail.archived_message || (verId ? `封存快照 ${verId}` : "阶段归档只读脚本");
    dom.asVersionMessage.textContent = msg;
    const t = detail.archived_created_at || ms.created_at || detail.mtime;
    dom.asVersionTime.textContent = t ? `封存时间：${formatFullTime(t)}` : "阶段归档只读快照";

    const meta = detail.archived_meta || detail.working_summary || {};
    renderScriptStatsTilesInto(dom.asStatsGrid, meta);
    renderScriptParametersTable({
      meta,
      showAll: state.script.archivedShowAllParams,
      tbody: dom.asParamTableBody,
      filterBtn: dom.asParamFilterBtn,
      emptyNote: dom.asParamEmptyNote,
      emptyNoteText: dom.asParamEmptyNoteText,
    });
    renderScriptDetailOnlineState();
  }

  // Case S4: 脚本分区之外的 .gh / .ghx
  function renderOutsideScriptDetail(detail) {
    dom.detailOutsideScript.classList.remove("hidden");
    state.script.outsideShowAllParams = false;

    dom.osFileName.textContent = detail.name || baseName(detail.rel_path);
    dom.osFormatPill.textContent = formatScriptFormatLabel(detail);
    const metaParts = [detail.rel_path];
    if (detail.size != null) metaParts.push(formatBytes(detail.size));
    if (detail.mtime) metaParts.push(`修改于 ${formatFullTime(detail.mtime)}`);
    dom.osFileMeta.textContent = metaParts.join(" · ");

    const wsSummary = detail.working_summary || {};
    renderScriptStatsTilesInto(dom.osStatsGrid, wsSummary);
    renderScriptParametersTable({
      meta: wsSummary,
      showAll: state.script.outsideShowAllParams,
      tbody: dom.osParamTableBody,
      filterBtn: dom.osParamFilterBtn,
      emptyNote: dom.osParamEmptyNote,
      emptyNoteText: dom.osParamEmptyNoteText,
    });
    renderScriptDetailOnlineState();
  }

export {
  formatDeltaNumber, formatParamTypeInfo, getSelectedTrackedScriptVersion, renderParamGroupsHtml,
  renderScriptDetail, renderScriptDetailOnlineState, renderScriptParametersTable,
  renderScriptPendingRestoresBanner, renderScriptSubtabVisibility, renderTrackedScriptDetail,
  renderTrackedScriptSelectedVersion,
};
