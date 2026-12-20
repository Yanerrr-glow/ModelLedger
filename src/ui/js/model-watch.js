import { apiRequest } from "./api.js";
import { renderModelDetail } from "./model-detail.js";
import { state } from "./state.js";

  // ==================== 打开的模型页自动显示新记录 ====================
  const INTERVAL = 2500;
  let checking = false;

  function watchable() {
    const detail = state.detailData;
    return !document.hidden && state.view === "workspace" && state.activeTab === "files"
      && state.filesLevel === "detail" && state.detailKind === "model" && state.modelSubtab === "history"
      && detail?.tracked && detail.revision && !state.layerIndexBusy ? detail : null;
  }

  // 弹窗、正在输入或有操作进行中时先不刷新，下一轮再看。
  function occupied() {
    return Boolean(document.querySelector(".modal-backdrop:not(.hidden)")
      || document.querySelector("#detailTrackedModel [data-orig-html], #detailTrackedModel [aria-busy='true']")
      || document.activeElement?.matches(["input", "textarea", "select"].map((tag) => `#detailTrackedModel ${tag}`).join()));
  }

  async function checkModelRevision() {
    const detail = watchable();
    if (checking || !detail || occupied()) return;
    checking = true;
    try {
      const ws = encodeURIComponent(state.wsRoot);
      const now = await apiRequest(`/api/ws/model/revision?ws=${ws}&model_id=${encodeURIComponent(detail.model_id)}`);
      if (now.revision === detail.revision && (now.save_watch_error || null) === (detail.save_watch_error || null)) return;
      const fresh = await apiRequest(`/api/ws/model/detail?ws=${ws}&path=${encodeURIComponent(detail.rel_path)}`);
      if (watchable() !== detail || occupied()) return;
      state.detailData = fresh;
      renderModelDetail(fresh);
    } catch {
      // 后台检查失败不打扰用户，手动刷新仍会显示具体错误。
    } finally {
      checking = false;
    }
  }

  function startModelWatch() {
    setInterval(checkModelRevision, INTERVAL);
    document.addEventListener("visibilitychange", checkModelRevision);
  }

export { startModelWatch };
