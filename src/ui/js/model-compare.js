import { apiRequest, setButtonBusy } from "./api.js";
import { refreshCurrentDetail } from "./modals.js";
import { renderPendingRestoresBanner } from "./model-detail.js";
import { GEOMETRY_LABELS, dom, state } from "./state.js";
import {
  baseName, escapeHtml, formatNumber, showToast, sortedVersionsNewestFirst, stripGuidNoise,
  unitInfo,
} from "./utils.js";

  // ==================== 模型子标签 2：图层对比与局部恢复 ====================
  function populateModelCompareSelectors(detail, { preserveCompare = false } = {}) {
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
    fillSelect(dom.compareOldSelect, oldOpts);
    fillSelect(dom.compareNewSelect, newOpts);

    const hasOld = preserveCompare && oldOpts.some((o) => o.value === state.compare.oldVersion);
    const hasNew = preserveCompare && newOpts.some((o) => o.value === state.compare.newVersion);

    if (hasOld && hasNew) {
      dom.compareOldSelect.value = state.compare.oldVersion;
      dom.compareNewSelect.value = state.compare.newVersion;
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
      state.compare.oldVersion = defOld;
      state.compare.newVersion = defNew;
      if (defOld) dom.compareOldSelect.value = defOld;
      if (defNew) dom.compareNewSelect.value = defNew;
    }
  }

  function pairKey(modelPath, oldVer, newVer) {
    return `${modelPath}::${oldVer}::${newVer}`;
  }

  async function runCompareLayers({ autoSelectFirst = true, silent = false } = {}) {
    if (!state.wsRoot || !state.detailPath || !state.health.rhino_online) return;
    const modelPath = state.detailPath;
    const oldVer = dom.compareOldSelect.value;
    const newVer = dom.compareNewSelect.value;
    if (!oldVer || !newVer) return;
    if (oldVer === newVer) {
      if (!silent) showToast("请选择两份不同的版本或当前工作文件进行对比", "info");
      dom.compareLayersList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">源版本与目标相同</p>
          <p class="empty-desc">请在上方选择两个不同的版本（或将目标设为「当前工作文件」）。</p>
        </div>
      `;
      showDiffPanelState("empty");
      return;
    }

    state.compare.modelPath = modelPath;
    state.compare.oldVersion = oldVer;
    state.compare.newVersion = newVer;

    setButtonBusy(dom.runCompareLayersBtn, true, "对比中…");
    try {
      const res = await apiRequest("/api/ws/model/layers", {
        method: "POST",
        body: { ws: state.wsRoot, path: modelPath, old: oldVer, new: newVer },
      });
      if (state.detailPath !== modelPath) return;

      state.compare.sourceUnits = res.source_units || "Millimeters";
      state.compare.targetUnits = res.target_units || "Millimeters";
      state.compare.layers = Array.isArray(res.layers) ? res.layers : [];
      state.compare.loadedPairKey = pairKey(modelPath, oldVer, newVer);

      const su = unitInfo(state.compare.sourceUnits);
      const tu = unitInfo(state.compare.targetUnits);
      dom.compareUnitsBadge.classList.remove("hidden");
      if (state.compare.sourceUnits !== state.compare.targetUnits) {
        dom.compareUnitsBadge.textContent = `单位不一致：${su.cn} → ${tu.cn}`;
        dom.compareUnitsBadge.className = "mini-pill danger";
      } else {
        dom.compareUnitsBadge.textContent = `单位：${tu.cn}`;
        dom.compareUnitsBadge.className = "mini-pill neutral";
      }

      renderCompareLayersList();

      const stillExists = state.compare.layers.some((l) => l.id === state.compare.selectedLayerId);
      if (stillExists) {
        await selectCompareLayer(state.compare.selectedLayerId);
      } else if (autoSelectFirst && state.compare.layers.length > 0) {
        const firstInteresting =
          state.compare.layers.find((l) => (l.changed_count || 0) > 0 || (l.affected_count || 0) > 0) ||
          state.compare.layers[0];
        await selectCompareLayer(firstInteresting.id);
      } else {
        state.compare.selectedLayerId = "";
        showDiffPanelState("empty");
      }
    } catch (err) {
      if (!silent) showToast(err.message, "error");
      dom.compareLayersList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">图层对比未完成</p>
          <p class="empty-desc">${escapeHtml(err.message)}</p>
        </div>
      `;
    } finally {
      setButtonBusy(dom.runCompareLayersBtn, false);
    }
  }

  function layerDisplayName(layer) {
    const newer = layer.new;
    const older = layer.old;
    return (newer && (newer.full_path || newer.name)) || (older && (older.full_path || older.name)) || "未命名图层";
  }

  function renderCompareLayersList() {
    const layers = state.compare.layers || [];
    dom.compareLayerCount.textContent = String(layers.length);

    if (layers.length === 0) {
      dom.compareLayersList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">未发现模型图层</p>
          <p class="empty-desc">请确认两个版本中存在有效图层。</p>
        </div>
      `;
      return;
    }

    const pKey = pairKey(state.compare.modelPath, state.compare.oldVersion, state.compare.newVersion);
    dom.compareLayersList.innerHTML = "";

    layers.forEach((layer) => {
      const isSel = layer.id === state.compare.selectedLayerId;
      const cached = state.compare.cache.get(`${pKey}::${layer.id}`);
      const oldCount = layer.old ? layer.old.object_count : null;
      const newCount = layer.new ? layer.new.object_count : null;
      const changedCount = layer.changed_count;
      const affectedCount = layer.affected_count;

      let statusBadgeHtml = '<span class="mini-pill ok">无变化</span>';
      if (!layer.matched_by_id) {
        statusBadgeHtml = layer.old
          ? '<span class="mini-pill danger">目标已删除</span>'
          : '<span class="mini-pill info">目标新增</span>';
      } else if (cached && cached.preview && !cached.preview.can_execute) {
        statusBadgeHtml = '<span class="mini-pill danger">存在阻断</span>';
      } else if (affectedCount > 0) {
        statusBadgeHtml = `<span class="mini-pill danger">图块波及 ${affectedCount}</span>`;
      } else if (changedCount > 0) {
        statusBadgeHtml = `<span class="mini-pill warn">变动 ${changedCount} 件</span>`;
      } else if (changedCount == null) {
        statusBadgeHtml = oldCount !== newCount
          ? '<span class="mini-pill warn">构件数有变</span>'
          : '<span class="mini-pill neutral">点击查看</span>';
      } else if (layer.renamed || layer.full_path_changed) {
        statusBadgeHtml = '<span class="mini-pill warn">已改名</span>';
      }

      const countText =
        oldCount != null && newCount != null
          ? oldCount === newCount
            ? `${newCount} 件构件`
            : `${oldCount} → ${newCount} 件构件`
          : `${oldCount != null ? oldCount : newCount} 件构件`;

      const renameLine =
        layer.renamed || layer.full_path_changed
          ? `<div class="layer-row-rename">${escapeHtml(layer.old.full_path || layer.old.name)} → ${escapeHtml(layer.new.full_path || layer.new.name)}</div>`
          : "";

      const row = document.createElement("button");
      row.type = "button";
      row.className = `layer-row${isSel ? " active" : ""}`;
      row.innerHTML = `
        <div class="layer-row-top">
          <span class="layer-row-name" title="${escapeHtml(layerDisplayName(layer))}">${escapeHtml(layerDisplayName(layer))}</span>
          ${statusBadgeHtml}
        </div>
        ${renameLine}
        <div class="layer-row-bottom tabular-nums">
          <span>${escapeHtml(countText)}</span>
          ${layer.index_changed ? "<span>图层顺序有调整</span>" : ""}
        </div>
      `;
      row.addEventListener("click", () => selectCompareLayer(layer.id));
      dom.compareLayersList.appendChild(row);
    });
  }

  function showDiffPanelState(mode) {
    dom.diffEmptyState.classList.toggle("hidden", mode !== "empty");
    dom.diffLoadingState.classList.toggle("hidden", mode !== "loading");
    dom.diffContentArea.classList.toggle("hidden", mode !== "content");
  }

  // 严格串行：先 /api/ws/model/diff，校验未过期后再 /api/ws/model/restore/preview，杜绝并发请求 Rhino
  async function selectCompareLayer(layerId) {
    state.compare.selectedLayerId = layerId;
    renderCompareLayersList();

    const modelPath = state.compare.modelPath;
    const oldVer = state.compare.oldVersion;
    const newVer = state.compare.newVersion;
    const cacheKey = `${pairKey(modelPath, oldVer, newVer)}::${layerId}`;

    if (state.compare.cache.has(cacheKey)) {
      const cached = state.compare.cache.get(cacheKey);
      state.compare.diff = cached.diff;
      state.compare.preview = cached.preview;
      renderDiffAndPreview();
      return;
    }

    showDiffPanelState("loading");
    try {
      const reqBody = {
        ws: state.wsRoot,
        path: modelPath,
        old: oldVer,
        new: newVer,
        layer: layerId,
      };
      const diffRes = await apiRequest("/api/ws/model/diff", { method: "POST", body: reqBody });
      if (
        state.detailPath !== modelPath ||
        state.compare.selectedLayerId !== layerId ||
        state.compare.oldVersion !== oldVer ||
        state.compare.newVersion !== newVer
      ) {
        return;
      }

      const previewRes = await apiRequest("/api/ws/model/restore/preview", { method: "POST", body: reqBody });
      state.compare.cache.set(cacheKey, { diff: diffRes, preview: previewRes });
      if (
        state.detailPath !== modelPath ||
        state.compare.selectedLayerId !== layerId ||
        state.compare.oldVersion !== oldVer ||
        state.compare.newVersion !== newVer
      ) {
        return;
      }

      state.compare.diff = diffRes;
      state.compare.preview = previewRes;
      renderCompareLayersList();
      renderDiffAndPreview();
    } catch (err) {
      if (state.compare.selectedLayerId !== layerId || state.detailPath !== modelPath) return;
      showToast(err.message, "error");
      showDiffPanelState("empty");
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

    const layer = preview.layer || diff.layer || state.compare.layers.find((l) => l.id === state.compare.selectedLayerId) || {};
    const title = layerDisplayName(layer);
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
      dom.stageRestoreBtn.disabled = false;
    }
  }

  async function stageRestoreCurrentLayer() {
    if (!state.wsRoot || !state.detailPath || !state.compare.selectedLayerId) return;
    setButtonBusy(dom.stageRestoreBtn, true, "正在生成确认副本…");
    try {
      const res = await apiRequest("/api/ws/model/restore/stage", {
        method: "POST",
        body: {
          ws: state.wsRoot,
          path: state.detailPath,
          old: state.compare.oldVersion,
          new: state.compare.newVersion,
          layer: state.compare.selectedLayerId,
        },
      });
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
    }
  }

export {
  pairKey, populateModelCompareSelectors, renderDiffAndPreview, runCompareLayers,
  stageRestoreCurrentLayer,
};
