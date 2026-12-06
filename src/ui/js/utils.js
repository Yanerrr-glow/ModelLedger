import { UNIT_LABELS, dom, state } from "./state.js";

  // ==================== 通用工具函数 ====================
  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function makeUuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "req-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  function baseName(filePath) {
    if (!filePath) return "";
    const parts = String(filePath).split(/[\\/]/).filter(Boolean);
    return parts[parts.length - 1] || filePath;
  }

  function parentRelPath(relPath) {
    const clean = String(relPath || "").replace(/^\/+|\/+$/g, "");
    if (!clean) return "";
    const idx = clean.lastIndexOf("/");
    return idx >= 0 ? clean.slice(0, idx) : "";
  }

  function fileExt(name) {
    const base = baseName(name);
    const idx = base.lastIndexOf(".");
    return idx > 0 ? base.slice(idx).toLowerCase() : "";
  }

  function formatBytes(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return "";
    const n = Number(bytes);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function shortRhinoVersion(ver) {
    if (!ver) return "Rhino";
    const match = String(ver).match(/^(\d+\.\d+)/);
    return match ? `Rhino ${match[1]}` : `Rhino ${ver}`;
  }

  function unitInfo(unitName) {
    return UNIT_LABELS[unitName] || { cn: unitName || "未知单位", abbr: unitName || "" };
  }

  function formatNumber(val) {
    const abs = Math.abs(val);
    if (abs >= 100) return Math.round(val).toString();
    if (abs >= 10) return Number(val.toFixed(1)).toString();
    return Number(val.toFixed(2)).toString();
  }

  function formatRelativeTime(iso) {
    if (!iso) return "";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    const diffSec = Math.floor((Date.now() - dt.getTime()) / 1000);
    if (diffSec < 60 && diffSec >= -60) return "刚刚";
    if (diffSec >= 60 && diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
    if (diffSec >= 3600 && diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
    const pad = (n) => String(n).padStart(2, "0");
    const now = new Date();
    const sameYear = dt.getFullYear() === now.getFullYear();
    const datePart = sameYear
      ? `${dt.getMonth() + 1}月${dt.getDate()}日`
      : `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`;
    return `${datePart} ${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
  }

  function formatFullTime(iso) {
    if (!iso) return "—";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    const pad = (n) => String(n).padStart(2, "0");
    return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}:${pad(dt.getSeconds())}`;
  }

  function stripGuidNoise(text) {
    return String(text || "").replace(/\s*\([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\)/g, "").trim();
  }

  function parseVersionOrder(versionId) {
    const match = String(versionId || "").match(/(\d+)$/);
    return match ? Number(match[1]) : 0;
  }

  function sortedVersionsNewestFirst(versions) {
    return [...(versions || [])].sort((a, b) => {
      const numDiff = parseVersionOrder(b.version_id) - parseVersionOrder(a.version_id);
      if (numDiff !== 0) return numDiff;
      return String(b.created_at || "").localeCompare(String(a.created_at || ""));
    });
  }

  function versionMeta(v) {
    if (!v) return {};
    return v.summary || v.meta || {};
  }

  function avatarToneClass(name) {
    const s = String(name || "?");
    let hash = 0;
    for (let i = 0; i < s.length; i += 1) {
      hash = (hash * 31 + s.charCodeAt(i)) >>> 0;
    }
    return `avatar-tone-${hash % 6}`;
  }

  async function copyText(text, label = "内容") {
    if (!text) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.className = "offscreen-copy";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      showToast(`已复制${label}`, "ok");
    } catch (_) {
      showToast("复制失败，请手动选中复制", "error");
    }
  }

  function rawFileUrl(relPath) {
    return `/api/ws/file/raw?ws=${encodeURIComponent(state.wsRoot)}&path=${encodeURIComponent(relPath)}`;
  }

  // ==================== 安全零 XSS Markdown 渲染器 ====================
  function sanitizeLinkHref(rawHref) {
    const href = String(rawHref || "").trim();
    if (!href) return null;
    if (/^(https?:\/\/|mailto:)/i.test(href)) return href;
    if (href.startsWith("#") || href.startsWith("./") || href.startsWith("../") || href.startsWith("/")) {
      return href;
    }
    if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(href)) {
      return href;
    }
    return null;
  }

  function renderInlineMarkdown(rawText) {
    const codeSpans = [];
    let safe = escapeHtml(rawText);
    safe = safe.replace(/`([^`\n]+)`/g, (_, inner) => {
      const idx = codeSpans.length;
      codeSpans.push(`<code>${inner}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });

    safe = safe.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
      const clean = sanitizeLinkHref(url.replace(/&amp;/g, "&"));
      if (!clean) return label;
      const isExt = /^https?:\/\//i.test(clean);
      const extAttrs = isExt ? ' target="_blank" rel="noopener noreferrer"' : "";
      return `<a href="${escapeHtml(clean)}"${extAttrs}>${label}</a>`;
    });

    safe = safe.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    safe = safe.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    safe = safe.replace(/(^|[^\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>");
    safe = safe.replace(/(^|[^\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");

    safe = safe.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSpans[Number(idx)] || "");
    return safe;
  }

  function renderSafeMarkdown(rawMd) {
    const lines = String(rawMd || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Fenced code block
      const fenceMatch = line.match(/^```(\S*)\s*$/);
      if (fenceMatch) {
        const codeLines = [];
        i += 1;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        i += 1; // skip closing fence
        out.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
        continue;
      }

      if (!line.trim()) {
        i += 1;
        continue;
      }

      // Horizontal rule
      if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
        out.push("<hr />");
        i += 1;
        continue;
      }

      // Headings h1 - h4
      const headingMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (headingMatch) {
        const level = headingMatch[1].length;
        out.push(`<h${level}>${renderInlineMarkdown(headingMatch[2].trim())}</h${level}>`);
        i += 1;
        continue;
      }

      // Blockquote
      if (/^\s*>\s?/.test(line)) {
        const quoteLines = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
          quoteLines.push(lines[i].replace(/^\s*>\s?/, ""));
          i += 1;
        }
        out.push(`<blockquote><p>${quoteLines.map((l) => renderInlineMarkdown(l)).join("<br />")}</p></blockquote>`);
        continue;
      }

      // Simple GFM table
      if (
        line.includes("|") &&
        i + 1 < lines.length &&
        /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
      ) {
        const splitRow = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
        const headers = splitRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          rows.push(splitRow(lines[i]));
          i += 1;
        }
        const thead = `<thead><tr>${headers.map((h) => `<th>${renderInlineMarkdown(h)}</th>`).join("")}</tr></thead>`;
        const tbody = `<tbody>${rows
          .map((r) => `<tr>${headers.map((_, idx) => `<td>${renderInlineMarkdown(r[idx] || "")}</td>`).join("")}</tr>`)
          .join("")}</tbody>`;
        out.push(`<table>${thead}${tbody}</table>`);
        continue;
      }

      // Unordered list
      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*+]\s+/, ""));
          i += 1;
        }
        out.push(`<ul>${items.map((it) => `<li>${renderInlineMarkdown(it)}</li>`).join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ""));
          i += 1;
        }
        out.push(`<ol>${items.map((it) => `<li>${renderInlineMarkdown(it)}</li>`).join("")}</ol>`);
        continue;
      }

      // Paragraph
      const paraLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^```/.test(lines[i]) &&
        !/^#{1,4}\s+/.test(lines[i]) &&
        !/^\s*>\s?/.test(lines[i]) &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(lines[i])
      ) {
        paraLines.push(lines[i]);
        i += 1;
      }
      out.push(`<p>${paraLines.map((l) => renderInlineMarkdown(l)).join("<br />")}</p>`);
    }

    return out.join("\n");
  }

  // ==================== 轻提示 Toast（右下角） ====================
  function showToast(message, kind = "info") {
    const toast = document.createElement("div");
    toast.className = `toast toast-${kind}`;
    const iconId = kind === "ok" ? "#icon-check-circle" : kind === "error" ? "#icon-shield-alert" : "#icon-info";
    toast.innerHTML = `
      <span class="toast-icon"><svg class="icon icon-sm"><use href="${iconId}" /></svg></span>
      <div class="toast-body">${escapeHtml(message)}</div>
      <button type="button" class="toast-close" aria-label="关闭"><svg class="icon icon-xs"><use href="#icon-close" /></svg></button>
    `;
    const remove = () => {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    };
    toast.querySelector(".toast-close").addEventListener("click", remove);
    dom.toastContainer.appendChild(toast);
    window.setTimeout(remove, kind === "error" ? 6000 : 3800);
  }

  // ==================== 预览缩略图渲染辅助 ====================
  function previewUrlForVersion(detail, version) {
    if (!version) return "";
    if (version.preview_url) return version.preview_url;
    if (version.has_preview && state.wsRoot && detail && detail.model_id) {
      return `/api/ws/model/preview?ws=${encodeURIComponent(state.wsRoot)}&model_id=${encodeURIComponent(detail.model_id)}&version=${encodeURIComponent(version.version_id)}`;
    }
    return "";
  }

  function previewUrlForScriptVersion(detail, version) {
    if (!version) return "";
    if (version.preview_url) return version.preview_url;
    if (state.wsRoot && detail && detail.script_id && version.version_id) {
      return `/api/ws/script/preview?ws=${encodeURIComponent(state.wsRoot)}&script_id=${encodeURIComponent(detail.script_id)}&version=${encodeURIComponent(version.version_id)}`;
    }
    return "";
  }

  function renderPreviewImgInto(container, url, altText, placeholderText = "暂无预览图", opts = {}) {
    const iconId = opts.iconId || "#icon-cube";
    const isSvg = Boolean(opts.isSvg);
    container.innerHTML = "";
    const showFallback = () => {
      container.innerHTML = `
        <div class="thumb-fallback">
          <svg class="icon"><use href="${iconId}" /></svg>
          ${placeholderText ? `<span>${escapeHtml(placeholderText)}</span>` : ""}
        </div>
      `;
    };
    if (!url) {
      showFallback();
      return;
    }
    const img = document.createElement("img");
    img.src = url;
    img.alt = altText || "预览图";
    img.loading = "lazy";
    if (isSvg) img.className = "is-svg-preview";
    img.addEventListener("error", showFallback);
    container.appendChild(img);
  }

export {
  avatarToneClass, baseName, copyText, escapeHtml, fileExt, formatBytes, formatFullTime,
  formatNumber, formatRelativeTime, makeUuid, parentRelPath, previewUrlForScriptVersion,
  previewUrlForVersion, rawFileUrl, renderPreviewImgInto, renderSafeMarkdown, shortRhinoVersion,
  showToast, sortedVersionsNewestFirst, stripGuidNoise, unitInfo, versionMeta,
};
