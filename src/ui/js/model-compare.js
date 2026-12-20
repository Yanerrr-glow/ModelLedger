import { comparisonBase, newestNodes } from "./version-tree.js";
import { apiRequest, modelVersionQuery, setButtonBusy } from "./api.js";
import { refreshCurrentDetail } from "./modals.js";
import { getOrderedLayerRows } from "./model-checkout.js";
import { renderPendingRestoresBanner } from "./model-detail.js";
import { GEOMETRY_LABELS, dom, state } from "./state.js";
import {
  baseName, escapeHtml, formatNumber, showToast, stripGuidNoise,
  unitInfo,
} from "./utils.js";

  // ==================== 模型子标签 2：图层对比与局部恢复 ====================
  function populateModelCompareSelectors(detail, { preserveCompare = false } = {}) {
    const st = detail.status || {};
    const versions = newestNodes(st.versions || []);

    const oldOpts = versions.map((v) => ({
      value: v.version_id,
      label: `${v.version_id}${v.version_id === st.head ? "（当前）" : ""}${v.expired ? " · 快照已清理" : v.kind === "checkpoint" ? " · 检查点" : ""} — ${v.message || "无备注"}`,
    }));

    const newOpts = [
      {
        value: "working",
        label: `当前工作文件（${detail.name || baseName(detail.rel_path)}）`,
      },
      ...versions.map((v) => ({
        value: v.version_id,
        label: `${v.version_id}${v.version_id === st.head ? "（当前）" : ""}${v.expired ? " · 快照已清理" : v.kind === "checkpoint" ? " · 检查点" : ""} — ${v.message || "无备注"}`,
      })),
    ];

    const fillSelect = (sel, opts) => {
      sel.innerHTML = opts.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join("");
    };
    fillSelect(dom.compareOldSelect, oldOpts);
    fillSelect(dom.compareNewSelect, newOpts);

    const hasOld = preserveCompare && oldOpts.some((o) => o.value === state.compare.oldVersion);
    const hasNew = preserveCompare && newOpts.some((o) => o.value === state.compare.newVersion);

    if (hasOld && hasNew) {
      dom.compareOldSelect.value = state.compare.oldVersion;
      dom.compareNewSelect.value = state.compare.newVersion;
    } else {
      const current = versions.find(v => v.version_id === st.head) || versions[0];
      let defOld = current?.version_id || "";
      let defNew = "working";
      if (st.working_file_dirty && state.health.rhino_online) {
        defOld = st.head || defOld;
        defNew = "working";
      } else if (versions.length >= 2) {
        defNew = current.version_id;
        defOld = comparisonBase(versions, current) || versions.find(v => v !== current).version_id;
      } else {
        defOld = versions[0] ? versions[0].version_id : "";
        defNew = "working";
      }
      state.compare.oldVersion = defOld;
      state.compare.newVersion = defNew;
      if (defOld) dom.compareOldSelect.value = defOld;
      if (defNew) dom.compareNewSelect.value = defNew;
    }
  }

  function pairKey(modelPath, oldVer, newVer) {
    return JSON.stringify([state.wsRoot, state.detailData?.model_id, modelPath, oldVer, newVer]);
  }

  function usesWorkingFile() {
    return dom.compareOldSelect.value === "working" || dom.compareNewSelect.value === "working";
  }

  function renderCompareOnlineState() {
    const online = state.health.rhino_online;
    const workingBlocked = !online && usesWorkingFile();
    dom.compareWorkingOfflineHint.classList.toggle("hidden", !workingBlocked);
    dom.compareRestoreOfflineHint.classList.toggle("hidden", online);
    dom.runCompareLayersBtn.disabled = workingBlocked || Boolean(dom.runCompareLayersBtn.dataset.origHtml);
    dom.compareLayersList.querySelectorAll(".layer-restore-btn").forEach((button) => {
      button.disabled = !online || workingBlocked;
      button.parentElement.title = online ? "" : "连接 Rhino 后才能局部恢复";
    });
    dom.stageRestoreBtn.disabled = !online || Boolean(dom.stageRestoreBtn.dataset.origHtml)
      || !canStageCurrentRestore();
  }

  function resetRestoreDetails() {
    state.compare.restoreSeq += 1;
    state.compare.selectedLayerId = "";
    state.compare.diff = null;
    state.compare.preview = null;
    showDiffPanelState("empty");
  }

  function resetModelCompare() {
    state.compare.compareSeq += 1;
    state.compare.result = null;
    state.compare.loadedPairKey = "";
    setButtonBusy(dom.runCompareLayersBtn, false);
    dom.compareUnitsBadge.classList.add("hidden");
    dom.compareLayerCount.textContent = "0";
    dom.compareLayersList.replaceChildren();
    resetRestoreDetails();
  }

  function fetchSavedLayerChanges(detail, oldVersion, newVersion) {
    const query = modelVersionQuery(detail, { old: oldVersion, new: newVersion });
    return apiRequest(`/api/ws/model/layer-changes?${query}`);
  }

  function workingLayerStates(layer) {
    if (!layer.matched_by_id) return [layer.old ? "deleted" : "added"];
    const states = [];
    if (layer.renamed) states.push("renamed");
    if (layer.parent_changed) states.push("moved");
    if (layer.changed_count > 0) states.push("content_modified");
    if (layer.affected_count > 0) states.push("block_impact");
    if (layer.index_changed) states.push("attributes_modified");
    return states.length ? states : ["unchanged"];
  }

  async function runCompareLayers({ silent = false } = {}) {
    const detail = state.detailData;
    if (!state.wsRoot || !detail?.tracked) return;
    const ws = state.wsRoot;
    const modelPath = detail.rel_path;
    const oldVer = dom.compareOldSelect.value;
    const newVer = dom.compareNewSelect.value;
    resetModelCompare();
    state.compare.oldVersion = oldVer;
    state.compare.newVersion = newVer;
    renderCompareOnlineState();
    if (!oldVer || !newVer || (!state.health.rhino_online && usesWorkingFile())) return;
    if (oldVer === newVer) {
      dom.compareLayersList.textContent = "请选择两个不同的版本或将目标设为当前工作文件。";
      return;
    }

    const seq = state.compare.compareSeq;
    const current = () => seq === state.compare.compareSeq && state.wsRoot === ws
      && state.detailData?.model_id === detail.model_id && state.detailPath === modelPath
      && dom.compareOldSelect.value === oldVer && dom.compareNewSelect.value === newVer;
    setButtonBusy(dom.runCompareLayersBtn, true, "对比中…");
    try {
      const working = usesWorkingFile();
      const result = working
        ? await apiRequest("/api/ws/model/layers", {
            method: "POST", body: { ws, path: modelPath, old: oldVer, new: newVer },
          })
        : await fetchSavedLayerChanges(detail, oldVer, newVer);
      if (!current()) return;
      state.compare.loadedPairKey = pairKey(modelPath, oldVer, newVer);
      state.compare.result = working ? {
        source: "working",
        layers: result.layers.map((layer) => ({ ...layer, states: workingLayerStates(layer) })),
      } : result;
      dom.compareUnitsBadge.classList.toggle("hidden", !working);
      if (working) {
        const sameUnits = result.source_units === result.target_units;
        const from = unitInfo(result.source_units).cn;
        const to = unitInfo(result.target_units).cn;
        dom.compareUnitsBadge.textContent = sameUnits ? `单位：${to}` : `单位不一致：${from} → ${to}`;
        dom.compareUnitsBadge.className = `mini-pill ${sameUnits ? "neutral" : "danger"}`;
      }
      renderCompareLayersList();
    } catch (error) {
      if (!current()) return;
      dom.compareLayersList.textContent = `图层对比未完成，${error.message}`;
      if (!silent) showToast(error.message, "error");
    } finally {
      if (current()) {
        setButtonBusy(dom.runCompareLayersBtn, false);
        renderCompareOnlineState();
      }
    }
  }

  const LAYER_STATES = {
    added: ["新增", "info"], deleted: ["删除", "danger"], content_modified: ["内容修改", "warn"],
    renamed: ["更名", "purple"], moved: ["移动", "purple"], attributes_modified: ["属性修改", "warn"],
    unverified: ["未核实", "warn"], block_impact: ["图块波及", "danger"],
  };

  const COMPARISON_HINTS = {
    cache: "当前仅比较预览摘要，几何细节、图层属性和共享资源未逐项核实。请为缺少索引的版本补建图层索引。",
    working: "工作文件比较以对象变化为主，图层属性和共享资源未逐项核实。",
  };

  const SHARED_LABELS = {
    units_and_tolerances: "单位与公差", document_strings: "文档字符串", materials: "材质",
    block_definitions: "图块定义", groups: "组", linetypes: "线型", hatch_patterns: "填充图案",
    dimension_styles: "标注样式",
  };

  function layerChangeMarkup({ layer, path, name, depth }, statuses, canRestore) {
    const { change } = layer;
    const before = change.old?.object_count;
    const after = change.new?.object_count;
    const counts = before == null || after == null || before === after
      ? `${after ?? before ?? "—"} 件` : `${before} → ${after} 件`;
    const badges = statuses.map(([label, color, reason]) => {
      const title = reason ? ` title="${escapeHtml(reason)}"` : "";
      return `<span class="mini-pill ${color}"${title}>${label}</span>`;
    }).join("");
    const pathChanged = change.old && change.new && change.old.full_path !== change.new.full_path;
    return `
      <div class="cached-layer-row layer-change-row" data-layer-depth="${depth}">
        <div>
          <div class="cached-layer-name" title="${escapeHtml(path)}">${escapeHtml(name)}</div>
          ${pathChanged ? `<div class="layer-row-rename">${escapeHtml(change.old.full_path)} → ${escapeHtml(path)}</div>` : ""}
        </div>
        <div class="cached-layer-right">
          ${badges}<span class="count-pill tabular-nums">${escapeHtml(counts)}</span>
          ${canRestore ? `<span><button type="button" class="btn btn-secondary btn-sm layer-restore-btn"
             data-layer-id="${escapeHtml(change.id)}">局部恢复此图层…</button></span>` : ""}
        </div>
      </div>`;
  }

  function silentLayerBadge(source, reason) {
    if (source === "working") return ["对象无变化", "neutral", "图层属性及共享资源未逐项核实"];
    if (source === "cache") return ["摘要未发现变化", "neutral", reason];
    return ["无变化", "neutral", "图层索引未发现变化"];
  }

  function renderLayerChanges(container, result, { onRestore } = {}) {
    const layers = result.layers.map((change) => ({ ...(change.new || change.old), change }));
    const rows = getOrderedLayerRows(layers);
    const visible = [];
    const silent = [];
    for (const row of rows) {
      const { states, reason } = row.layer.change;
      const detected = states.filter((status) => status !== "unchanged" && status !== "unverified");
      if (!result.missing_layer_data && !detected.length) {
        silent.push(layerChangeMarkup(row, [silentLayerBadge(result.source, reason)], Boolean(onRestore)));
      } else {
        const badges = detected.map((status) => LAYER_STATES[status]);
        if (result.missing_layer_data) {
          badges.push([...LAYER_STATES.unverified, reason || "至少一个版本缺少图层清单"]);
        }
        visible.push(layerChangeMarkup(row, badges, Boolean(onRestore)));
      }
    }
    const resources = Object.entries(result.shared || {});
    const changed = resources.filter(([, status]) => status === "changed").map(([key]) => SHARED_LABELS[key]);
    const sharedStatus = resources.some(([, status]) => status === "unverified") ? "未核实"
      : changed.length ? `${changed.join("、")}有变化` : "未发现变化";
    const hint = COMPARISON_HINTS[result.source];
    const summary = visible.length ? `另有 ${silent.length} 个图层未发现变化`
      : `${silent.length} 个图层均未发现变化`;
    container.innerHTML = `
      ${result.missing_layer_data ? '<p class="field-hint text-warn">至少一个版本缺少图层清单，图层变化未核实。</p>' : ""}
      ${hint ? `<p class="field-hint">${hint}</p>` : ""}
      ${!hint && resources.length ? `<p class="field-hint">共享资源 · ${sharedStatus}</p>` : ""}
      ${visible.length ? `<div class="cached-layers-list">${visible.join("")}</div>` : ""}
      ${silent.length ? `<details class="tech-details"><summary>${summary}</summary>
        <div class="cached-layers-list">${silent.join("")}</div></details>` : ""}
      ${!rows.length && !result.missing_layer_data ? '<p class="field-hint">这两个版本没有图层。</p>' : ""}`;
    container.querySelectorAll("[data-layer-depth]").forEach((el) => {
      el.style.setProperty("--layer-depth", el.dataset.layerDepth);
    });
    if (onRestore) {
      container.querySelectorAll(".layer-restore-btn").forEach((button) => {
        button.addEventListener("click", () => onRestore(button.dataset.layerId));
      });
    }
  }

  function renderCompareLayersList() {
    const result = state.compare.result;
    if (!result) return;
    dom.compareLayerCount.textContent = String(result.layers.length);
    renderLayerChanges(dom.compareLayersList, result, { onRestore: startLayerRestore });
    renderCompareOnlineState();
  }

  function showDiffPanelState(mode) {
    dom.restoreDetailsPanel.classList.toggle("hidden", mode === "empty");
    dom.diffLoadingState.classList.toggle("hidden", mode !== "loading");
    dom.diffContentArea.classList.toggle("hidden", mode !== "content");
  }

  async function startLayerRestore(layerId) {
    if (!state.health.rhino_online || !state.compare.loadedPairKey
        || state.compare.loadedPairKey !== pairKey(state.detailPath, dom.compareOldSelect.value, dom.compareNewSelect.value)) return;
    resetRestoreDetails();
    const { oldVersion: old, newVersion: newer, loadedPairKey, restoreSeq } = state.compare;
    state.compare.selectedLayerId = layerId;
    const body = { ws: state.wsRoot, path: state.detailPath, old, new: newer, layer: layerId };
    const current = () => state.compare.restoreSeq === restoreSeq && state.detailPath === body.path
      && state.compare.loadedPairKey === loadedPairKey && state.wsRoot === body.ws;
    showDiffPanelState("loading");
    dom.restoreDetailsPanel.scrollIntoView({ block: "nearest" });
    try {
      const diff = await apiRequest("/api/ws/model/diff", { method: "POST", body });
      if (!current()) return;
      const preview = await apiRequest("/api/ws/model/restore/preview", { method: "POST", body });
      if (!current()) return;
      state.compare.diff = diff;
      state.compare.preview = preview;
      state.compare.targetUnits = diff.target_units || "Millimeters";
      renderDiffAndPreview();
    } catch (error) {
      if (!current()) return;
      showToast(error.message, "error");
      resetRestoreDetails();
    }
  }

  function formatGeometryType(obj) {
    const meta = obj.new || obj.old || {};
    const raw = meta.geometry_type || "";
    return GEOMETRY_LABELS[raw] || raw || "构件";
  }

  function describeObjectStatus(obj) {
    const status = obj.status;
    const changes = obj.changes || [];
    if (status === "added") return { label: "新增", cls: "ok" };
    if (status === "deleted") return { label: "删除", cls: "danger" };
    if (status === "moved_layer") return { label: "跨层移动", cls: "purple" };
    if (status === "changed_membership") return { label: "归属变化", cls: "danger" };
    if (status === "unchanged") return { label: "未变化", cls: "neutral" };
    const hasGeo = changes.includes("geometry") || changes.includes("geometry_user_data");
    const hasAttr = changes.includes("attributes");
    if (hasGeo && hasAttr) return { label: "几何与属性改动", cls: "warn" };
    if (hasGeo) return { label: "位置/几何改动", cls: "warn" };
    if (hasAttr) return { label: "属性改动", cls: "info" };
    return { label: "已改动", cls: "warn" };
  }

  function describeObjectDeltaHtml(obj, unitAbbr) {
    const status = obj.status;
    if (status === "unchanged") return '<span class="text-muted">与旧版本一致，保持不变</span>';
    if (status === "added") return '<span class="delta-human">目标版本中新增（恢复此图层后将移除）</span>';
    if (status === "deleted") return '<span class="delta-human">旧版本中存在、目标已删除（恢复后将补回）</span>';
    if (status === "moved_layer") return '<span class="delta-human text-danger">同一构件已跨图层移动，为防影响其他图层已阻断自动恢复</span>';
    if (status === "changed_membership") return '<span class="delta-human text-danger">在独立构件与图块内部成员间发生切换，无法局部写回</span>';

    const parts = [];
    const coordParts = [];
    const delta = obj.delta_new_minus_old || {};
    const centerDelta = delta.bbox_center;
    const suffix = unitAbbr ? ` ${unitAbbr}` : "";

    if (Array.isArray(centerDelta) && centerDelta.length === 3) {
      const [dx, dy, dz] = centerDelta;
      const eps = 0.01;
      const movePhrases = [];
      if (Math.abs(dx) > eps) {
        movePhrases.push(`${dx > 0 ? "向右" : "向左"}移动 ${formatNumber(Math.abs(dx))}${suffix}`);
        coordParts.push(`X ${dx > 0 ? "+" : ""}${formatNumber(dx)}${suffix}`);
      }
      if (Math.abs(dy) > eps) {
        movePhrases.push(`${dy > 0 ? "向前" : "向后"}移动 ${formatNumber(Math.abs(dy))}${suffix}`);
        coordParts.push(`Y ${dy > 0 ? "+" : ""}${formatNumber(dy)}${suffix}`);
      }
      if (Math.abs(dz) > eps) {
        movePhrases.push(`${dz > 0 ? "向上" : "向下"}移动 ${formatNumber(Math.abs(dz))}${suffix}`);
        coordParts.push(`Z ${dz > 0 ? "+" : ""}${formatNumber(dz)}${suffix}`);
      }
      if (movePhrases.length > 0) parts.push(movePhrases.join("，"));
    }

    if (obj.old && obj.new && obj.old.bbox_min && obj.old.bbox_max && obj.new.bbox_min && obj.new.bbox_max) {
      let sizeChanged = false;
      for (let i = 0; i < 3; i += 1) {
        const oldSpan = obj.old.bbox_max[i] - obj.old.bbox_min[i];
        const newSpan = obj.new.bbox_max[i] - obj.new.bbox_min[i];
        if (Math.abs(newSpan - oldSpan) > 0.01) {
          sizeChanged = true;
          break;
        }
      }
      if (sizeChanged) parts.push("外轮廓尺寸有调整");
    }

    const changes = obj.changes || [];
    if (changes.includes("geometry") && parts.length === 0) parts.push("几何形态或旋转姿态有改动");
    if (changes.includes("geometry_user_data")) parts.push("几何附加数据有改动");
    if (changes.includes("attributes")) {
      const oldName = obj.old ? obj.old.name || "" : "";
      const newName = obj.new ? obj.new.name || "" : "";
      if (oldName !== newName) {
        parts.push(`名称由「${oldName || "未命名"}」改为「${newName || "未命名"}」`);
      } else {
        parts.push("显示属性（颜色、标签或自定义信息）有改动");
      }
    }

    const humanLine = parts.length > 0 ? parts.join("；") : "构件有更新";
    const coordsLine = coordParts.length > 0 ? `<div class="delta-coords">${escapeHtml(coordParts.join("，"))}</div>` : "";
    return `<div class="delta-human">${escapeHtml(humanLine)}</div>${coordsLine}`;
  }

  function buildFriendlyBlockers(preview, blockDeps) {
    const items = [];
    const coveredNames = new Set();

    (blockDeps || []).forEach((dep) => {
      if (!dep.cross_layer_impact) return;
      const blockName = (dep.new && dep.new.name) || (dep.old && dep.old.name) || "未命名图块";
      coveredNames.add(blockName);
      const outsideAll = [
        ...((dep.other_layer_instances && dep.other_layer_instances.old) || []),
        ...((dep.other_layer_instances && dep.other_layer_instances.new) || []),
        ...(Array.isArray(dep.affected_components) ? dep.affected_components : []),
      ];
      const uniqueTargets = new Map();
      outsideAll.forEach((ref) => {
        const key = `${ref.layer_path || ""}::${ref.name || ref.object_id}`;
        if (!uniqueTargets.has(key)) {
          uniqueTargets.set(key, `「${ref.layer_path || "其他"}」图层的「${ref.name || "未命名构件"}」`);
        }
      });
      const impactedText = [...uniqueTargets.values()].join("、");
      items.push(`共用图块「${blockName}」的内容已被修改，若单独恢复会连累${impactedText || "其他图层的实例"}，因此禁止直接局部恢复。`);
    });

    ((preview && preview.blockers) || []).forEach((raw) => {
      if (raw.includes("波及层外实例")) {
        const covered = [...coveredNames].some((name) => raw.includes(name));
        if (covered) return;
      }
      items.push(stripGuidNoise(raw));
    });

    return items;
  }

  function mergeObjectsWithOperations(diffObjects, operations) {
    const byId = new Map();
    (diffObjects || []).forEach((obj) => byId.set(obj.object_id, obj));
    (operations || []).forEach((op) => {
      if (!byId.has(op.object_id)) {
        byId.set(op.object_id, {
          object_id: op.object_id,
          status: "unchanged",
          changes: [],
          old: { name: op.name, geometry_type: "" },
          new: { name: op.name, geometry_type: "" },
          delta_new_minus_old: {},
        });
      }
    });
    return [...byId.values()];
  }

  function renderDiffAndPreview() {
    const diff = state.compare.diff;
    const preview = state.compare.preview;
    if (!diff || !preview) {
      showDiffPanelState("empty");
      return;
    }

    showDiffPanelState("content");

    const layer = preview.layer || diff.layer || {};
    const title = layer.new?.full_path || layer.old?.full_path || "未命名图层";
    dom.diffLayerTitle.textContent = title;

    if (layer.renamed || layer.full_path_changed) {
      dom.diffLayerRenamePill.textContent = `改名：${layer.old.full_path || layer.old.name} → ${layer.new.full_path || layer.new.name}`;
      dom.diffLayerRenamePill.classList.remove("hidden");
    } else {
      dom.diffLayerRenamePill.classList.add("hidden");
    }

    const allObjects = mergeObjectsWithOperations(diff.objects, preview.operations);
    const counts = diff.counts || {};
    const unchangedCount = allObjects.filter((o) => o.status === "unchanged").length;

    const pills = [`<span class="mini-pill neutral tabular-nums">共 ${allObjects.length} 件构件</span>`];
    if (counts.modified) pills.push(`<span class="mini-pill warn tabular-nums">改动 ${counts.modified}</span>`);
    if (counts.added) pills.push(`<span class="mini-pill ok tabular-nums">新增 ${counts.added}</span>`);
    if (counts.deleted) pills.push(`<span class="mini-pill danger tabular-nums">删除 ${counts.deleted}</span>`);
    if (counts.moved_layer) pills.push(`<span class="mini-pill purple tabular-nums">跨层 ${counts.moved_layer}</span>`);
    if (counts.changed_membership) pills.push(`<span class="mini-pill danger tabular-nums">归属变化 ${counts.changed_membership}</span>`);
    if (unchangedCount) pills.push(`<span class="mini-pill neutral tabular-nums">未变 ${unchangedCount}</span>`);
    dom.diffSummaryPills.innerHTML = pills.join("");

    dom.filterAllBtn.classList.toggle("active", !state.compare.filterChangedOnly);
    dom.filterChangedBtn.classList.toggle("active", state.compare.filterChangedOnly);

    const blockDeps = (diff.block_dependencies && diff.block_dependencies.length ? diff.block_dependencies : preview.block_dependencies) || [];
    const friendlyBlockers = buildFriendlyBlockers(preview, blockDeps);
    const hasCrossImpact = blockDeps.some((d) => d.cross_layer_impact);

    if (!preview.can_execute || friendlyBlockers.length > 0) {
      dom.blockerAlertCard.classList.remove("hidden");
      dom.blockerAlertTitle.textContent = hasCrossImpact
        ? "检测到共用图块跨层波及，已拦截本次局部恢复"
        : "检测到安全阻断项，暂时无法恢复该图层";
      dom.blockerAlertList.innerHTML = friendlyBlockers.map((msg) => `<li>${escapeHtml(msg)}</li>`).join("");
      dom.safeBlockBanner.classList.add("hidden");
    } else {
      dom.blockerAlertCard.classList.add("hidden");
      if (blockDeps.length > 0) {
        const names = blockDeps
          .map((d) => `「${(d.new && d.new.name) || (d.old && d.old.name) || "未命名图块"}」`)
          .join("、");
        dom.safeBlockBannerText.textContent = `当前图层引用了 ${blockDeps.length} 个图块（${names}），图块定义未被改写，不会波及其他图层。`;
        dom.safeBlockBanner.classList.remove("hidden");
      } else {
        dom.safeBlockBanner.classList.add("hidden");
      }
    }

    const opMap = new Map((preview.operations || []).map((op) => [op.object_id, op]));
    const uAbbr = unitInfo(state.compare.targetUnits).abbr;
    const sortedObjects = [...allObjects].sort((a, b) => {
      const aChanged = a.status !== "unchanged" ? 0 : 1;
      const bChanged = b.status !== "unchanged" ? 0 : 1;
      if (aChanged !== bChanged) return aChanged - bChanged;
      const aName = (a.new && a.new.name) || (a.old && a.old.name) || "";
      const bName = (b.new && b.new.name) || (b.old && b.old.name) || "";
      return aName.localeCompare(bName, "zh-CN");
    });

    const visibleObjects = state.compare.filterChangedOnly
      ? sortedObjects.filter((o) => o.status !== "unchanged")
      : sortedObjects;

    if (visibleObjects.length === 0) {
      dom.diffObjectsTbody.innerHTML = `
        <tr>
          <td colspan="4" class="empty-cell">
            ${allObjects.length === 0 ? "该图层在两个版本中均无顶层构件" : "该图层中没有发生变化的构件"}
          </td>
        </tr>
      `;
    } else {
      dom.diffObjectsTbody.innerHTML = visibleObjects
        .map((obj) => {
          const displayName = (obj.new && obj.new.name) || (obj.old && obj.old.name) || "未命名构件";
          const stInfo = describeObjectStatus(obj);
          const op = opMap.get(obj.object_id);
          const isBlockedRow = Boolean(op && op.reason && obj.status !== "unchanged" && op.action === "skip");
          const rowCls = isBlockedRow ? "row-blocked" : obj.status !== "unchanged" ? "row-changed" : "";
          const blockTag =
            (obj.new && obj.new.parent_idef_id) || (obj.old && obj.old.parent_idef_id)
              ? '<div class="obj-sub">引用图块定义</div>'
              : "";
          return `
            <tr class="${rowCls}">
              <td>
                <div class="obj-name">${escapeHtml(displayName)}</div>
                ${blockTag}
              </td>
              <td>${escapeHtml(formatGeometryType(obj))}</td>
              <td><span class="mini-pill ${stInfo.cls}">${escapeHtml(stInfo.label)}</span></td>
              <td>${describeObjectDeltaHtml(obj, uAbbr)}</td>
            </tr>
          `;
        })
        .join("");
    }

    // 折叠技术信息
    const mapping = preview.mapping || {};
    const risks = preview.risks || [];
    const rawBlockers = preview.blockers || [];
    dom.diffTechContent.innerHTML = `
      <div class="tech-row"><span class="tech-key">图层标识</span><span class="tech-val">${escapeHtml(mapping.layer_id || layer.id || "—")}</span></div>
      <div class="tech-row"><span class="tech-key">索引映射</span><span class="tech-val">旧索引 ${escapeHtml(mapping.old_index ?? "—")} → 目标索引 ${escapeHtml(mapping.target_index ?? "—")}</span></div>
      <div class="tech-row"><span class="tech-key">构件标识</span><span class="tech-val">${escapeHtml(allObjects.map((o) => `${(o.new || o.old || {}).name || "未命名"}: ${o.object_id}`).join(" | ") || "无")}</span></div>
      ${
        blockDeps.length > 0
          ? `<div class="tech-row"><span class="tech-key">图块定义</span><span class="tech-val">${escapeHtml(blockDeps.map((d) => `${(d.new || d.old || {}).name || "未命名"}: ${d.definition_id}`).join(" | "))}</span></div>`
          : ""
      }
      ${
        rawBlockers.length > 0
          ? `<div class="tech-row"><span class="tech-key">原始拦截信息</span><span class="tech-val">${escapeHtml(rawBlockers.join("；"))}</span></div>`
          : ""
      }
      ${
        risks.length > 0
          ? `<div class="tech-row"><span class="tech-key">核验范围说明</span><span class="tech-val">${escapeHtml(risks.join("；"))}</span></div>`
          : ""
      }
    `;

    // 底部操作条
    const pCounts = preview.counts || {};
    const nReplace = pCounts.replace || 0;
    const nAdd = pCounts.add || 0;
    const nDelete = pCounts.delete || 0;
    const nSkip = pCounts.skip || 0;
    const actionableTotal = nReplace + nAdd + nDelete;

    if (!preview.can_execute) {
      dom.restorePlanTitle.textContent = `已拦截，无法恢复（共 ${friendlyBlockers.length || 1} 项原因）`;
      dom.restorePlanTitle.classList.add("is-blocked");
      dom.restorePlanSub.textContent = "请先处理上方红牌提示中的跨层波及或安全阻断项";
      dom.stageRestoreBtn.disabled = true;
    } else if (actionableTotal === 0) {
      dom.restorePlanTitle.textContent = "该图层与旧版本一致，无需恢复";
      dom.restorePlanTitle.classList.remove("is-blocked");
      dom.restorePlanSub.textContent = `共 ${nSkip} 件构件均无变动`;
      dom.stageRestoreBtn.disabled = true;
    } else {
      const phrases = [];
      if (nReplace) phrases.push(`替换 ${nReplace} 件`);
      if (nAdd) phrases.push(`补回 ${nAdd} 件`);
      if (nDelete) phrases.push(`移除 ${nDelete} 件`);
      if (nSkip) phrases.push(`保持 ${nSkip} 件不变`);
      dom.restorePlanTitle.textContent = `恢复预览：将${phrases.join("，")}`;
      dom.restorePlanTitle.classList.remove("is-blocked");
      dom.restorePlanSub.textContent = `从 ${state.compare.oldVersion} 生成「${title}」局部恢复确认副本，不会污染模型目录或立即改动原文件`;
      dom.stageRestoreBtn.disabled = !state.health.rhino_online || Boolean(dom.stageRestoreBtn.dataset.origHtml);
    }
  }

  function canStageCurrentRestore() {
    const preview = state.compare.preview;
    return preview?.can_execute && ["add", "replace", "delete"].some((key) => preview.counts?.[key] > 0);
  }

  async function stageRestoreCurrentLayer() {
    if (!state.wsRoot || !state.detailPath || !state.compare.selectedLayerId
        || !state.health.rhino_online || !canStageCurrentRestore()) return;
    const body = {
      ws: state.wsRoot, path: state.detailPath, old: state.compare.oldVersion,
      new: state.compare.newVersion, layer: state.compare.selectedLayerId,
    };
    setButtonBusy(dom.stageRestoreBtn, true, "正在生成确认副本…");
    try {
      const res = await apiRequest("/api/ws/model/restore/stage", {
        method: "POST", body,
      });
      if (state.wsRoot !== body.ws || state.detailPath !== body.path) return;
      if (res.detail) {
        state.detailData = res.detail;
        renderPendingRestoresBanner(res.detail);
      } else {
        await refreshCurrentDetail();
      }
      showToast("已生成局部恢复确认副本，可在顶部横幅打开 Rhino 检查并决定是否应用", "ok");
      dom.pendingRestoreSection.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(dom.stageRestoreBtn, false);
      renderCompareOnlineState();
    }
  }

export {
  fetchSavedLayerChanges, pairKey, populateModelCompareSelectors, renderCompareOnlineState,
  renderDiffAndPreview, renderLayerChanges, resetModelCompare, runCompareLayers, stageRestoreCurrentLayer,
};
