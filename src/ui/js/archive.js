import { apiRequest } from "./api.js";
import { openMilestoneModal } from "./modals.js";
import { dom, state } from "./state.js";
import { baseName, escapeHtml, formatFullTime, showToast } from "./utils.js";
import { loadDirectory } from "./workspace-tree.js";
import { renderTopbarNavigation, updateVisibleViews } from "./workspace.js";

  // ==================== 遍历收集受管脚本（纯磁盘，严格串行） ====================
  async function collectWorkspaceScripts() {
    if (!state.wsRoot) return [];
    const results = [];
    const zones = (state.workspace && state.workspace.zones) || { scripts: "脚本" };
    const scriptsRoot = zones.scripts || "脚本";
    const queue = [scriptsRoot];
    const visited = new Set();

    while (queue.length > 0) {
      const dir = queue.shift();
      if (visited.has(dir)) continue;
      visited.add(dir);
      try {
        const tree = await apiRequest(`/api/ws/tree?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(dir)}`);
        if (tree.workspace) {
          state.workspace = tree.workspace;
        }
        const entries = Array.isArray(tree.entries) ? tree.entries : [];
        entries.forEach((entry) => {
          if (entry.kind === "folder") {
            queue.push(entry.rel_path);
          } else if (entry.kind === "script" && entry.script_info && entry.script_info.tracked) {
            results.push(entry);
          }
        });
      } catch (_) {
        // 如果 脚本/ 目录尚未创建则跳过
      }
    }
    return results;
  }

  // ==================== 遍历收集受管模型（纯磁盘，严格串行） ====================
  async function collectWorkspaceModels() {
    if (!state.wsRoot) return [];
    const results = [];
    const zones = (state.workspace && state.workspace.zones) || { models: "模型" };
    const modelsRoot = zones.models || "模型";
    const queue = [modelsRoot];
    const visited = new Set();

    while (queue.length > 0) {
      const dir = queue.shift();
      if (visited.has(dir)) continue;
      visited.add(dir);
      try {
        const tree = await apiRequest(`/api/ws/tree?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(dir)}`);
        if (tree.workspace) {
          state.workspace = tree.workspace;
        }
        const entries = Array.isArray(tree.entries) ? tree.entries : [];
        entries.forEach((entry) => {
          if (entry.kind === "folder") {
            queue.push(entry.rel_path);
          } else if (entry.kind === "model" && entry.model_info && entry.model_info.tracked) {
            results.push(entry);
          }
        });
      } catch (_) {
        // 如果 模型/ 目录尚未创建则跳过
      }
    }
    return results;
  }

  // ==================== 视图 2：阶段归档（Milestones） ====================
  async function loadMilestonesView({ silent = false } = {}) {
    if (!state.wsRoot) return;
    try {
      const res = await apiRequest(`/api/ws/milestones?ws=${encodeURIComponent(state.wsRoot)}`);
      state.milestones = Array.isArray(res.milestones) ? res.milestones : [];
      if (state.workspace) {
        state.workspace.milestone_count = state.milestones.length;
        state.workspace.milestones = state.milestones;
      }
      renderTopbarNavigation();
      renderMilestonesList();
    } catch (err) {
      if (!silent) showToast(err.message, "error");
      renderMilestonesList();
    }
  }

  function renderMilestonesList() {
    const list = [...(state.milestones || [])].sort((a, b) =>
      String(b.created_at || "").localeCompare(String(a.created_at || ""))
    );

    if (list.length === 0) {
      dom.milestonesList.innerHTML = `
        <div class="card empty-gate">
          <div class="empty-gate-icon">
            <svg class="icon icon-lg"><use href="#icon-archive" /></svg>
          </div>
          <h3>尚未创建任何阶段归档</h3>
          <p>每完成一个阶段（如一草、初版评审、终稿交付），可点击右上角「创建阶段归档」，在项目根目录生成一份只读阶段文件夹，当前工作分区保持不变继续推进。</p>
          <div class="empty-gate-actions">
            <button type="button" id="emptyCreateMilestoneBtn" class="btn btn-primary">
              <svg class="icon icon-xs"><use href="#icon-archive" /></svg>
              <span>创建首个阶段归档</span>
            </button>
          </div>
        </div>
      `;
      const btn = dom.milestonesList.querySelector("#emptyCreateMilestoneBtn");
      if (btn) btn.addEventListener("click", openMilestoneModal);
      return;
    }

    dom.milestonesList.innerHTML = "";
    list.forEach((ms) => {
      const zones = Array.isArray(ms.zones) ? ms.zones : [];
      const normalizeArchiveItems = (raw) => {
        if (Array.isArray(raw)) return raw;
        if (raw && typeof raw === "object") {
          return Object.entries(raw).map(([relPath, info]) => ({
            rel_path: relPath,
            ...(info && typeof info === "object" ? info : {}),
          }));
        }
        return [];
      };
      const archivedModels = normalizeArchiveItems(
        ms.models || ms.archived_models || ms.model_snapshots || []
      );
      const archivedScripts = normalizeArchiveItems(
        ms.scripts || ms.archived_scripts || ms.script_snapshots || []
      );

      const zonePills = zones.map((z) => `<span class="mini-pill neutral">${escapeHtml(z)}</span>`).join("");
      const modelChips = archivedModels
        .map((m) => {
          const mName = m.name || baseName(m.rel_path || m.source_rel_path || "");
          const ver = m.version_id || m.head || "";
          const dirtyTag = m.dirty_at_archive ? '<span class="mini-pill warn">归档时含未提交改动</span>' : "";
          return `
            <span class="milestone-model-chip">
              <svg class="icon icon-xs text-muted"><use href="#icon-cube" /></svg>
              <span>${escapeHtml(mName)}</span>
              ${ver ? `<span class="ver-badge ver-badge-sm">${escapeHtml(ver)}</span>` : ""}
              ${dirtyTag}
            </span>
          `;
        })
        .join("");

      const scriptChips = archivedScripts
        .map((s) => {
          const sName = s.name || baseName(s.rel_path || s.source_rel_path || "");
          const ver = s.version_id || s.head || "";
          const dirtyTag = s.dirty_at_archive ? '<span class="mini-pill warn">归档时含未提交改动</span>' : "";
          return `
            <span class="milestone-model-chip">
              <svg class="icon icon-xs entry-icon-script"><use href="#icon-script" /></svg>
              <span>${escapeHtml(sName)}</span>
              ${ver ? `<span class="ver-badge ver-badge-sm">${escapeHtml(ver)}</span>` : ""}
              ${dirtyTag}
            </span>
          `;
        })
        .join("");

      const allChips = `${modelChips}${scriptChips}`;
      const scriptCount = ms.script_count != null ? ms.script_count : archivedScripts.length;

      const card = document.createElement("article");
      card.className = "milestone-card";
      card.innerHTML = `
        <div class="milestone-card-head">
          <div>
            <div class="milestone-title-row">
              <h3>${escapeHtml(ms.name || ms.folder || "阶段归档")}</h3>
              <span class="mini-pill purple">只读归档</span>
              ${zonePills}
            </div>
            <div class="milestone-meta-line tabular-nums">
              <span>封存于 ${escapeHtml(formatFullTime(ms.created_at))}</span>
              ${ms.model_count != null ? `<span>· ${escapeHtml(ms.model_count)} 个模型</span>` : ""}
              ${scriptCount > 0 ? `<span>· ${escapeHtml(scriptCount)} 个脚本</span>` : ""}
              ${ms.file_count != null ? `<span>· ${escapeHtml(ms.file_count)} 个文件</span>` : ""}
            </div>
          </div>
          <button type="button" class="btn btn-secondary btn-sm ms-browse-btn">
            <svg class="icon icon-xs"><use href="#icon-folder" /></svg>
            <span>浏览归档文件夹</span>
          </button>
        </div>
        ${
          ms.note || allChips
            ? `<div class="milestone-card-body">
                ${ms.note ? `<p class="milestone-note">${escapeHtml(ms.note)}</p>` : ""}
                ${allChips ? `<div class="milestone-models-chips">${allChips}</div>` : ""}
              </div>`
            : ""
        }
      `;
      card.querySelector(".ms-browse-btn").addEventListener("click", () => {
        state.activeTab = "files";
        updateVisibleViews();
        loadDirectory(ms.folder || ms.name);
      });
      dom.milestonesList.appendChild(card);
    });
  }

export { collectWorkspaceModels, collectWorkspaceScripts, loadMilestonesView };
