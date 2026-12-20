import { apiRequest, cachedVersionLayers, loadVersionLayers, openPathInRhino } from "./api.js";
import { openFileDetail } from "./file-detail.js";
import { openCheckinModal, openExpandCheckoutModal, openReleaseModal } from "./modals.js";
import { renderModelSubtabVisibility } from "./model-detail.js";
import { LAYER_STRUCTURE_ID, dom, getRememberedOwner, state } from "./state.js";
import {
  avatarToneClass, baseName, copyText, escapeHtml, formatRelativeTime, showToast,
  sortedVersionsNewestFirst, versionMeta,
} from "./utils.js";
import { renderTopbarNavigation } from "./workspace.js";

  // ==================== 模型子标签 3：该模型的协作签出 ====================
  function latestVersion(detail) {
    const st = (detail && detail.status) || {};
    const versions = sortedVersionsNewestFirst(st.versions || []);
    return versions.find((v) => v.version_id === st.head) || versions[0];
  }

  function getLatestCachedLayersFromDetail(detail) {
    const head = latestVersion(detail);
    return head ? cachedVersionLayers(detail, head) ?? versionMeta(head).layers ?? [] : [];
  }

  function loadLatestVersionLayers(detail, ws = state.wsRoot) {
    const head = latestVersion(detail);
    return head ? loadVersionLayers(detail, head, ws) : Promise.resolve(null);
  }

  function getCheckoutScopeItems(checkout) {
    const items = Array.isArray(checkout.scope_items) ? checkout.scope_items.slice() : [];
    const knownIds = new Set(items.map((item) => item.id));
    for (const id of checkout.scope || []) {
      if (!knownIds.has(id)) {
        items.push({ id, path: checkout.scope_paths?.[id] || (id === checkout.container_id ? checkout.container_path : "") });
        knownIds.add(id);
      }
    }
    if (!items.length && (checkout.container_id || checkout.container_path)) {
      items.push({ id: checkout.container_id, path: checkout.container_path });
    }
    if (checkout.includes_structure && !items.some(isStructureScopeItem)) {
      items.push({ id: LAYER_STRUCTURE_ID, kind: "structure" });
    }
    return items;
  }

  function isStructureScopeItem(item) {
    return item.kind === "structure" || item.id === LAYER_STRUCTURE_ID;
  }

  function checkoutScopeItemLabel(item) {
    return isStructureScopeItem(item) ? "图层结构" : item.path || item.name || item.id || "未命名图层";
  }

  function renderCheckoutScope(checkout, prefix = "", extraClass = "") {
    const items = getCheckoutScopeItems(checkout);
    const pills = items.map((item) =>
      `<span class="mini-pill ${isStructureScopeItem(item) ? "purple" : "info"}">${escapeHtml(checkoutScopeItemLabel(item))}</span>`
    ).join("");
    return `<div class="checkout-scope${extraClass}">${prefix}${pills || '<span class="mini-pill neutral">范围未记录</span>'}</div>`;
  }

  function getCheckoutLocks(checkouts) {
    const byId = new Map();
    const byPath = new Map();
    checkouts.forEach((checkout) => {
      getCheckoutScopeItems(checkout).forEach((item) => {
        if (isStructureScopeItem(item)) {
          byId.set(LAYER_STRUCTURE_ID, checkout);
        } else {
          if (item.id) byId.set(item.id, checkout);
          if (item.path || item.name) byPath.set(item.path || item.name, { checkout, id: item.id });
        }
      });
    });
    return {
      structure: byId.get(LAYER_STRUCTURE_ID),
      layer(layer) {
        const pathLock = byPath.get(layer.full_path || layer.name);
        return byId.get(layer.id) || (pathLock && (!layer.id || !pathLock.id) ? pathLock.checkout : null);
      },
    };
  }

  function checkoutLayerValue(layer) {
    return layer.id || layer.full_path || layer.name || "";
  }

  function getOrderedLayerRows(layers) {
    const roots = new Map();
    layers.forEach((layer, idx) => {
      const path = layer.full_path || layer.name || "未命名图层";
      const parts = layer.full_path ? path.split("::") : [path];
      let siblings = roots;
      let node;
      for (const part of parts) {
        if (!siblings.has(part)) {
          siblings.set(part, { firstIndex: idx, rows: [], children: new Map() });
        }
        node = siblings.get(part);
        siblings = node.children;
      }
      node.rows.push({ layer, idx, path, name: parts.at(-1), depth: parts.length - 1 });
    });

    const ordered = [];
    function appendRows(siblings) {
      // Real siblings follow the Rhino table. Missing parents group paths using their first descendant's index.
      const index = (node) => node.rows[0]?.idx ?? node.firstIndex;
      for (const node of [...siblings.values()].sort((a, b) => index(a) - index(b))) {
        ordered.push(...node.rows);
        const parent = node.rows.at(-1);
        const firstChild = ordered.length;
        appendRows(node.children);
        if (parent && ordered.length > firstChild) parent.childrenEnd = ordered.length;
      }
    }
    appendRows(roots);
    return ordered;
  }

  function checkoutLockLabel(holder, currentCheckoutId) {
    if (!holder) return "";
    if (currentCheckoutId && holder.checkout_id === currentCheckoutId) return "已持有";
    return `已由 ${holder.owner || "其他协作者"} ${currentCheckoutId ? "占用" : "签出"}`;
  }

  function selectedCheckoutLayers(list) {
    return Array.from(list.querySelectorAll('input:checked:not(:disabled)'), (input) => input.value);
  }

  function renderCheckoutLayerOptions(list, layers, locks, currentCheckoutId = "") {
    const selected = new Set(selectedCheckoutLayers(list));
    const scrollTop = list.scrollTop;
    list.innerHTML = getOrderedLayerRows(layers).map(({ layer, path, name, depth }) => {
      const value = checkoutLayerValue(layer);
      const lockLabel = checkoutLockLabel(locks.layer(layer), currentCheckoutId);
      return `
        <label class="checkout-option" data-layer-depth="${depth}" title="${escapeHtml(path)}">
          <input type="checkbox" value="${escapeHtml(value)}"${lockLabel || !value ? " disabled" : ""}${!lockLabel && selected.has(value) ? " checked" : ""} />
          <span class="checkout-option-label">${escapeHtml(name)}</span>
          <span class="count-pill tabular-nums">${escapeHtml(layer.object_count ?? "—")} 件</span>
          ${lockLabel ? `<span class="mini-pill ${lockLabel === "已持有" ? "neutral" : "warn"} checkout-lock-badge">${escapeHtml(lockLabel)}</span>` : ""}
        </label>
      `;
    }).join("") || '<p class="field-hint">最新版本暂无缓存图层清单。</p>';
    list.querySelectorAll("[data-layer-depth]").forEach((el) => {
      el.style.setProperty("--layer-depth", el.dataset.layerDepth);
    });
    list.scrollTop = scrollTop;
  }

  function renderCheckoutStructureOption(input, badge, holder, currentCheckoutId = "") {
    const label = checkoutLockLabel(holder, currentCheckoutId);
    if (label) input.checked = false;
    input.disabled = Boolean(label);
    badge.textContent = label;
    badge.classList.toggle("hidden", !label);
    badge.classList.toggle("warn", label !== "已持有");
    badge.classList.toggle("neutral", label === "已持有");
  }

  function renderCheckoutInputMode() {
    dom.tmCheckoutLayerPicker.classList.toggle("hidden", state.modelCheckoutCustomMode);
    dom.tmCheckoutLayerCustom.classList.toggle("hidden", !state.modelCheckoutCustomMode);
    dom.tmToggleCustomLayerBtn.textContent = state.modelCheckoutCustomMode ? "从图层列表选择" : "手动输入图层名";
  }

  function renderModelCheckoutsPane(detail) {
    const st = detail.status || {};
    const checkouts = Array.isArray(st.checkouts) ? st.checkouts : [];
    const online = state.health.rhino_online;

    if (checkouts.length === 0) {
      dom.tmCheckoutsList.innerHTML = `
        <div class="empty-block">
          <p class="empty-title">此模型当前没有活跃签出</p>
          <p class="empty-desc">选择要编辑的图层或图层结构权限，生成工作副本。</p>
        </div>
      `;
    } else {
      dom.tmCheckoutsList.innerHTML = "";
      checkouts.forEach((ck) => {
        dom.tmCheckoutsList.appendChild(
          createCheckoutCardElement({
            modelPath: detail.rel_path,
            modelName: detail.name || baseName(detail.rel_path),
            checkout: ck,
            showModelLink: false,
            online,
          })
        );
      });
    }

    const head = latestVersion(detail);
    const cached = head ? cachedVersionLayers(detail, head) : null;
    const cachedLayers = cached || [];
    const locks = getCheckoutLocks(checkouts);
    if (cached !== undefined && !cachedLayers.length) state.modelCheckoutCustomMode = true;
    renderCheckoutInputMode();
    dom.tmToggleCustomLayerBtn.classList.toggle("hidden", cachedLayers.length === 0);
    renderCheckoutLayerOptions(dom.tmCheckoutLayerList, cachedLayers, locks);
    if (cached === undefined && state.modelSubtab === "checkouts") {
      dom.tmCheckoutLayerList.textContent = "正在读取最新版本的图层清单…";
      loadLatestVersionLayers(detail).then(() => {
        if (state.detailData === detail && state.modelSubtab === "checkouts") renderModelCheckoutsPane(detail);
      }).catch(() => {
        if (state.detailData !== detail || state.modelSubtab !== "checkouts") return;
        state.modelCheckoutCustomMode = true;
        renderCheckoutInputMode();
      });
    }
    renderCheckoutStructureOption(dom.tmCheckoutStructureInput, dom.tmCheckoutStructureBadge, locks.structure);

    if (!dom.tmCheckoutOwnerInput.value.trim()) {
      dom.tmCheckoutOwnerInput.value = getRememberedOwner();
    }
  }

  function createCheckoutCardElement({ modelPath, modelName, checkout, showModelLink = false, online = false }) {
    const ck = checkout;
    const toneCls = avatarToneClass(ck.owner);
    const initial = String(ck.owner || "?").trim().slice(0, 1).toUpperCase();
    const card = document.createElement("div");
    card.className = "checkout-card";
    card.innerHTML = `
      <div class="checkout-card-top">
        <div class="avatar-circle ${toneCls}">${escapeHtml(initial)}</div>
        <div class="checkout-card-info">
          <div class="checkout-title-row">
            <span class="checkout-card-title">${escapeHtml(showModelLink ? modelName : ck.owner || "未知持有人")}</span>
            <span class="mini-pill neutral tabular-nums">基线 ${escapeHtml(ck.baseline || ck.base_version || "—")}</span>
          </div>
          <div class="checkout-meta">
            ${showModelLink ? `由 <strong>${escapeHtml(ck.owner || "未知")}</strong> 签出 · ` : "签出于 "}${escapeHtml(formatRelativeTime(ck.created_at))}${showModelLink ? ` · ${escapeHtml(modelPath)}` : ""}
          </div>
          ${renderCheckoutScope(ck)}
          ${
            ck.work_copy
              ? `<div class="checkout-path-line" title="${escapeHtml(ck.work_copy)}">
                  <span>工作副本：</span>
                  <span class="checkout-path-text">${escapeHtml(ck.work_copy)}</span>
                  <button type="button" class="text-btn ck-copy-btn">复制</button>
                </div>`
              : ""
          }
        </div>
      </div>
      <div class="checkout-card-actions">
        ${
          showModelLink
            ? `<button type="button" class="btn btn-secondary btn-sm ck-goto-model-btn">
                <svg class="icon icon-xs"><use href="#icon-cube" /></svg>
                <span>打开模型详情</span>
              </button>`
            : ""
        }
        <button type="button" class="btn btn-danger-ghost btn-sm ck-release-btn">撤销签出</button>
        ${
          ck.work_copy
            ? `<button type="button" class="btn btn-secondary btn-sm ck-open-btn"${online ? "" : " disabled"}>
                <svg class="icon icon-xs"><use href="#icon-external" /></svg>
                <span>在 Rhino 打开副本</span>
              </button>`
            : ""
        }
        <button type="button" class="btn btn-secondary btn-sm ck-expand-btn"${online ? "" : " disabled"}>扩展范围</button>
        <button type="button" class="btn btn-primary btn-sm ck-checkin-btn"${online ? "" : " disabled"}>
          <svg class="icon icon-xs"><use href="#icon-check-circle" /></svg>
          <span>签入</span>
        </button>
      </div>
    `;

    const copyBtn = card.querySelector(".ck-copy-btn");
    if (copyBtn) copyBtn.addEventListener("click", () => copyText(ck.work_copy, "工作副本路径"));

    const gotoBtn = card.querySelector(".ck-goto-model-btn");
    if (gotoBtn) {
      gotoBtn.addEventListener("click", async () => {
        await openFileDetail(modelPath, "model");
        if (state.detailData?.rel_path === modelPath && state.detailData.tracked) {
          state.modelSubtab = "checkouts";
          renderModelSubtabVisibility();
          renderModelCheckoutsPane(state.detailData);
        }
      });
    }

    const openBtn = card.querySelector(".ck-open-btn");
    if (openBtn) {
      openBtn.addEventListener("click", (e) => {
        openPathInRhino(ck.work_copy, `${modelName} 工作副本`, e.currentTarget);
      });
    }

    card.querySelector(".ck-checkin-btn").addEventListener("click", () => {
      openCheckinModal({ modelPath, modelName, checkout: ck });
    });
    card.querySelector(".ck-expand-btn").addEventListener("click", () => {
      openExpandCheckoutModal({ modelPath, modelName, checkout: ck });
    });
    card.querySelector(".ck-release-btn").addEventListener("click", () => {
      openReleaseModal({ modelPath, modelName, checkout: ck });
    });

    return card;
  }

  // ==================== 视图 3：全项目协作签出 ====================
  async function loadAllCheckoutsView({ silent = false } = {}) {
    const ws = state.wsRoot;
    if (!ws) return;
    const seq = ++state.allCheckoutsLoadSeq;
    if (!silent) {
      dom.allCheckoutsList.innerHTML = `
        <div class="card empty-gate">
          <div class="spinner"></div>
          <h3>正在读取全项目签出记录…</h3>
        </div>
      `;
    }
    try {
      const tree = await apiRequest(`/api/ws/tree?ws=${encodeURIComponent(ws)}&path=`);
      if (seq !== state.allCheckoutsLoadSeq) return;
      const checkouts = tree.active_checkouts || tree.workspace?.active_checkouts || [];
      state.allCheckouts = checkouts.map((checkout) => {
        const modelPath = checkout.model_rel_path || checkout.model_path;
        return { modelPath, modelName: checkout.model_name || baseName(modelPath), checkout };
      });
      if (state.workspace) {
        state.workspace.active_checkout_count = checkouts.length;
        state.workspace.model_warnings = tree.workspace?.model_warnings || [];
      }
      renderTopbarNavigation();
      renderAllCheckoutsList();
    } catch (err) {
      if (seq !== state.allCheckoutsLoadSeq) return;
      renderAllCheckoutsList();
      showToast(`刷新签出列表失败：${err.message}`, "error");
    }
  }

  function renderAllCheckoutsList() {
    const list = state.allCheckouts || [];
    const online = state.health.rhino_online;
    dom.allCheckoutsOfflineBanner.classList.toggle("hidden", online);
    const unknown = (state.workspace?.model_warnings || []).filter((warning) => warning.status_error);
    const warning = document.getElementById("allCheckoutsModelWarning");
    warning.classList.toggle("hidden", !unknown.length);
    warning.textContent = unknown.length ? `签出情况未知的模型：${unknown.map((row) => row.rel_path).join("、")}` : "";

    if (list.length === 0) {
      dom.allCheckoutsList.innerHTML = `
        <div class="card empty-gate">
          <div class="empty-gate-icon">
            <svg class="icon icon-lg"><use href="#icon-users" /></svg>
          </div>
          <h3>${unknown.length ? "已读取的模型没有进行中的图层签出" : "当前项目没有进行中的图层签出"}</h3>
          <p>打开已追踪的 .3dm 模型，在「协作签出」子标签中选择编辑范围。</p>
        </div>
      `;
      return;
    }

    dom.allCheckoutsList.innerHTML = "";
    list.forEach((item) => {
      dom.allCheckoutsList.appendChild(
        createCheckoutCardElement({
          modelPath: item.modelPath,
          modelName: item.modelName,
          checkout: item.checkout,
          showModelLink: true,
          online,
        })
      );
    });
  }

export {
  checkoutLayerValue, checkoutLockLabel, checkoutScopeItemLabel, getCheckoutLocks,
  getCheckoutScopeItems, getLatestCachedLayersFromDetail, getOrderedLayerRows, loadAllCheckoutsView,
  loadLatestVersionLayers,
  renderAllCheckoutsList, renderCheckoutInputMode, renderCheckoutLayerOptions, renderCheckoutScope,
  renderCheckoutStructureOption, renderModelCheckoutsPane, selectedCheckoutLayers,
};
