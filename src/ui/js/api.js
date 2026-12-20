import { state } from "./state.js";
import { baseName, escapeHtml, showToast } from "./utils.js";
import { loadHealth } from "./workspace.js";

  // ==================== API 请求封装 ====================
  async function apiRequest(url, options = {}) {
    const fetchOpts = {
      method: options.method || "GET",
      headers: { Accept: "application/json" },
    };
    if (options.body !== undefined) {
      fetchOpts.headers["Content-Type"] = "application/json";
      fetchOpts.body = JSON.stringify(options.body);
    }
    let response;
    try {
      response = await fetch(url, fetchOpts);
    } catch (_) {
      const err = new Error("无法连接到本地 ModelLedger 服务，请确认服务已启动");
      err.status = 0;
      throw err;
    }

    let payload = null;
    try {
      payload = await response.json();
    } catch (_) {
      const err = new Error(`服务返回异常响应 (HTTP ${response.status})`);
      err.status = response.status;
      throw err;
    }

    if (!response.ok || (payload && payload.ok === false)) {
      const err = new Error((payload && payload.error) || `请求失败 (HTTP ${response.status})`);
      err.status = response.status;
      err.code = (payload && payload.code) || (response.status === 503 ? "RHINO_OFFLINE" : response.status === 409 ? "CONFLICT" : "INTERNAL");
      err.payload = payload;
      throw err;
    }
    return payload;
  }

  function modelVersionQuery(detail, values, ws = state.wsRoot) {
    return new URLSearchParams({ ws, model_id: detail.model_id, ...values });
  }

  function versionLayersKey(detail, version, ws) {
    return JSON.stringify([ws, detail.model_id, version.version_id, version.sha256]);
  }

  function cachedVersionLayers(detail, version, ws = state.wsRoot) {
    return state.versionLayers.get(versionLayersKey(detail, version, ws))?.layers;
  }

  function loadVersionLayers(detail, version, ws = state.wsRoot) {
    const key = versionLayersKey(detail, version, ws);
    const cached = state.versionLayers.get(key);
    if (cached) return cached.promise;
    const entry = {};
    const query = modelVersionQuery(detail, { version: version.version_id }, ws);
    entry.promise = apiRequest(`/api/ws/model/version-layers?${query}`).then((result) => {
      if (result.sha256 !== version.sha256) throw new Error("版本已变化，请刷新模型详情");
      entry.layers = result.layers;
      return entry.layers;
    }).catch((error) => {
      if (state.versionLayers.get(key) === entry) state.versionLayers.delete(key);
      throw error;
    });
    state.versionLayers.set(key, entry);
    return entry.promise;
  }

  function invalidateVersionLayers(detail, version, ws = state.wsRoot) {
    state.versionLayers.delete(versionLayersKey(detail, version, ws));
  }

  function setButtonBusy(btn, busy, busyLabel) {
    if (!btn) return;
    if (busy) {
      if (!btn.dataset.origHtml) btn.dataset.origHtml = btn.innerHTML;
      btn.disabled = true;
      btn.innerHTML = `<span>${escapeHtml(busyLabel || "处理中…")}</span>`;
    } else {
      btn.disabled = false;
      if (btn.dataset.origHtml) {
        btn.innerHTML = btn.dataset.origHtml;
        delete btn.dataset.origHtml;
      }
    }
  }

  async function pickLocalPath(kind, targetInput, triggerBtn) {
    setButtonBusy(triggerBtn, true, "选择中…");
    try {
      const res = await apiRequest("/api/pick", {
        method: "POST",
        body: { kind },
      });
      if (res && res.path) {
        targetInput.value = res.path;
        targetInput.dispatchEvent(new Event("input", { bubbles: true }));
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

  async function openPathInRhino(absPath, label = "", triggerBtn = null) {
    if (!absPath) return;
    if (!state.health.rhino_online) {
      showToast("Rhino 8 当前离线，开启 Rhino 后即可直接打开模型", "error");
      return;
    }
    setButtonBusy(triggerBtn, true, "打开中…");
    try {
      try {
        await apiRequest("/api/rhino/open", {
          method: "POST",
          body: { path: absPath },
        });
      } catch (err) {
        if (err.status === 404) {
          await apiRequest("/api/repo/open-in-rhino", {
            method: "POST",
            body: { path: absPath },
          });
        } else {
          throw err;
        }
      }
      showToast(`已在 Rhino 中打开 ${label || baseName(absPath)}`, "ok");
      loadHealth({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

  async function openTrackedVersionInRhino(detail, versionId, triggerBtn = null) {
    if (!detail || !detail.status || !versionId) return;
    if (!state.health.rhino_online) {
      showToast("Rhino 8 当前离线，开启 Rhino 后即可打开历史版本副本", "error");
      return;
    }
    setButtonBusy(triggerBtn, true, "打开中…");
    try {
      await apiRequest("/api/repo/open-in-rhino", {
        method: "POST",
        body: { repo: detail.status.repo, kind: "version", version: versionId },
      });
      showToast(`已在 Rhino 中打开版本 ${versionId}（安全浏览副本）`, "ok");
      loadHealth({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

  async function openScriptInGh(relOrAbsPath, label = "", triggerBtn = null) {
    if (!relOrAbsPath || !state.wsRoot) return;
    if (!state.health.rhino_online) {
      showToast("Rhino 8 当前离线，开启 Rhino 后即可在 Grasshopper 中打开脚本", "error");
      return;
    }
    let reqPath = String(relOrAbsPath);
    const normWs = String(state.wsRoot).replace(/\\/g, "/").replace(/\/+$/, "");
    const normTarget = reqPath.replace(/\\/g, "/");
    if (normTarget.toLowerCase().startsWith(normWs.toLowerCase() + "/")) {
      reqPath = normTarget.slice(normWs.length + 1);
    }
    setButtonBusy(triggerBtn, true, "打开中…");
    try {
      await apiRequest("/api/ws/script/open", {
        method: "POST",
        body: { ws: state.wsRoot, path: reqPath },
      });
      showToast(`已在 Grasshopper 中打开 ${label || baseName(reqPath)}`, "ok");
      loadHealth({ silent: true });
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      setButtonBusy(triggerBtn, false);
    }
  }

export {
  apiRequest, cachedVersionLayers, invalidateVersionLayers, loadVersionLayers, modelVersionQuery,
  openPathInRhino, openScriptInGh, openTrackedVersionInRhino, pickLocalPath, setButtonBusy,
};
