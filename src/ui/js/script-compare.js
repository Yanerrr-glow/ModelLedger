import { apiRequest, setButtonBusy } from "./api.js";
import { refreshCurrentDetail } from "./modals.js";
import { pairKey } from "./model-compare.js";
import {
  formatDeltaNumber, formatParamTypeInfo, renderParamGroupsHtml, renderScriptDetailOnlineState,
  renderScriptPendingRestoresBanner,
} from "./script-detail.js";
import { dom, state } from "./state.js";
import { baseName, escapeHtml, showToast, sortedVersionsNewestFirst } from "./utils.js";

  // 脚本子标签 2：参数与电池对比 / 局部恢复（100% 离线）
  function populateScriptCompareSelectors(detail, { preserveCompare = false } = {}) {
    const st = detail.status || {};
    const versions = sortedVersionsNewestFirst(st.versions || []);

    const oldOpts = versions.map((v) => ({
      value: v.version_id,
      label: `${v.version_id}${v.version_id === st.head ? "（最新）" : ""} — ${v.message || "无备注"}`,
    }));

    const newOpts = [
      {
        value: "working",
        label: `当前工作文件（${detail.name || baseName(detail.rel_path)}）`,
      },
      ...versions.map((v) => ({
        value: v.version_id,
        label: `${v.version_id}${v.version_id === st.head ? "（最新）" : ""} — ${v.message || "无备注"}`,
      })),
    ];

    const fillSelect = (sel, opts) => {
      sel.innerHTML = opts.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join("");
    };
    fillSelect(dom.scriptCompareOldSelect, oldOpts);
    fillSelect(dom.scriptCompareNewSelect, newOpts);

    const hasOld = preserveCompare && oldOpts.some((o) => o.value === state.script.oldVersion);
    const hasNew = preserveCompare && newOpts.some((o) => o.value === state.script.newVersion);

    if (hasOld && hasNew) {
      dom.scriptCompareOldSelect.value = state.script.oldVersion;
      dom.scriptCompareNewSelect.value = state.script.newVersion;
    } else {
      let defOld = versions[0] ? versions[0].version_id : "";
      let defNew = "working";
      if (st.working_file_dirty) {
        defOld = st.head || defOld;
        defNew = "working";
      } else if (versions.length >= 2) {
        defOld = versions[1].version_id;
        defNew = versions[0].version_id;
      } else {
        defOld = versions[0] ? versions[0].version_id : "";
        defNew = "working";
      }
      state.script.oldVersion = defOld;
      state.script.newVersion = defNew;
      if (defOld) dom.scriptCompareOldSelect.value = defOld;
      if (defNew) dom.scriptCompareNewSelect.value = defNew;
    }
  }

  function showScriptDiffPanelState(mode) {
    dom.scriptDiffEmptyState.classList.toggle("hidden", mode !== "empty");
    dom.scriptDiffLoadingState.classList.toggle("hidden", mode !== "loading");
    dom.scriptDiffContentArea.classList.toggle("hidden", mode !== "content");
  }

  function normalizeScriptDiffParam(p) {
    const rawStatus = String(p.status || "unchanged").toLowerCase();
    let status = rawStatus;
    if (rawStatus === "removed") status = "deleted";
    else if (rawStatus === "value_changed" || rawStatus === "changed") status = "modified";
    else if (rawStatus === "domain_changed") status = "range_changed";

    const oldObj = p.old && typeof p.old === "object" ? p.old : null;
    const newObj = p.new && typeof p.new === "object" ? p.new : null;

    const guid = p.guid || (newObj && newObj.guid) || (oldObj && oldObj.guid) || "";
    const nickname =
      p.nickname ||
      (newObj && newObj.nickname) ||
      (oldObj && oldObj.nickname) ||
      p.name ||
      (newObj && newObj.name) ||
      (oldObj && oldObj.name) ||
      "未命名参数";
    const paramType =
      p.param_type ||
      (newObj && newObj.param_type) ||
      (oldObj && oldObj.param_type) ||
      "param";
    const isNamed =
      p.is_named != null
        ? Boolean(p.is_named)
        : Boolean((newObj && newObj.is_named) || (oldObj && oldObj.is_named));
    const groupNames =
      p.group_names ||
      (newObj && newObj.group_names) ||
      (oldObj && oldObj.group_names) ||
      [];

    const oldVal = p.old_value !== undefined ? p.old_value : oldObj ? oldObj.value : undefined;
    const newVal = p.new_value !== undefined ? p.new_value : newObj ? newObj.value : undefined;
    const oldDisplay =
      p.old_display != null
        ? String(p.old_display)
        : oldObj && oldObj.display_value != null
          ? String(oldObj.display_value)
          : oldVal != null
            ? String(oldVal)
            : "—";
    const newDisplay =
      p.new_display != null
        ? String(p.new_display)
        : newObj && newObj.display_value != null
          ? String(newObj.display_value)
          : newVal != null
            ? String(newVal)
            : "—";

    let delta = null;
    if (p.delta != null && Number.isFinite(Number(p.delta))) {
      delta = Number(p.delta);
    } else if (typeof oldVal === "number" && typeof newVal === "number" && Number.isFinite(oldVal) && Number.isFinite(newVal)) {
      delta = newVal - oldVal;
    }

    const canRestoreVal =
      p.can_restore_value !== false &&
      !(newObj && newObj.can_restore_value === false) &&
      !(oldObj && oldObj.can_restore_value === false);
    const restorable =
      Boolean(guid) &&
      status !== "unchanged" &&
      status !== "added" &&
      status !== "deleted" &&
      canRestoreVal;

    return {
      raw: p,
      guid,
      nickname,
      param_type: paramType,
      is_named: isNamed,
      group_names: groupNames,
      status,
      old_display: oldDisplay,
      new_display: newDisplay,
      delta,
      can_restore_value: canRestoreVal,
      restorable,
    };
  }

  function describeScriptParamStatus(status) {
    if (status === "unchanged") return { label: "未变", cls: "neutral" };
    if (status === "added") return { label: "新增", cls: "ok" };
    if (status === "deleted") return { label: "删除", cls: "danger" };
    if (status === "range_changed") return { label: "范围变动", cls: "info" };
    return { label: "数值变动", cls: "warn" };
  }

  async function runScriptDiff({ silent = false } = {}) {
    if (!state.wsRoot || !state.detailPath) return;
    const scriptPath = state.detailPath;
    const oldVer = dom.scriptCompareOldSelect.value;
    const newVer = dom.scriptCompareNewSelect.value;
    if (!oldVer || !newVer) return;
    if (oldVer === newVer) {
      if (!silent) showToast("请选择两份不同的版本或当前工作文件进行对比", "info");
      showScriptDiffPanelState("empty");
      return;
    }

    state.script.oldVersion = oldVer;
    state.script.newVersion = newVer;
    state.script.restorePreview = null;
    dom.scriptRestorePreviewBox.classList.add("hidden");
    dom.scriptRestorePreviewBox.innerHTML = "";

    const key = pairKey(scriptPath, oldVer, newVer);
    if (state.script.diffCache.has(key)) {
      const cached = state.script.diffCache.get(key);
      applyScriptDiffData(cached, key);
      return;
    }

    showScriptDiffPanelState("loading");
    setButtonBusy(dom.runScriptDiffBtn, true, "对比中…");
    try {
      const res = await apiRequest("/api/ws/script/diff", {
        method: "POST",
        body: { ws: state.wsRoot, path: scriptPath, old: oldVer, new: newVer },
      });
      if (state.detailPath !== scriptPath) return;
      state.script.diffCache.set(key, res);
      applyScriptDiffData(res, key);
    } catch (err) {
      if (state.detailPath !== scriptPath) return;
      if (!silent) showToast(err.message, "error");
      showScriptDiffPanelState("empty");
    } finally {
      setButtonBusy(dom.runScriptDiffBtn, false);
    }
  }

  function applyScriptDiffData(diffRes, pKey) {
    state.script.diff = diffRes;
    state.script.loadedPairKey = pKey;
    const normParams = (Array.isArray(diffRes.parameters) ? diffRes.parameters : []).map(normalizeScriptDiffParam);
    state.script.selectedParamGuids = new Set(normParams.filter((p) => p.restorable).map((p) => p.guid));
    showScriptDiffPanelState("content");
    renderScriptDiffView();
  }

  function renderScriptDiffView() {
    const diff = state.script.diff;
    if (!diff) {
      showScriptDiffPanelState("empty");
      return;
    }

    const normParams = (Array.isArray(diff.parameters) ? diff.parameters : []).map(normalizeScriptDiffParam);
    const summary = diff.param_summary || {};

    const modifiedCount =
      summary.modified != null
        ? summary.modified
        : summary.changed != null
          ? summary.changed
          : normParams.filter((p) => p.status === "modified" || p.status === "range_changed").length;
    const addedCount =
      summary.added != null ? summary.added : normParams.filter((p) => p.status === "added").length;
    const deletedCount =
      summary.deleted != null
        ? summary.deleted
        : summary.removed != null
          ? summary.removed
          : normParams.filter((p) => p.status === "deleted").length;
    const unchangedCount =
      summary.unchanged != null ? summary.unchanged : normParams.filter((p) => p.status === "unchanged").length;

    const pills = [`<span class="mini-pill neutral tabular-nums">共 ${normParams.length} 项参数</span>`];
    if (modifiedCount > 0) pills.push(`<span class="mini-pill warn tabular-nums">变动 ${modifiedCount} 项</span>`);
    if (addedCount > 0) pills.push(`<span class="mini-pill ok tabular-nums">新增 ${addedCount}</span>`);
    if (deletedCount > 0) pills.push(`<span class="mini-pill danger tabular-nums">删除 ${deletedCount}</span>`);
    if (unchangedCount > 0) pills.push(`<span class="mini-pill neutral tabular-nums">未变 ${unchangedCount}</span>`);
    dom.scriptDiffSummaryPills.innerHTML = pills.join("");

    dom.scriptDiffFilterSmartBtn.classList.toggle("active", state.script.diffFilter === "smart");
    dom.scriptDiffFilterChangedBtn.classList.toggle("active", state.script.diffFilter === "changed");
    dom.scriptDiffFilterAllBtn.classList.toggle("active", state.script.diffFilter === "all");

    const restorableParams = normParams.filter((p) => p.restorable);
    const restorableGuids = new Set(restorableParams.map((p) => p.guid));
    // 清理可能失效的选择
    for (const g of [...state.script.selectedParamGuids]) {
      if (!restorableGuids.has(g)) state.script.selectedParamGuids.delete(g);
    }

    dom.scriptDiffSelectAllCb.disabled = restorableParams.length === 0;
    dom.scriptDiffSelectAllCb.checked =
      restorableParams.length > 0 && state.script.selectedParamGuids.size === restorableParams.length;
    dom.scriptDiffSelectAllCb.indeterminate =
      state.script.selectedParamGuids.size > 0 && state.script.selectedParamGuids.size < restorableParams.length;
    dom.scriptDiffSelectedHint.textContent =
      restorableParams.length > 0
        ? `已选 ${state.script.selectedParamGuids.size} / ${restorableParams.length} 项可恢复变动参数`
        : "当前无可恢复的参数值变动";

    let visibleParams = normParams;
    if (state.script.diffFilter === "smart") {
      visibleParams = normParams.filter((p) => p.status !== "unchanged" || p.is_named);
      if (visibleParams.length === 0 && normParams.length > 0) {
        visibleParams = normParams;
      }
    } else if (state.script.diffFilter === "changed") {
      visibleParams = normParams.filter((p) => p.status !== "unchanged");
    }

    // 排序：变动参数优先，其次已命名参数
    visibleParams = [...visibleParams].sort((a, b) => {
      const ac = a.status !== "unchanged" ? 0 : 1;
      const bc = b.status !== "unchanged" ? 0 : 1;
      if (ac !== bc) return ac - bc;
      const an = a.is_named ? 0 : 1;
      const bn = b.is_named ? 0 : 1;
      if (an !== bn) return an - bn;
      return a.nickname.localeCompare(b.nickname, "zh-CN");
    });

    if (visibleParams.length === 0) {
      dom.scriptDiffParamsTbody.innerHTML = `
        <tr>
          <td colspan="5" class="empty-cell">
            ${normParams.length === 0 ? "这两个版本均未检测到参数节点" : "当前筛选条件下没有符合的参数项"}
          </td>
        </tr>
      `;
    } else {
      dom.scriptDiffParamsTbody.innerHTML = visibleParams
        .map((p) => {
          const typeInfo = formatParamTypeInfo(p.param_type);
          const stInfo = describeScriptParamStatus(p.status);
          const checked = p.restorable && state.script.selectedParamGuids.has(p.guid);
          const rowCls = p.status !== "unchanged" ? "row-changed" : "";
          const unnamedTag = !p.is_named ? '<span class="param-unnamed-tag">未命名</span>' : "";
          const readonlyTag =
            p.can_restore_value === false ? '<span class="param-readonly-tag">只读输出</span>' : "";

          let deltaBadge = "";
          if (p.delta != null && Math.abs(p.delta) > 1e-9 && p.status !== "added" && p.status !== "deleted") {
            const sign = p.delta > 0 ? "+" : "";
            const cls = p.delta > 0 ? "pos" : "neg";
            deltaBadge = `<span class="param-delta-pill ${cls}">${escapeHtml(sign + formatDeltaNumber(p.delta))}</span>`;
          }

          let valueCellHtml = "";
          if (p.status === "unchanged") {
            valueCellHtml = `<span class="param-val-main">${escapeHtml(p.new_display)}</span>`;
          } else if (p.status === "added") {
            valueCellHtml = `<div class="param-delta-row"><span class="param-delta-old">无</span><span class="param-delta-arrow">→</span><span class="param-delta-new">${escapeHtml(p.new_display)}</span></div>`;
          } else if (p.status === "deleted") {
            valueCellHtml = `<div class="param-delta-row"><span class="param-delta-old">${escapeHtml(p.old_display)}</span><span class="param-delta-arrow">→</span><span class="text-danger">已删除</span></div>`;
          } else {
            valueCellHtml = `
              <div class="param-delta-row">
                <span class="param-delta-old">${escapeHtml(p.old_display)}</span>
                <span class="param-delta-arrow">→</span>
                <span class="param-delta-new">${escapeHtml(p.new_display)}</span>
                ${deltaBadge}
              </div>
            `;
          }

          const cbTitle = p.restorable
            ? "勾选后在「仅恢复参数值」模式下将恢复此参数"
            : p.status === "unchanged"
              ? "参数值未变化"
              : p.can_restore_value === false
                ? "输出监视面板不可写回"
                : "仅存在变动且双版本共有的参数支持单独恢复值";

          return `
            <tr class="${rowCls}">
              <td class="col-param-check">
                <input type="checkbox" class="script-param-cb" data-param-guid="${escapeHtml(p.guid)}"${checked ? " checked" : ""}${p.restorable ? "" : " disabled"} title="${escapeHtml(cbTitle)}" />
              </td>
              <td>
                <div class="param-name-cell">
                  <div class="param-name-main">
                    <span>${escapeHtml(p.nickname)}</span>
                    ${unnamedTag}
                    ${readonlyTag}
                  </div>
                  ${Array.isArray(p.group_names) && p.group_names.length > 0 ? renderParamGroupsHtml(p.group_names) : ""}
                </div>
              </td>
              <td><span class="mini-pill ${typeInfo.pill}">${escapeHtml(typeInfo.label)}</span></td>
              <td>${valueCellHtml}</td>
              <td><span class="mini-pill ${stInfo.cls}">${escapeHtml(stInfo.label)}</span></td>
            </tr>
          `;
        })
        .join("");

      dom.scriptDiffParamsTbody.querySelectorAll(".script-param-cb").forEach((cb) => {
        cb.addEventListener("change", () => {
          const guid = cb.dataset.paramGuid;
          if (!guid) return;
          if (cb.checked) state.script.selectedParamGuids.add(guid);
          else state.script.selectedParamGuids.delete(guid);
          state.script.restorePreview = null;
          dom.scriptRestorePreviewBox.classList.add("hidden");
          updateScriptRestorePlanBar();
          dom.scriptDiffSelectAllCb.checked =
            restorableParams.length > 0 && state.script.selectedParamGuids.size === restorableParams.length;
          dom.scriptDiffSelectAllCb.indeterminate =
            state.script.selectedParamGuids.size > 0 && state.script.selectedParamGuids.size < restorableParams.length;
          dom.scriptDiffSelectedHint.textContent = `已选 ${state.script.selectedParamGuids.size} / ${restorableParams.length} 项可恢复变动参数`;
        });
      });
    }

    // 画布分组与电池结构变动卡片
    renderScriptTopologyDiff(diff);

    // 恢复模式 UI 与计划条
    syncScriptRestoreModeUI();
    updateScriptRestorePlanBar();
  }

  function renderScriptTopologyDiff(diff) {
    const comp = diff.components || {};
    const topoPills = [];
    if (comp.old_count != null && comp.new_count != null) {
      topoPills.push(`<span class="mini-pill neutral tabular-nums">电池 ${comp.old_count} → ${comp.new_count}</span>`);
    }
    const cAdded = comp.added_count != null ? comp.added_count : Array.isArray(comp.added) ? comp.added.length : 0;
    const cRemoved =
      comp.removed_count != null
        ? comp.removed_count
        : comp.deleted_count != null
          ? comp.deleted_count
          : Array.isArray(comp.removed)
            ? comp.removed.length
            : Array.isArray(comp.deleted)
              ? comp.deleted.length
              : 0;
    const cMod = comp.modified_count != null ? comp.modified_count : Array.isArray(comp.modified) ? comp.modified.length : 0;
    if (cAdded > 0) topoPills.push(`<span class="mini-pill ok tabular-nums">+${cAdded} 新增电池</span>`);
    if (cRemoved > 0) topoPills.push(`<span class="mini-pill danger tabular-nums">-${cRemoved} 删除电池</span>`);
    if (cMod > 0) topoPills.push(`<span class="mini-pill warn tabular-nums">${cMod} 变动电池</span>`);
    if (comp.old_wire_count != null && comp.new_wire_count != null) {
      topoPills.push(`<span class="mini-pill neutral tabular-nums">连线 ${comp.old_wire_count} → ${comp.new_wire_count}</span>`);
    } else if (diff.wires && diff.wires.old_count != null && diff.wires.new_count != null) {
      topoPills.push(`<span class="mini-pill neutral tabular-nums">连线 ${diff.wires.old_count} → ${diff.wires.new_count}</span>`);
    }
    dom.scriptDiffTopologyPills.innerHTML = topoPills.join("");

    const groupsRaw = Array.isArray(diff.groups) ? diff.groups : [];
    if (groupsRaw.length === 0) {
      dom.scriptDiffGroupsList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">暂无 Group 分组变动信息</p>
          <p class="empty-desc">两个版本的画布均未包含命名 Group 分组，或全部电池位于未分组画布区。</p>
        </div>
      `;
      return;
    }

    dom.scriptDiffGroupsList.innerHTML = groupsRaw
      .map((g) => {
        const gName = g.name || g.group_name || "未命名分组";
        const added = g.added_count != null ? g.added_count : g.added || 0;
        const removed = g.removed_count != null ? g.removed_count : g.deleted_count != null ? g.deleted_count : g.deleted || 0;
        const modified = g.modified_count != null ? g.modified_count : g.changed_count != null ? g.changed_count : g.modified || 0;
        const status = String(g.status || "").toLowerCase();
        const hasChange = status !== "unchanged" && (added > 0 || removed > 0 || modified > 0 || status === "added" || status === "deleted" || status === "removed" || status === "modified");

        const parts = [];
        if (added > 0) parts.push(`+${added} 新增`);
        if (removed > 0) parts.push(`-${removed} 删除`);
        if (modified > 0) parts.push(`${modified} 变动`);

        let pillCls = "ok";
        let pillLabel = "无变化";
        if (status === "added") {
          pillCls = "ok";
          pillLabel = "新增分组";
        } else if (status === "deleted" || status === "removed") {
          pillCls = "danger";
          pillLabel = "已删除分组";
        } else if (hasChange) {
          pillCls = "warn";
          pillLabel = parts.length > 0 ? parts.join(" · ") : "有变动";
        }

        const countMeta =
          g.old_count != null && g.new_count != null
            ? `电池数 ${g.old_count} → ${g.new_count}`
            : g.object_count != null
              ? `含 ${g.object_count} 个电池`
              : "";

        return `
          <div class="script-group-card${hasChange ? " is-changed" : ""}">
            <div class="script-group-card-head">
              <span class="script-group-card-name" title="${escapeHtml(gName)}">${escapeHtml(gName)}</span>
              <span class="mini-pill ${pillCls} tabular-nums">${escapeHtml(pillLabel)}</span>
            </div>
            ${countMeta ? `<div class="script-group-card-meta tabular-nums">${escapeHtml(countMeta)}</div>` : ""}
          </div>
        `;
      })
      .join("");
  }

  function syncScriptRestoreModeUI() {
    const mode = state.script.restoreMode;
    dom.scriptRestoreModeParams.checked = mode === "params";
    dom.scriptRestoreModeFull.checked = mode === "full";
    dom.scriptRestoreModeParamsCard.classList.toggle("active", mode === "params");
    dom.scriptRestoreModeFullCard.classList.toggle("active", mode === "full");
  }

  function updateScriptRestorePlanBar() {
    const oldVer = state.script.oldVersion;
    const mode = state.script.restoreMode;
    if (mode === "full") {
      dom.scriptRestorePlanTitle.textContent = `恢复计划：整版回滚整个画布文件至 ${oldVer}`;
      dom.scriptRestorePlanTitle.classList.remove("is-blocked");
      dom.scriptRestorePlanSub.textContent = "将在隔离暂存区生成完整回滚副本并通过重读校验，不会立即覆盖原脚本";
      dom.scriptRestorePreviewBtn.disabled = false;
      dom.scriptRestoreStageBtn.disabled = false;
      return;
    }

    const selCount = state.script.selectedParamGuids.size;
    if (selCount === 0) {
      dom.scriptRestorePlanTitle.textContent = "未勾选可恢复的参数项";
      dom.scriptRestorePlanTitle.classList.remove("is-blocked");
      dom.scriptRestorePlanSub.textContent = "请在上方勾选要恢复的参数，或切换为「整版回滚到此版本」";
      dom.scriptRestorePreviewBtn.disabled = true;
      dom.scriptRestoreStageBtn.disabled = true;
    } else {
      dom.scriptRestorePlanTitle.textContent = `恢复计划：仅恢复已选 ${selCount} 项参数值至 ${oldVer}（保留当前电池逻辑）`;
      dom.scriptRestorePlanTitle.classList.remove("is-blocked");
      dom.scriptRestorePlanSub.textContent = "可先点击「预览恢复影响」核对范围扩展与跳过的已删参数，再生成确认副本";
      dom.scriptRestorePreviewBtn.disabled = false;
      dom.scriptRestoreStageBtn.disabled = false;
    }
  }

  function buildScriptRestorePayload() {
    const mode = state.script.restoreMode;
    const body = {
      ws: state.wsRoot,
      path: state.detailPath,
      old: state.script.oldVersion,
      new: state.script.newVersion,
      mode,
    };
    if (mode === "params") {
      body.param_guids = [...state.script.selectedParamGuids];
    }
    return body;
  }

  async function runScriptRestorePreview() {
    if (!state.wsRoot || !state.detailPath) return;
    setButtonBusy(dom.scriptRestorePreviewBtn, true, "正在预览…");
    try {
      const res = await apiRequest("/api/ws/script/restore/preview", {
        method: "POST",
        body: buildScriptRestorePayload(),
      });
      state.script.restorePreview = res;
      renderScriptRestorePreviewBox(res);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(dom.scriptRestorePreviewBtn, false);
    }
  }

  function renderScriptRestorePreviewBox(preview) {
    if (!preview) {
      dom.scriptRestorePreviewBox.classList.add("hidden");
      dom.scriptRestorePreviewBox.innerHTML = "";
      return;
    }

    const blocks = [];
    const blockers = Array.isArray(preview.blockers) ? preview.blockers : [];
    const warnings = Array.isArray(preview.warnings) ? preview.warnings : [];
    const changes = Array.isArray(preview.param_changes) ? preview.param_changes : [];
    const skipped = Array.isArray(preview.skipped_params) ? preview.skipped_params : [];
    const summary = preview.summary || {};

    if (!preview.can_execute || blockers.length > 0) {
      blocks.push(`
        <div class="alert-card alert-danger">
          <div class="alert-card-icon"><svg class="icon icon-sm"><use href="#icon-shield-alert" /></svg></div>
          <div class="alert-card-body">
            <h4>检测到阻断项，暂时无法生成恢复副本</h4>
            <ul class="alert-list">${(blockers.length ? blockers : ["当前恢复条件未满足"]).map((b) => `<li>${escapeHtml(b)}</li>`).join("")}</ul>
          </div>
        </div>
      `);
    } else if (preview.mode === "full") {
      blocks.push(`
        <div class="banner banner-ok">
          <svg class="icon icon-sm"><use href="#icon-check-circle" /></svg>
          <div class="banner-text">校验通过：可将整个画布文件完整回滚至 <strong>${escapeHtml(preview.old_version || state.script.oldVersion)}</strong>，原文件如有未提交改动将在应用前自动备份。</div>
        </div>
      `);
    } else {
      const chCount = summary.changed_param_count != null ? summary.changed_param_count : changes.filter((c) => c.will_change !== false).length;
      const skCount = summary.skipped_count != null ? summary.skipped_count : skipped.length;
      blocks.push(`
        <div class="banner banner-ok">
          <svg class="icon icon-sm"><use href="#icon-check-circle" /></svg>
          <div class="banner-text">校验通过：将写回 <strong>${escapeHtml(chCount)}</strong> 项参数值${skCount > 0 ? `，跳过 ${escapeHtml(skCount)} 项已删除或不适用参数` : ""}，完整保留当前电池逻辑。</div>
        </div>
      `);
    }

    if (warnings.length > 0) {
      blocks.push(`
        <div class="banner banner-amber">
          <svg class="icon icon-sm"><use href="#icon-info" /></svg>
          <div class="banner-text">
            <strong>注意事项：</strong>
            <ul class="script-preview-list">${warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}</ul>
          </div>
        </div>
      `);
    }

    if (changes.length > 0) {
      blocks.push(`
        <div>
          <div class="micro-label">待恢复参数明细（${changes.length} 项）</div>
          <ul class="script-preview-list">
            ${changes
              .map((c) => {
                const name = c.nickname || c.name || c.guid || "参数";
                return `<li><strong>${escapeHtml(name)}</strong>：${escapeHtml(c.current_display ?? "—")} → <strong>${escapeHtml(c.target_display ?? "—")}</strong></li>`;
              })
              .join("")}
          </ul>
        </div>
      `);
    }

    if (skipped.length > 0) {
      blocks.push(`
        <div>
          <div class="micro-label">已跳过参数（${skipped.length} 项）</div>
          <ul class="script-preview-list">
            ${skipped
              .map((s) => `<li><strong>${escapeHtml(s.nickname || s.guid || "参数")}</strong>：${escapeHtml(s.reason || "当前版本已不存在")}</li>`)
              .join("")}
          </ul>
        </div>
      `);
    }

    dom.scriptRestorePreviewBox.innerHTML = blocks.join("");
    dom.scriptRestorePreviewBox.classList.remove("hidden");
    dom.scriptRestoreStageBtn.disabled = preview.can_execute === false;
  }

  async function stageScriptRestore() {
    if (!state.wsRoot || !state.detailPath) return;
    setButtonBusy(dom.scriptRestoreStageBtn, true, "正在生成确认副本…");
    try {
      const res = await apiRequest("/api/ws/script/restore/stage", {
        method: "POST",
        body: buildScriptRestorePayload(),
      });
      if (res.detail) {
        state.detailData = res.detail;
        renderScriptPendingRestoresBanner(res.detail);
        renderScriptDetailOnlineState();
      } else {
        await refreshCurrentDetail();
      }
      showToast("已生成脚本恢复确认副本，请在顶部横幅确认后应用到原文件", "ok");
      dom.tsPendingRestoreSection.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(dom.scriptRestoreStageBtn, false);
    }
  }

export {
  normalizeScriptDiffParam, populateScriptCompareSelectors, renderScriptDiffView, runScriptDiff,
  runScriptRestorePreview, stageScriptRestore, syncScriptRestoreModeUI, updateScriptRestorePlanBar,
};
