// HTTP API, SSE auto-reconnect client, and pywebview bridge wrapper.

async function request(method, url, body = undefined) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(url, opts);
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      if (data && data.detail) {
        if (typeof data.detail === "object") {
          detail = String(data.detail.message || data.detail.detail || detail);
          var errorCode = data.detail.code || null;
          var errorDetail = data.detail.detail || null;
        } else {
          detail = String(data.detail);
        }
      }
    } catch (_) {
      try {
        const text = await resp.text();
        if (text) detail = text;
      } catch (_) {}
    }
    const err = new Error(detail);
    err.status = resp.status;
    if (typeof errorCode !== "undefined" && errorCode) err.code = errorCode;
    if (typeof errorDetail !== "undefined" && errorDetail) err.detail = errorDetail;
    throw err;
  }
  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) return resp.json();
  return resp.text();
}

export const api = {
  systemCheck: (smoke = false) => request("GET", `/api/system/check?smoke=${smoke ? "true" : "false"}`),
  getConfig: () => request("GET", "/api/config"),
  patchConfig: (patch) => request("PATCH", "/api/config", patch),

  listVideos: () => request("GET", "/api/videos"),
  getVideo: (id) => request("GET", `/api/videos/${encodeURIComponent(id)}`),
  probeVideos: (paths) => request("POST", "/api/videos/probe", { paths }),
  addVideos: (paths, { recursive = false, overrides = null, perPathOverrides = null } = {}) => {
    const payload = { paths, recursive };
    if (overrides && Object.keys(overrides).length > 0) payload.overrides = overrides;
    if (perPathOverrides && Object.keys(perPathOverrides).length > 0) {
      payload.per_path_overrides = perPathOverrides;
    }
    return request("POST", "/api/videos", payload);
  },
  removeVideo: (id) => request("DELETE", `/api/videos/${encodeURIComponent(id)}`),
  patchVideoConfig: (id, patch) => request("PATCH", `/api/videos/${encodeURIComponent(id)}/config`, patch),

  confirmVideo: (id) => request("POST", `/api/videos/${encodeURIComponent(id)}/confirm`),
  unconfirmVideo: (id) => request("POST", `/api/videos/${encodeURIComponent(id)}/unconfirm`),
  getAnalysis: (id) => request("GET", `/api/videos/${encodeURIComponent(id)}/analysis`),
  recalculate: (id, body) => request("POST", `/api/videos/${encodeURIComponent(id)}/recalculate`, body),
  applyOverrides: (id, body) => request("POST", `/api/videos/${encodeURIComponent(id)}/analysis/overrides`, body),
  getFrameMetrics: (id, index) => request("GET", `/api/videos/${encodeURIComponent(id)}/frames/${index}/metrics`),
  prefetchFrames: (id, body) => request("POST", `/api/videos/${encodeURIComponent(id)}/frames/prefetch`, body),
  releasePreviewDecoder: (id) =>
    request("POST", `/api/videos/${encodeURIComponent(id)}/preview/release`).catch(() => null),
  releasePreviewDecoderBeacon: (id) => {
    try {
      const url = `/api/videos/${encodeURIComponent(id)}/preview/release`;
      if (typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
        navigator.sendBeacon(url, new Blob([], { type: "application/json" }));
        return true;
      }
      fetch(url, { method: "POST", keepalive: true }).catch(() => {});
      return true;
    } catch (_) {
      return false;
    }
  },
  frameImageUrl: (id, index, { format = "jpeg", maxWidth = 1280, quality = 82 } = {}) => {
    const qs = new URLSearchParams({
      index: String(index),
      format,
      quality: String(quality),
    });
    if (maxWidth != null) qs.set("max_width", String(maxWidth));
    return `/api/videos/${encodeURIComponent(id)}/frame?${qs.toString()}`;
  },
  startVideo: (id) => request("POST", `/api/videos/${encodeURIComponent(id)}/start`),
  analyzeVideo: (id, background = true) =>
    request("POST", `/api/videos/${encodeURIComponent(id)}/analyze?background=${background ? "true" : "false"}`),
  pauseVideo: (id) => request("POST", `/api/videos/${encodeURIComponent(id)}/pause`),
  resumeVideo: (id) => request("POST", `/api/videos/${encodeURIComponent(id)}/resume`),
  cancelVideo: (id) => request("POST", `/api/videos/${encodeURIComponent(id)}/cancel`),

  startQueue: () => request("POST", "/api/queue/start"),
  pauseQueue: () => request("POST", "/api/queue/pause"),
  cancelQueue: () => request("POST", "/api/queue/cancel"),
  clearCompleted: () => request("POST", "/api/queue/clear-completed"),
  reorderQueue: (videoIds) => request("POST", "/api/queue/reorder", { video_ids: videoIds }),

  getLogs: ({ level = "", video_id = "", limit = 200 } = {}) => {
    const qs = new URLSearchParams();
    if (level) qs.set("level", level);
    if (video_id) qs.set("video_id", video_id);
    if (limit) qs.set("limit", String(limit));
    const q = qs.toString();
    return request("GET", `/api/logs${q ? `?${q}` : ""}`);
  },
  clearLogs: () => request("DELETE", "/api/logs"),
  cancelAfterComplete: () => request("POST", "/api/system/after-complete/cancel"),
  executeAfterComplete: (action, token = null) =>
    request("POST", "/api/system/after-complete/execute", token == null ? { action } : { action, token }),

  getUpdateStatus: () => request("GET", "/api/system/update/status"),
  checkUpdate: (mode = "manual") => request("POST", "/api/system/update/check", { mode }),
  startUpdate: () => request("POST", "/api/system/update/start", {}),
  cancelUpdate: () => request("POST", "/api/system/update/cancel"),
  applyUpdate: () => request("POST", "/api/system/update/apply"),
};

export function hasNativeBridge() {
  return Boolean(window.pywebview && window.pywebview.api);
}

export const desktopBridge = {
  async pickVideos() {
    if (!hasNativeBridge()) return null;
    return window.pywebview.api.pick_videos();
  },
  async pickFolder() {
    if (!hasNativeBridge()) return null;
    return window.pywebview.api.pick_folder();
  },
  async pickOutputDir() {
    if (!hasNativeBridge()) return null;
    return window.pywebview.api.pick_output_dir();
  },
  async pickTempDir() {
    if (!hasNativeBridge() || typeof window.pywebview.api.pick_temp_dir !== "function") return null;
    return window.pywebview.api.pick_temp_dir();
  },
  async openPath(path) {
    if (!hasNativeBridge()) return false;
    return window.pywebview.api.open_path(path);
  },
  async openLogsDir() {
    if (!hasNativeBridge()) return false;
    return window.pywebview.api.open_logs_dir();
  },
  async confirmExit(mode) {
    if (!hasNativeBridge()) return false;
    return window.pywebview.api.confirm_exit(mode);
  },
  async minimizeWindow() {
    if (!hasNativeBridge() || typeof window.pywebview.api.minimize_window !== "function") return false;
    return window.pywebview.api.minimize_window();
  },
  async toggleMaximizeWindow() {
    if (!hasNativeBridge() || typeof window.pywebview.api.toggle_maximize_window !== "function") return null;
    return window.pywebview.api.toggle_maximize_window();
  },
  async isMaximized() {
    if (!hasNativeBridge() || typeof window.pywebview.api.is_maximized !== "function") return false;
    return Boolean(await window.pywebview.api.is_maximized());
  },
  async closeWindow() {
    if (!hasNativeBridge() || typeof window.pywebview.api.close_window !== "function") return false;
    return window.pywebview.api.close_window();
  },
  async forceCloseWindow() {
    if (!hasNativeBridge() || typeof window.pywebview.api.force_close_window !== "function") return false;
    return window.pywebview.api.force_close_window();
  },
  async startWindowDrag() {
    if (!hasNativeBridge() || typeof window.pywebview.api.start_window_drag !== "function") return false;
    return Boolean(await window.pywebview.api.start_window_drag());
  },
  async startWindowResize(edge) {
    if (!hasNativeBridge() || typeof window.pywebview.api.start_window_resize !== "function") return false;
    return Boolean(await window.pywebview.api.start_window_resize(edge));
  },
  async openReviewWindow(videoId, title = "") {
    if (!hasNativeBridge() || typeof window.pywebview.api.open_review_window !== "function") return false;
    return Boolean(await window.pywebview.api.open_review_window(videoId, title));
  },
  async closeReviewWindow(videoId) {
    if (!hasNativeBridge() || typeof window.pywebview.api.close_review_window !== "function") return false;
    return Boolean(await window.pywebview.api.close_review_window(videoId));
  },
  async getOpenReviewVideoIds() {
    if (!hasNativeBridge() || typeof window.pywebview.api.get_open_review_video_ids !== "function") return [];
    const ids = await window.pywebview.api.get_open_review_video_ids();
    return Array.isArray(ids) ? ids : [];
  },
  async notifyUiReady(metrics = null) {
    if (!hasNativeBridge() || typeof window.pywebview.api.notify_ui_ready !== "function") return false;
    return Boolean(await window.pywebview.api.notify_ui_ready(metrics));
  },
  async setWindowTheme(theme, animate = false) {
    if (!hasNativeBridge() || typeof window.pywebview.api.set_window_theme !== "function") return false;
    return Boolean(await window.pywebview.api.set_window_theme(theme, Boolean(animate)));
  },
  async setWindowLanguage(language) {
    if (!hasNativeBridge() || typeof window.pywebview.api.set_window_language !== "function") return false;
    return Boolean(await window.pywebview.api.set_window_language(language));
  },
  async executeAfterCompleteAction(action, token = null) {
    if (!hasNativeBridge() || typeof window.pywebview.api.execute_after_complete_action !== "function") {
      return null;
    }
    return window.pywebview.api.execute_after_complete_action(action, token);
  },
  async getAppVersion() {
    if (!hasNativeBridge() || typeof window.pywebview.api.get_app_version !== "function") return null;
    return window.pywebview.api.get_app_version();
  },
  async applyUpdateAndRestart() {
    if (!hasNativeBridge() || typeof window.pywebview.api.apply_update_and_restart !== "function") {
      return null;
    }
    return window.pywebview.api.apply_update_and_restart();
  },
};

export function connectSSE({ onEvent, onStateChange }) {
  let es = null;
  let retryTimer = null;
  let attempt = 0;
  let closed = false;

  const EVENT_NAMES = [
    "connected",
    "video_added",
    "video_updated",
    "video_removed",
    "queue_cancelled",
    "queue_reordered",
    "video_confirmed",
    "analysis_queued",
    "analysis_started",
    "analysis_progress",
    "analysis_completed",
    "analysis_paused",
    "analysis_resumed",
    "analysis_cancelled",
    "execution_started",
    "execution_progress",
    "execution_completed",
    "video_paused",
    "video_resumed",
    "execution_cancelled",
    "activity_log",
    "after_complete_countdown",
    "after_complete_cancelled",
    "update_progress",
    "error",
  ];

  function scheduleReconnect() {
    if (closed || retryTimer) return;
    const delay = Math.min(8000, 600 * Math.pow(1.6, attempt));
    attempt += 1;
    onStateChange?.("disconnected");
    retryTimer = setTimeout(() => {
      retryTimer = null;
      open();
    }, delay);
  }

  function open() {
    if (closed) return;
    if (es) {
      try { es.close(); } catch (_) {}
      es = null;
    }
    es = new EventSource("/api/events");
    es.onopen = () => {
      attempt = 0;
      onStateChange?.("connected");
    };
    es.onerror = () => {
      try { es.close(); } catch (_) {}
      es = null;
      scheduleReconnect();
    };
    for (const name of EVENT_NAMES) {
      es.addEventListener(name, (ev) => {
        let data = {};
        try {
          data = ev.data ? JSON.parse(ev.data) : {};
        } catch (_) {}
        onEvent?.(name, data);
      });
    }
  }

  open();
  return () => {
    closed = true;
    if (retryTimer) clearTimeout(retryTimer);
    if (es) {
      try { es.close(); } catch (_) {}
    }
  };
}
