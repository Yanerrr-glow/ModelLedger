/**
 * ModelLedger 项目工作空间与文件详情工作台（纯原生 ES6，零外部依赖）
 * 严格兼容 CSP default-src 'self'，所有 Rhino 相关请求严格串行执行。
 */

import { bindEvents } from "./js/events.js";
import { dom, getRememberedOwner, state } from "./js/state.js";
import { makeUuid } from "./js/utils.js";
import { loadHealth, openWorkspace, updateVisibleViews } from "./js/workspace.js";

  let desktopHeartbeatStarted = false;
  function startDesktopLifecycleHooks() {
    if (desktopHeartbeatStarted || !state.health.desktop_managed) return;
    desktopHeartbeatStarted = true;
    const clientId = makeUuid();
    const sendPing = () => {
      fetch("/api/desktop/ping", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ client_id: clientId }),
        keepalive: true,
      }).catch(() => {});
    };
    const sendBye = () => {
      const payload = JSON.stringify({ client_id: clientId });
      if (navigator.sendBeacon) {
        navigator.sendBeacon("/api/desktop/bye", new Blob([payload], { type: "application/json" }));
      } else {
        fetch("/api/desktop/bye", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: payload,
          keepalive: true,
        }).catch(() => {});
      }
    };
    sendPing();
    setInterval(sendPing, 15000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") sendPing();
    });
    window.addEventListener("pagehide", sendBye);
    window.addEventListener("beforeunload", sendBye);
  }

  // ==================== 启动初始化 ====================
  async function bootstrap() {
    dom.tmCheckoutOwnerInput.value = getRememberedOwner();
    dom.utOwnerInput.value = getRememberedOwner();
    dom.utsOwnerInput.value = getRememberedOwner();
    bindEvents();
    updateVisibleViews();
    await loadHealth({ silent: false });
    startDesktopLifecycleHooks();
    if (state.health.default_workspace) {
      await openWorkspace(state.health.default_workspace);
    }
  }

  bootstrap();
