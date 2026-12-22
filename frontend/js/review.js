// Frame Reuse Review Workbench module (pure ES module, zero external dependencies).
import { api } from "./api.js";
import { getLanguage, t, tPlural } from "./i18n.js";
import {
  DEFAULT_SLOW_RATIO,
  DEFAULT_STRICTNESS,
  blockMaeToScore,
  formatFpsDisplay,
  normalizeSlowRatio,
  parseFps,
  resolveScale,
  slowRatioToPercent,
} from "./utils.js";

const PREVIEW_MAX_WIDTH = 1280;
const PREVIEW_QUALITY = 82;
const FRONTEND_BLOB_LRU_CAP = 320;
const FRONTEND_BITMAP_LRU_CAP = 32;
const MAX_PREFETCH_CONCURRENT = 2;
const LOADING_DEBOUNCE_MS = 135;
const RECALC_INDICATOR_DELAY_MS = 300;
const SCRUB_INFLIGHT_TIMEOUT_MS = 1800;
const REP_WARMUP_DELAY_MS = 180;
const PLAY_PREFETCH_AHEAD = 15;
const MAX_UNDO_STEPS = 40;
const EDGE_PAN_ZONE_PX = 36;
const FIXED_UPPER_Y_MAX = 110;
const FIXED_LOWER_Y_MAX = 110;
// Strip panning disabled; bottom range scrollbar handles viewport panning.

function formatCompactNum(val) {
  const num = Number(val);
  if (!Number.isFinite(num)) return "0";
  return String(Number(num.toFixed(2)));
}

async function decodeBlobToDrawable(blob) {
  if (typeof createImageBitmap === "function") {
    return createImageBitmap(blob);
  }
  const objUrl = URL.createObjectURL(blob);
  const img = new Image();
  img.decoding = "async";
  img.src = objUrl;
  try {
    if (typeof img.decode === "function") {
      await img.decode();
    } else {
      await new Promise((resolve, reject) => {
        img.onload = resolve;
        img.onerror = reject;
      });
    }
    return img;
  } finally {
    URL.revokeObjectURL(objUrl);
  }
}

function disposeDrawable(drawable) {
  if (drawable && typeof drawable.close === "function") {
    try { drawable.close(); } catch (_) {}
  }
}

function isDrawableReady(drawable) {
  if (!drawable) return false;
  if (typeof drawable.naturalWidth === "number") return drawable.naturalWidth > 0;
  return typeof drawable.width === "number" && drawable.width > 0;
}

function drawableWidth(drawable) {
  return drawable.naturalWidth || drawable.width || 0;
}

function drawableHeight(drawable) {
  return drawable.naturalHeight || drawable.height || 0;
}

class FrameImagePool {
  constructor() {
    this.videoId = null;
    this.epoch = 0;
    this.blobCache = new Map(); // frameIdx -> Blob (compressed JPEG/WebP)
    this.bitmapCache = new Map(); // frameIdx -> ImageBitmap | HTMLImageElement

    // Foreground slot (at most 1 in-flight network request + 1 pending scrub slot)
    this.fgIdx = -1;
    this.fgController = null;
    this.fgPromise = null;
    this.fgStartedAt = 0;
    this.fgTimeoutTimer = null;
    this.pendingFgIdx = -1;
    this.pendingFgHandler = null;

    // Low-priority sequential prefetch (strictly paused while scrubbing/jumping)
    this.prefetchPaused = false;
    this.prefetchQueue = []; // Array<{ idx, vid, epoch }>
    this.prefetchInFlight = new Map(); // frameIdx -> AbortController
    this.lastPrefetchKey = "";
    this.lastPrefetchAt = 0;
  }

  _clearBitmaps() {
    for (const bmp of this.bitmapCache.values()) {
      disposeDrawable(bmp);
    }
    this.bitmapCache.clear();
  }

  _clearFgTimeout() {
    if (this.fgTimeoutTimer) {
      clearTimeout(this.fgTimeoutTimer);
      this.fgTimeoutTimer = null;
    }
  }

  _clearPendingForeground() {
    this.pendingFgIdx = -1;
    this.pendingFgHandler = null;
  }

  cancelForeground() {
    this._clearFgTimeout();
    this._clearPendingForeground();
    if (this.fgController) {
      const ctrl = this.fgController;
      this.fgController = null;
      this.fgIdx = -1;
      this.fgPromise = null;
      this.fgStartedAt = 0;
      try { ctrl.abort(); } catch (_) {}
    } else {
      this.fgIdx = -1;
      this.fgPromise = null;
      this.fgStartedAt = 0;
    }
  }

  pausePrefetch() {
    this.prefetchPaused = true;
    this.prefetchQueue.length = 0;
    if (this.prefetchInFlight.size > 0) {
      const ctrls = Array.from(this.prefetchInFlight.values());
      this.prefetchInFlight.clear();
      for (const ctrl of ctrls) {
        try { ctrl.abort(); } catch (_) {}
      }
    }
  }

  resumePrefetch() {
    this.prefetchPaused = false;
  }

  cancelAll() {
    this.epoch += 1;
    this.cancelForeground();
    this.pausePrefetch();
  }

  reset(videoId) {
    this.cancelAll();
    this.videoId = videoId;
    this.blobCache.clear();
    this._clearBitmaps();
    this.prefetchPaused = false;
    this.lastPrefetchKey = "";
    this.lastPrefetchAt = 0;
  }

  getCached(idx) {
    const bmp = this.bitmapCache.get(idx);
    if (!bmp) return null;
    this.bitmapCache.delete(idx);
    this.bitmapCache.set(idx, bmp);
    return bmp;
  }

  hasBlob(idx) {
    return this.blobCache.has(idx);
  }

  _storeBlob(idx, blob) {
    if (!blob) return;
    this.blobCache.delete(idx);
    this.blobCache.set(idx, blob);
    while (this.blobCache.size > FRONTEND_BLOB_LRU_CAP) {
      const oldestKey = this.blobCache.keys().next().value;
      this.blobCache.delete(oldestKey);
    }
  }

  _storeBitmap(idx, bmp) {
    if (!isDrawableReady(bmp)) {
      disposeDrawable(bmp);
      return null;
    }
    const prev = this.bitmapCache.get(idx);
    if (prev && prev !== bmp) disposeDrawable(prev);
    this.bitmapCache.delete(idx);
    this.bitmapCache.set(idx, bmp);
    while (this.bitmapCache.size > FRONTEND_BITMAP_LRU_CAP) {
      const oldestKey = this.bitmapCache.keys().next().value;
      const oldBmp = this.bitmapCache.get(oldestKey);
      this.bitmapCache.delete(oldestKey);
      disposeDrawable(oldBmp);
    }
    return bmp;
  }

  async _fetchFrameBlob(vid, idx, signal) {
    const url = api.frameImageUrl(vid, idx, {
      format: "jpeg",
      maxWidth: PREVIEW_MAX_WIDTH,
      quality: PREVIEW_QUALITY,
    });
    const resp = await fetch(url, { signal, priority: "high" });
    if (!resp.ok) {
      if (resp.status === 499) return { blob: null, aborted: true };
      throw new Error(`HTTP ${resp.status}`);
    }
    const blob = await resp.blob();
    return { blob, aborted: false };
  }

  /**
   * In-Flight + Pending foreground scheduler for scrubbing.
   * - If a foreground request is already in flight, DO NOT abort it; overwrite pendingFgIdx instead.
   * - When the in-flight frame finishes, immediately deliver it via onResult so the canvas refreshes
   *   continuously during rapid dragging, then immediately pump the latest pendingFgIdx.
   * - Only abort the in-flight request when returning to a cached frame, exceeding timeoutMs,
   *   leaving the workbench, or switching videos.
   */
  loadScrub(idx, { onResult, cancelPrefetch = true, timeoutMs = SCRUB_INFLIGHT_TIMEOUT_MS } = {}) {
    if (!this.videoId || idx < 0) return;
    if (cancelPrefetch) {
      this.pausePrefetch();
    }

    const hit = this.getCached(idx);
    if (hit) {
      this._clearPendingForeground();
      if (this.fgIdx !== -1 && this.fgIdx !== idx) this.cancelForeground();
      onResult?.(idx, { img: hit, aborted: false, fromCache: true });
      return;
    }

    const cachedBlob = this.blobCache.get(idx);
    if (cachedBlob) {
      this._clearPendingForeground();
      if (this.fgIdx !== -1 && this.fgIdx !== idx) this.cancelForeground();
      this.blobCache.delete(idx);
      this.blobCache.set(idx, cachedBlob);
      const vid = this.videoId;
      const epoch = this.epoch;
      decodeBlobToDrawable(cachedBlob)
        .then((bmp) => {
          if (vid !== this.videoId || epoch !== this.epoch) {
            disposeDrawable(bmp);
            onResult?.(idx, { img: null, aborted: true, fromCache: true });
            return;
          }
          const stored = this._storeBitmap(idx, bmp);
          onResult?.(idx, { img: stored, aborted: false, fromCache: true });
        })
        .catch(() => onResult?.(idx, { img: null, aborted: false, fromCache: true }));
      return;
    }

    if (this.fgIdx !== -1) {
      const elapsed = performance.now() - this.fgStartedAt;
      if (this.fgIdx === idx) {
        // Same frame already decoding: replace handler so latest UI callback receives it.
        this.pendingFgIdx = -1;
        this.pendingFgHandler = null;
        if (elapsed <= timeoutMs) return;
      } else if (elapsed <= timeoutMs) {
        // Overwrite pending slot only — do NOT abort the active in-flight decode.
        this.pendingFgIdx = idx;
        this.pendingFgHandler = onResult || null;
        return;
      }
      // Safety timeout exceeded: abort stalled request and proceed immediately to latest target.
      this.cancelForeground();
    }

    this._startScrubRequest(idx, onResult || null, timeoutMs);
  }

  _pumpPendingScrub(timeoutMs) {
    if (this.pendingFgIdx === -1 || !this.videoId) return;
    const nextIdx = this.pendingFgIdx;
    const nextHandler = this.pendingFgHandler;
    this.pendingFgIdx = -1;
    this.pendingFgHandler = null;

    const hit = this.getCached(nextIdx);
    if (hit) {
      nextHandler?.(nextIdx, { img: hit, aborted: false, fromCache: true });
      this._pumpPendingScrub(timeoutMs);
      return;
    }
    const cachedBlob = this.blobCache.get(nextIdx);
    if (cachedBlob) {
      this.blobCache.delete(nextIdx);
      this.blobCache.set(nextIdx, cachedBlob);
      const vid = this.videoId;
      const epoch = this.epoch;
      decodeBlobToDrawable(cachedBlob)
        .then((bmp) => {
          if (vid !== this.videoId || epoch !== this.epoch) {
            disposeDrawable(bmp);
            return;
          }
          const stored = this._storeBitmap(nextIdx, bmp);
          nextHandler?.(nextIdx, { img: stored, aborted: false, fromCache: true });
        })
        .catch(() => nextHandler?.(nextIdx, { img: null, aborted: false, fromCache: true }))
        .finally(() => {
          if (this.fgIdx === -1 && this.pendingFgIdx !== -1) {
            this._pumpPendingScrub(timeoutMs);
          }
        });
      return;
    }

    this._startScrubRequest(nextIdx, nextHandler, timeoutMs);
  }

  _startScrubRequest(idx, onResult, timeoutMs) {
    const pfCtrl = this.prefetchInFlight.get(idx);
    if (pfCtrl) {
      this.prefetchInFlight.delete(idx);
      try { pfCtrl.abort(); } catch (_) {}
    }

    const vid = this.videoId;
    const epoch = this.epoch;
    const controller = new AbortController();
    this.fgIdx = idx;
    this.fgController = controller;
    this.fgStartedAt = performance.now();
    this._clearFgTimeout();
    if (timeoutMs > 0) {
      this.fgTimeoutTimer = setTimeout(() => {
        if (this.fgController !== controller) return;
        const pendingIdx = this.pendingFgIdx;
        const pendingHandler = this.pendingFgHandler;
        this.fgTimeoutTimer = null;
        this.fgController = null;
        this.fgIdx = -1;
        this.fgPromise = null;
        this.fgStartedAt = 0;
        this.pendingFgIdx = -1;
        this.pendingFgHandler = null;
        try { controller.abort(); } catch (_) {}
        if (vid === this.videoId && epoch === this.epoch && pendingIdx !== -1 && pendingIdx !== idx) {
          this.loadScrub(pendingIdx, { onResult: pendingHandler, cancelPrefetch: false, timeoutMs });
        }
      }, timeoutMs);
    }

    const promise = (async () => {
      let delivered = false;
      try {
        const { blob, aborted } = await this._fetchFrameBlob(vid, idx, controller.signal);
        if (aborted || controller.signal.aborted || vid !== this.videoId || epoch !== this.epoch) {
          delivered = true;
          onResult?.(idx, { img: null, aborted: true, fromCache: false });
          return { img: null, aborted: true };
        }
        this._storeBlob(idx, blob);
        const bmp = await decodeBlobToDrawable(blob);
        if (controller.signal.aborted || vid !== this.videoId || epoch !== this.epoch) {
          disposeDrawable(bmp);
          delivered = true;
          onResult?.(idx, { img: null, aborted: true, fromCache: false });
          return { img: null, aborted: true };
        }
        const stored = this._storeBitmap(idx, bmp);
        delivered = true;
        onResult?.(idx, { img: stored, aborted: false, fromCache: false });
        return { img: stored, aborted: false };
      } catch (err) {
        if (controller.signal.aborted || err?.name === "AbortError") {
          if (!delivered) onResult?.(idx, { img: null, aborted: true, fromCache: false });
          return { img: null, aborted: true };
        }
        if (!delivered) onResult?.(idx, { img: null, aborted: false, fromCache: false });
        return { img: null, aborted: false };
      } finally {
        if (this.fgController === controller) {
          this._clearFgTimeout();
          this.fgController = null;
          this.fgIdx = -1;
          this.fgPromise = null;
          this.fgStartedAt = 0;
          if (vid === this.videoId && epoch === this.epoch && this.pendingFgIdx !== -1) {
            this._pumpPendingScrub(timeoutMs);
          }
        }
      }
    })();

    this.fgPromise = promise;
    return promise;
  }

  /**
   * Strict Latest-Wins foreground fetch (used for discrete jumps & sequential playback buffering).
   */
  loadForeground(idx, { cancelPrefetch = true } = {}) {
    if (!this.videoId || idx < 0) {
      return Promise.resolve({ img: null, aborted: true });
    }
    if (cancelPrefetch) {
      this.pausePrefetch();
    }

    const hit = this.getCached(idx);
    if (hit) {
      // Returned to a cached frame while another frame was still decoding: abort stale work.
      if (this.fgIdx !== -1 && this.fgIdx !== idx) this.cancelForeground();
      return Promise.resolve({ img: hit, aborted: false });
    }

    const cachedBlob = this.blobCache.get(idx);
    if (cachedBlob) {
      if (this.fgIdx !== -1 && this.fgIdx !== idx) this.cancelForeground();
      this.blobCache.delete(idx);
      this.blobCache.set(idx, cachedBlob);
      const vid = this.videoId;
      const epoch = this.epoch;
      return decodeBlobToDrawable(cachedBlob)
        .then((bmp) => {
          if (vid !== this.videoId || epoch !== this.epoch) {
            disposeDrawable(bmp);
            return { img: null, aborted: true };
          }
          const stored = this._storeBitmap(idx, bmp);
          return { img: stored, aborted: false };
        })
        .catch(() => ({ img: null, aborted: false }));
    }

    if (this.fgIdx === idx && this.fgPromise) {
      return this.fgPromise;
    }

    // Abort previous stale foreground request before issuing the latest target.
    this.cancelForeground();

    // If a prefetch request for this exact frame already finished into blobCache it was handled above;
    // abort any remaining prefetch for this frame so foreground takes over cleanly.
    const pfCtrl = this.prefetchInFlight.get(idx);
    if (pfCtrl) {
      this.prefetchInFlight.delete(idx);
      try { pfCtrl.abort(); } catch (_) {}
    }

    const vid = this.videoId;
    const epoch = this.epoch;
    const controller = new AbortController();
    this.fgIdx = idx;
    this.fgController = controller;

    const promise = (async () => {
      try {
        const { blob, aborted } = await this._fetchFrameBlob(vid, idx, controller.signal);
        if (aborted || controller.signal.aborted || vid !== this.videoId || epoch !== this.epoch) {
          return { img: null, aborted: true };
        }
        this._storeBlob(idx, blob);
        const bmp = await decodeBlobToDrawable(blob);
        if (controller.signal.aborted || vid !== this.videoId || epoch !== this.epoch) {
          disposeDrawable(bmp);
          return { img: null, aborted: true };
        }
        const stored = this._storeBitmap(idx, bmp);
        return { img: stored, aborted: false };
      } catch (err) {
        if (controller.signal.aborted || err?.name === "AbortError") {
          return { img: null, aborted: true };
        }
        return { img: null, aborted: false };
      } finally {
        if (this.fgController === controller) {
          this.fgController = null;
          this.fgIdx = -1;
          this.fgPromise = null;
        }
      }
    })();

    this.fgPromise = promise;
    return promise;
  }

  _pumpPrefetch() {
    if (this.prefetchPaused || !this.videoId) return;
    while (this.prefetchInFlight.size < MAX_PREFETCH_CONCURRENT && this.prefetchQueue.length > 0) {
      const task = this.prefetchQueue.shift();
      if (task.vid !== this.videoId || task.epoch !== this.epoch) continue;
      if (this.bitmapCache.has(task.idx) || this.blobCache.has(task.idx)) continue;
      if (this.prefetchInFlight.has(task.idx) || this.fgIdx === task.idx) continue;

      const controller = new AbortController();
      this.prefetchInFlight.set(task.idx, controller);
      const url = api.frameImageUrl(task.vid, task.idx, {
        format: "jpeg",
        maxWidth: PREVIEW_MAX_WIDTH,
        quality: PREVIEW_QUALITY,
      });
      fetch(url, { signal: controller.signal, priority: "low" })
        .then(async (resp) => {
          if (!resp.ok || controller.signal.aborted || task.vid !== this.videoId || task.epoch !== this.epoch) {
            return;
          }
          const blob = await resp.blob();
          if (controller.signal.aborted || task.vid !== this.videoId || task.epoch !== this.epoch) {
            return;
          }
          this._storeBlob(task.idx, blob);
        })
        .catch(() => {})
        .finally(() => {
          if (this.prefetchInFlight.get(task.idx) === controller) {
            this.prefetchInFlight.delete(task.idx);
          }
          this._pumpPrefetch();
        });
    }
  }

  prefetchSingleQuiet(idx, totalFrames) {
    if (!this.videoId || idx < 0 || idx >= totalFrames) return;
    if (this.bitmapCache.has(idx) || this.blobCache.has(idx)) return;
    if (this.fgIdx !== -1 || this.prefetchInFlight.has(idx)) return;
    const vid = this.videoId;
    const epoch = this.epoch;
    const controller = new AbortController();
    this.prefetchInFlight.set(idx, controller);
    const url = api.frameImageUrl(vid, idx, {
      format: "jpeg",
      maxWidth: PREVIEW_MAX_WIDTH,
      quality: PREVIEW_QUALITY,
    });
    fetch(url, { signal: controller.signal, priority: "low" })
      .then(async (resp) => {
        if (!resp.ok || controller.signal.aborted || vid !== this.videoId || epoch !== this.epoch) return;
        const blob = await resp.blob();
        if (controller.signal.aborted || vid !== this.videoId || epoch !== this.epoch) return;
        this._storeBlob(idx, blob);
      })
      .catch(() => {})
      .finally(() => {
        if (this.prefetchInFlight.get(idx) === controller) {
          this.prefetchInFlight.delete(idx);
        }
      });
  }

  prefetchList(indices, totalFrames) {
    if (!this.videoId || this.prefetchPaused || !indices.length) return;
    const valid = [];
    const seen = new Set();
    for (const raw of indices) {
      const idx = Math.floor(raw);
      if (idx < 0 || idx >= totalFrames || seen.has(idx)) continue;
      seen.add(idx);
      valid.push(idx);
    }
    if (!valid.length) return;

    const queuedSet = new Set(this.prefetchQueue.map((x) => x.idx));
    for (let i = 0; i < valid.length; i++) {
      const idx = valid[i];
      if (
        !this.bitmapCache.has(idx) &&
        !this.blobCache.has(idx) &&
        !this.prefetchInFlight.has(idx) &&
        !queuedSet.has(idx) &&
        this.fgIdx !== idx
      ) {
        this.prefetchQueue.push({ idx, vid: this.videoId, epoch: this.epoch });
        queuedSet.add(idx);
      }
    }
    // Cap queued sequential items to prevent backlog
    if (this.prefetchQueue.length > 36) {
      this.prefetchQueue.length = 36;
    }
    this._pumpPrefetch();

    const needServer = valid.filter((idx) => !this.bitmapCache.has(idx) && !this.blobCache.has(idx));
    if (!needServer.length) return;
    const now = performance.now();
    const key = `${this.videoId}:${needServer[0]}:${needServer.length}:${needServer[needServer.length - 1]}`;
    if (key === this.lastPrefetchKey && now - this.lastPrefetchAt < 250) return;
    this.lastPrefetchKey = key;
    this.lastPrefetchAt = now;
    api.prefetchFrames(this.videoId, {
      indices: needServer.slice(0, 64),
      format: "jpeg",
      max_width: PREVIEW_MAX_WIDTH,
      quality: PREVIEW_QUALITY,
    }).catch(() => {});
  }
}

function compressOverridesToOps(overrides) {
  const ops = [];
  if (!Array.isArray(overrides)) return ops;
  let i = 1; // frame 0 is always locked as infer
  while (i < overrides.length) {
    const val = overrides[i];
    if (val === 0 || val === 1) {
      let j = i;
      while (j + 1 < overrides.length && overrides[j + 1] === val) j += 1;
      ops.push({ start: i, end: j, action: val === 1 ? "infer" : "reuse" });
      i = j + 1;
    } else {
      i += 1;
    }
  }
  return ops;
}

export function createReviewWorkbench({
  onBackToQueue,
  onVideoUpdated,
  toast,
  isStandaloneWindow = false,
  onRequestCloseWindow = null,
}) {
  const el = (id) => document.getElementById(id);
  const pool = new FrameImagePool();

  const state = {
    open: false,
    video: null,
    analysis: null,
    totalFrames: 0,
    fps: 24,
    strategy: "reuse",
    looseness: DEFAULT_STRICTNESS,
    slowRatio: DEFAULT_SLOW_RATIO,
    currentFrame: 0,
    confirmed: false,

    // Raw typed arrays for 60fps local recomputation
    vsPrevBlock: new Float64Array(0),
    vsPrevScore: new Float64Array(0),
    minAdjScore: new Float64Array(0),
    vsPrevExact: new Uint8Array(0),

    // Derived per-frame arrays
    reps: [],
    decisions: [],
    manualOverrides: [],
    manualOverrideCount: 0,
    localStats: null, // { total, infer, reuse, manualCount }

    // Editing & undo/redo
    activeTool: "pointer", // "pointer" | "infer" | "reuse" | "erase"
    undoStack: [],
    redoStack: [],

    // Timeline viewport (fixed Y axis ceiling: upper=110, lower=110)
    viewStart: 0,
    viewEnd: 0,

    // Drag / scrub / auto-pan / range-bar state
    // dragMode: null | "scrub" | "paint" | "range-move" | "range-left" | "range-right"
    dragMode: null,
    dragStartFrame: 0,
    dragEndFrame: 0,
    scrubClientX: 0,
    autoPanRafId: null,
    autoPanLastTs: 0,
    autoPanCarry: 0,
    rangeDragStartX: 0,
    rangeDragStartViewStart: 0,
    rangeDragStartViewEnd: 0,
    hoverFrame: -1,
    hoverTimeline: false,

    // Playback & compare
    isPlaying: false,
    isHoldingRep: false,
    playTimer: null,

    // Commit race guard (no HTTP preview requests on slider input)
    recalcSeq: 0,
    recalcBusy: false,
    recalcPromise: null,
    recalcIndicatorTimer: null,
    committedLooseness: DEFAULT_STRICTNESS,
    committedSlowRatio: DEFAULT_SLOW_RATIO,
    overrideBusy: false,

    // Frame draw token & loading indicator debounce
    mainDrawSeq: 0,
    mainDisplayedIdx: -1,
    mainLoadingTimer: null,
    repWarmupTimer: null,
    dragWrapRect: null,

    // Snapshot for dirty check on cancel
    initialSnapshot: null,
    reverting: false,
  };

  // Offscreen static cache for timeline canvases + rAF overlay batching
  const tlCache = {
    stripCanvas: typeof document !== "undefined" ? document.createElement("canvas") : null,
    curveCanvas: typeof document !== "undefined" ? document.createElement("canvas") : null,
    staticKey: "",
    w: 0,
    stripH: 26,
    curveH: 0,
    dpr: 1,
    dirtyStatic: true,
    rafId: null,
  };

  function cancelTimelineRaf() {
    if (tlCache.rafId !== null) {
      cancelAnimationFrame(tlCache.rafId);
      tlCache.rafId = null;
    }
  }

  function stopAutoPan() {
    if (state.autoPanRafId !== null) {
      cancelAnimationFrame(state.autoPanRafId);
      state.autoPanRafId = null;
    }
    state.autoPanLastTs = 0;
    state.autoPanCarry = 0;
  }

  function invalidateTimelineStatic() {
    tlCache.dirtyStatic = true;
    tlCache.staticKey = "";
  }

  function clearMainLoadingTimer() {
    if (state.mainLoadingTimer) {
      clearTimeout(state.mainLoadingTimer);
      state.mainLoadingTimer = null;
    }
  }

  function clearRepWarmupTimer() {
    if (state.repWarmupTimer) {
      clearTimeout(state.repWarmupTimer);
      state.repWarmupTimer = null;
    }
  }

  function clearRecalcIndicatorTimer() {
    if (state.recalcIndicatorTimer) {
      clearTimeout(state.recalcIndicatorTimer);
      state.recalcIndicatorTimer = null;
    }
  }

  function clearTimers() {
    clearMainLoadingTimer();
    clearRepWarmupTimer();
    clearRecalcIndicatorTimer();
    cancelTimelineRaf();
    stopAutoPan();
    stopMainPlayback();
  }

  // =========================================================================
  // 1. DATA HYDRATION & 60FPS LOCAL RECOMPUTATION
  // =========================================================================
  function hydrateSeriesFromAnalysis(a) {
    const total = Array.isArray(a?.reps) ? a.reps.length : 0;
    const prevBlockSrc = Array.isArray(a?.vs_prev?.block_mae) ? a.vs_prev.block_mae : [];
    const prevScoreSrc = Array.isArray(a?.vs_prev?.score) ? a.vs_prev.score : [];
    const prevExactSrc = Array.isArray(a?.vs_prev?.exact) ? a.vs_prev.exact : [];

    const prevBlock = new Float64Array(total);
    const prevScore = new Float64Array(total);
    const minAdjScore = new Float64Array(total);
    const prevExact = new Uint8Array(total);

    for (let i = 0; i < total; i++) {
      const b = i > 0 ? Number(prevBlockSrc[i] ?? 0) : 0;
      prevBlock[i] = Number.isFinite(b) && b > 0 ? b : 0;
      if (i === 0) {
        prevScore[i] = 0;
        prevExact[i] = 0;
      } else {
        const s = i < prevScoreSrc.length ? Number(prevScoreSrc[i]) : blockMaeToScore(prevBlock[i]);
        prevScore[i] = Number.isFinite(s) && s > 0 ? s : 0;
        prevExact[i] = prevExactSrc[i] ? 1 : 0;
      }
    }

    for (let i = 0; i < total; i++) {
      if (i === 0 || i >= total - 1) {
        minAdjScore[i] = Number.NaN;
      } else {
        minAdjScore[i] = Math.min(prevScore[i], prevScore[i + 1]);
      }
    }

    state.vsPrevBlock = prevBlock;
    state.vsPrevScore = prevScore;
    state.minAdjScore = minAdjScore;
    state.vsPrevExact = prevExact;
  }

  function buildDerivedArrays() {
    const a = state.analysis;
    if (!a) return;
    const total = a.reps.length;
    state.totalFrames = total;
    state.reps = a.reps.slice();
    state.decisions = a.decisions.slice();
    state.manualOverrides = Array.isArray(a.manual_overrides) && a.manual_overrides.length === total
      ? a.manual_overrides.slice()
      : new Array(total).fill(-1);
    state.manualOverrideCount = Number(a.manual_override_frames ?? a.stats?.manual_override_frames ?? 0);
    hydrateSeriesFromAnalysis(a);
    state.localStats = null;
  }

  function computeLocalClassification(strictness, slowRatio = state.slowRatio) {
    const n = state.totalFrames;
    const prevB = state.vsPrevBlock;
    const prevE = state.vsPrevExact;
    const s = Math.max(0, Math.min(100, Math.round(Number(strictness))));
    const r = normalizeSlowRatio(slowRatio);
    const t = Math.round(s * 3) / 100;
    const slowT = Math.round(t * r * 1e6) / 1e6;

    const decisions = new Array(n);
    const reps = new Array(n);
    let inferCount = 0;
    let curRep = 0;

    for (let i = 0; i < n; i++) {
      let isInfer = true;
      if (i > 0) {
        if (prevE[i] === 1) {
          isInfer = false;
        } else if (t <= 0) {
          isInfer = true;
        } else if (prevB[i] >= t) {
          isInfer = true;
        } else if (i < n - 1 && Math.min(prevB[i], prevB[i + 1]) >= slowT) {
          isInfer = true;
        } else {
          isInfer = false;
        }
      }
      if (isInfer) {
        decisions[i] = 1;
        curRep = i;
        inferCount += 1;
      } else {
        decisions[i] = 0;
      }
      reps[i] = curRep;
    }

    return {
      decisions,
      reps,
      inferFrames: inferCount,
      reuseFrames: Math.max(0, n - inferCount),
    };
  }

  function applyLocalThresholdPreview(nextStrictness, nextSlowRatio = state.slowRatio) {
    const s = Math.max(0, Math.min(100, Math.round(Number(nextStrictness))));
    const r = normalizeSlowRatio(nextSlowRatio);
    state.looseness = s;
    state.slowRatio = r;
    const res = computeLocalClassification(s, r);
    state.decisions = res.decisions;
    state.reps = res.reps;
    if (state.manualOverrideCount > 0 || state.manualOverrides.some((x) => x !== -1)) {
      state.manualOverrides = new Array(state.totalFrames).fill(-1);
      state.manualOverrideCount = 0;
    }
    state.localStats = {
      total: state.totalFrames,
      infer: res.inferFrames,
      reuse: res.reuseFrames,
      manualCount: 0,
    };
    updateThresholdLabels();
    updateStatsUI();
    updateMainOverlayAndCounter();
    renderCurrentMetricsCard();
    renderTimeline({ forceStatic: true });
  }

  // =========================================================================
  // 2. CANVAS IMAGE DRAWING & EXACT ASPECT-RATIO FIT
  // =========================================================================
  function fitCanvasToBox(canvas, availW, availH) {
    if (!canvas) return;
    const natW = canvas.width || 16;
    const natH = canvas.height || 9;
    const maxW = Math.max(64, availW);
    const maxH = Math.max(64, availH);
    const scale = Math.min(maxW / natW, maxH / natH);
    const fitW = Math.max(1, Math.floor(natW * scale));
    const fitH = Math.max(1, Math.floor(natH * scale));
    canvas.style.width = `${fitW}px`;
    canvas.style.height = `${fitH}px`;
  }

  function fitMainCanvas() {
    if (!state.open) return;
    const stage = el("rvMainStage");
    const canvas = el("rvMainCanvas");
    if (!stage || !canvas) return;
    const cs = window.getComputedStyle(stage);
    const padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
    const padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
    const availW = stage.clientWidth - padX - 12;
    const availH = stage.clientHeight - padY - 12;
    if (availW <= 0 || availH <= 0) return;
    fitCanvasToBox(canvas, availW, availH);
  }

  function drawImageToCanvas(canvas, img) {
    if (!canvas || !isDrawableReady(img)) return;
    const iw = drawableWidth(img);
    const ih = drawableHeight(img);
    const sizeChanged = canvas.width !== iw || canvas.height !== ih;
    if (sizeChanged) {
      canvas.width = iw;
      canvas.height = ih;
    }
    const ctx = canvas.getContext("2d");
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    if (sizeChanged && canvas.id === "rvMainCanvas") {
      fitMainCanvas();
    }
  }

  function scheduleRepWarmup(repIdx) {
    clearRepWarmupTimer();
    if (!state.open || state.dragMode === "scrub") return;
    if (repIdx < 0 || repIdx >= state.totalFrames) return;
    if (pool.getCached(repIdx) || pool.hasBlob(repIdx)) return;
    const vid = state.video?.video_id;
    state.repWarmupTimer = setTimeout(() => {
      state.repWarmupTimer = null;
      if (!state.open || !state.video || state.video.video_id !== vid) return;
      if (state.dragMode === "scrub") return;
      pool.prefetchSingleQuiet(repIdx, state.totalFrames);
    }, REP_WARMUP_DELAY_MS);
  }

  function updateMainOverlayAndCounter() {
    if (!state.open || !state.analysis) return;
    const idx = Math.max(0, Math.min(state.totalFrames - 1, state.currentFrame));
    const rep = state.reps[idx] ?? 0;
    const isInfer = state.decisions[idx] === 1;
    const isManual = state.manualOverrides[idx] !== -1;

    const canvasBox = el("rvCanvasBox");
    if (canvasBox) {
      if (state.isHoldingRep) {
        canvasBox.className = "rv-canvas-box is-compare-rep";
      } else if (isInfer) {
        canvasBox.className = "rv-canvas-box is-rep";
      } else {
        canvasBox.className = "rv-canvas-box is-reuse";
      }
    }

    const statusBadge = el("rvBadgeStatus");
    if (statusBadge) {
      if (isInfer) {
        statusBadge.textContent = t("review.badge_infer", { idx });
        statusBadge.className = "rv-badge rv-badge-infer tabular";
      } else {
        statusBadge.textContent = t("review.badge_reuse", { idx, rep });
        statusBadge.className = "rv-badge rv-badge-reuse tabular";
      }
    }
    el("rvBadgeManual")?.classList.toggle("hidden", !isManual);
    const cmpBadge = el("rvBadgeCompareRep");
    if (cmpBadge) {
      cmpBadge.classList.toggle("hidden", !state.isHoldingRep);
      if (state.isHoldingRep) {
        cmpBadge.textContent = t("review.badge_compare", { rep });
      }
    }
    const counter = el("rvTransportCounter");
    if (counter) {
      counter.textContent = t("review.transport_counter", { idx, total: state.totalFrames, rep });
    }
  }

  function renderMainFrame({ mode = "static" } = {}) {
    if (!state.open || !state.analysis) return;
    const idx = Math.max(0, Math.min(state.totalFrames - 1, state.currentFrame));
    state.currentFrame = idx;
    const rep = state.reps[idx] ?? 0;
    const displayIdx = state.isHoldingRep ? rep : idx;
    const isPlayMode = mode === "play" && state.isPlaying;
    const isScrubMode = mode === "scrub" || state.dragMode === "scrub";

    if (isPlayMode) {
      pool.resumePrefetch();
    } else if (isScrubMode || mode === "jump") {
      pool.pausePrefetch();
      clearRepWarmupTimer();
    }

    const canvas = el("rvMainCanvas");
    const cached = pool.getCached(displayIdx);
    const loadingEl = el("rvFrameLoading");
    const seq = ++state.mainDrawSeq;
    if (cached) {
      pool.cancelForeground();
      clearMainLoadingTimer();
      drawImageToCanvas(canvas, cached);
      state.mainDisplayedIdx = displayIdx;
      loadingEl.classList.add("hidden");
    } else if (isScrubMode) {
      clearMainLoadingTimer();
      state.mainLoadingTimer = setTimeout(() => {
        state.mainLoadingTimer = null;
        if (seq !== state.mainDrawSeq || !state.open) return;
        loadingEl.classList.remove("hidden");
      }, LOADING_DEBOUNCE_MS);
      const vid = state.video?.video_id;
      pool.loadScrub(displayIdx, {
        cancelPrefetch: true,
        onResult: (loadedIdx, res) => {
          if (!state.open || state.video?.video_id !== vid || res?.aborted) return;
          const activeTarget = state.isHoldingRep ? (state.reps[state.currentFrame] ?? 0) : state.currentFrame;
          if (state.dragMode === "scrub") {
            if (res?.img) {
              drawImageToCanvas(canvas, res.img);
              state.mainDisplayedIdx = loadedIdx;
            }
            if (loadedIdx === activeTarget) {
              clearMainLoadingTimer();
              loadingEl.classList.add("hidden");
            }
            return;
          }
          if (loadedIdx !== activeTarget) return;
          clearMainLoadingTimer();
          loadingEl.classList.add("hidden");
          if (res?.img) {
            drawImageToCanvas(canvas, res.img);
            state.mainDisplayedIdx = loadedIdx;
          }
        },
      });
    } else {
      clearMainLoadingTimer();
      state.mainLoadingTimer = setTimeout(() => {
        state.mainLoadingTimer = null;
        if (seq !== state.mainDrawSeq || !state.open) return;
        loadingEl.classList.remove("hidden");
      }, LOADING_DEBOUNCE_MS);
      pool.loadForeground(displayIdx, { cancelPrefetch: !isPlayMode }).then((res) => {
        if (seq !== state.mainDrawSeq || !state.open || res?.aborted) return;
        clearMainLoadingTimer();
        loadingEl.classList.add("hidden");
        if (res?.img) {
          drawImageToCanvas(canvas, res.img);
          state.mainDisplayedIdx = displayIdx;
        }
      });
    }

    if (isPlayMode) {
      const prefetch = [];
      if (rep !== displayIdx) prefetch.push(rep);
      for (let d = 1; d <= PLAY_PREFETCH_AHEAD; d++) {
        if (idx + d < state.totalFrames) prefetch.push(idx + d);
      }
      pool.prefetchList(prefetch, state.totalFrames);
    } else if (!isScrubMode && !state.isHoldingRep && rep !== idx) {
      scheduleRepWarmup(rep);
    }

    updateMainOverlayAndCounter();
    renderCurrentMetricsCard();
  }

  function renderCurrentMetricsCard() {
    if (!state.analysis) return;
    const idx = state.currentFrame;
    const total = state.totalFrames;
    const isInfer = state.decisions[idx] === 1;
    const isManual = state.manualOverrides[idx] !== -1;

    const pill = el("rvCurStatusPill");
    if (pill) {
      if (isInfer) {
        pill.textContent = isManual ? t("review.pill_infer_manual") : t("review.pill_infer");
        pill.className = "rv-mini-pill rv-mini-infer";
      } else {
        pill.textContent = isManual ? t("review.pill_reuse_manual") : t("review.pill_reuse");
        pill.className = "rv-mini-pill rv-mini-reuse";
      }
    }

    const prevEl = el("rvScorePrev");
    const nextEl = el("rvScoreNext");
    const minEl = el("rvScoreMinAdj");

    const fmt = (val) => (Number.isFinite(val) ? val.toFixed(1) : "—");

    if (idx <= 0) {
      prevEl.textContent = "—";
      nextEl.textContent = total > 1 ? fmt(state.vsPrevScore[1]) : "—";
      minEl.textContent = "—";
      return;
    }

    const prevScore = state.vsPrevScore[idx];
    const nextScore = idx < total - 1 ? state.vsPrevScore[idx + 1] : Number.NaN;
    const minScore = idx < total - 1 ? state.minAdjScore[idx] : Number.NaN;

    prevEl.textContent = fmt(prevScore);
    nextEl.textContent = fmt(nextScore);
    minEl.textContent = fmt(minScore);
  }

  // =========================================================================
  // 3. TOPBAR & SIDEBAR UI
  // =========================================================================
  function updateTopbarUI() {
    const v = state.video;
    if (!v) return;
    el("rvTitle").textContent = v.name;
    const scale = resolveScale(v.height, v.config?.scale_mode || "2");
    el("rvSubtitle").textContent = t("review.subtitle", {
      w: v.width,
      h: v.height,
      outW: v.width * scale,
      outH: v.height * scale,
      fps: formatFpsDisplay(v.fps),
      frames: tPlural("units.frames", v.frames),
    });

    const lockBadge = el("rvLockBadge");
    const btn = el("btnRvConfirm");
    const icon = el("btnRvConfirmIcon");
    const text = el("btnRvConfirmText");
    if (state.confirmed) {
      lockBadge.classList.remove("hidden");
      btn.classList.add("is-confirmed");
      icon.textContent = "🔓";
      text.textContent = t("review.btn_unconfirm");
    } else {
      lockBadge.classList.add("hidden");
      btn.classList.remove("is-confirmed");
      icon.textContent = "▶";
      text.textContent = t("review.btn_start");
    }
  }

  function updateThresholdLabels() {
    const s = state.looseness;
    const r = normalizeSlowRatio(state.slowRatio);
    const sSlider = el("rvLoosenessSlider");
    const kSlider = el("rvSlowRatioSlider");
    el("rvLoosenessVal").textContent = String(s);
    sSlider.value = String(s);
    sSlider.style.setProperty("--pct", `${s}%`);
    const kValEl = el("rvSlowRatioVal");
    if (kValEl) {
      kValEl.textContent = `${formatCompactNum(r)} × ${s} = ${formatCompactNum(r * s)}`;
    }
    if (kSlider) {
      kSlider.value = String(r);
      kSlider.style.setProperty("--pct", `${slowRatioToPercent(r).toFixed(2)}%`);
    }
    const resetBtn = el("rvBtnResetThresholds");
    if (resetBtn) {
      const isDefault = s === DEFAULT_STRICTNESS && Math.abs(r - DEFAULT_SLOW_RATIO) < 1e-6;
      resetBtn.classList.toggle("hidden", isDefault);
    }
  }

  function applyStatsNumbers({ total, infer, reuse, manualCount = state.manualOverrideCount }) {
    const pct = total > 0 ? (reuse / total) * 100 : 0;
    el("rvStatReusePct").textContent = `${pct.toFixed(1)}%`;
    const inferWrap = el("rvStatInferWrap");
    if (inferWrap) {
      const tpl = t("review.stat_need_upscale", { num: "\0" });
      const [before = "", after = ""] = tpl.split("\0");
      let strong = el("rvStatInferTop");
      if (!strong) {
        strong = document.createElement("strong");
        strong.id = "rvStatInferTop";
        strong.className = "rv-c-blue";
      }
      strong.textContent = String(infer);
      inferWrap.replaceChildren(document.createTextNode(before), strong, document.createTextNode(after));
    } else if (el("rvStatInferTop")) {
      el("rvStatInferTop").textContent = String(infer);
    }
    el("rvStatReuseNum").textContent = String(reuse);
    el("rvStatTotalNum").textContent = String(total);
    el("rvStatBarReuse").style.width = `${pct.toFixed(1)}%`;
    el("rvStatBarInfer").style.width = `${(100 - pct).toFixed(1)}%`;

    const manualEl = el("rvStatManual");
    manualEl.classList.toggle("hidden", manualCount === 0);
    manualEl.textContent = tPlural("review.stat_manual", manualCount);
  }

  function updateStatsUI() {
    if (!state.analysis) return;
    if (state.localStats) {
      applyStatsNumbers(state.localStats);
    } else {
      const stats = state.analysis.stats || {};
      const total = state.totalFrames;
      const infer = Number(stats.infer_frames ?? state.decisions.reduce((acc, d) => acc + (d === 1 ? 1 : 0), 0));
      const reuse = Math.max(0, total - infer);
      applyStatsNumbers({ total, infer, reuse, manualCount: state.manualOverrideCount });
    }

    el("rvBtnUndo").disabled = state.undoStack.length === 0 || state.overrideBusy;
    el("rvBtnRedo").disabled = state.redoStack.length === 0 || state.overrideBusy;
    el("rvBtnResetOverrides").disabled = state.manualOverrideCount === 0 || state.overrideBusy;
  }

  function updateTimelineCursor() {
    const strip = el("rvStripCanvas");
    const curve = el("rvCurveCanvas");
    if (!strip || !curve) return;
    if (state.dragMode === "range-move") {
      strip.style.cursor = "grabbing";
      curve.style.cursor = "grabbing";
      if (document.body) document.body.style.cursor = "grabbing";
      return;
    }
    if (state.dragMode === "range-left" || state.dragMode === "range-right") {
      if (document.body) document.body.style.cursor = "ew-resize";
      return;
    }
    if (document.body) document.body.style.cursor = "";
    strip.style.cursor = state.activeTool === "pointer" ? "pointer" : "crosshair";
    curve.style.cursor = "pointer";
  }

  function setTool(tool) {
    state.activeTool = tool;
    el("rvToolPointer").className = `tool-btn ${tool === "pointer" ? "active-pointer" : ""}`;
    el("rvToolInfer").className = `tool-btn ${tool === "infer" ? "active-infer" : ""}`;
    el("rvToolReuse").className = `tool-btn ${tool === "reuse" ? "active-reuse" : ""}`;
    el("rvToolErase").className = `tool-btn ${tool === "erase" ? "active-erase" : ""}`;
    updateTimelineCursor();
  }

  // =========================================================================
  // 4. TIMELINE RENDERING (DUAL SCORE CURVES + RANGE SCROLLBAR)
  // =========================================================================
  function getTimelineRect(wrap = el("rvTimelineWrap")) {
    const r = wrap.getBoundingClientRect();
    const left = r.left + (wrap.clientLeft || 0);
    const top = r.top + (wrap.clientTop || 0);
    const width = wrap.clientWidth || r.width;
    const height = wrap.clientHeight || r.height;
    return { left, top, right: left + width, bottom: top + height, width, height };
  }

  function clampViewStart(start, span, totalFrames = state.totalFrames) {
    if (totalFrames <= 0) return 0;
    // 缩小至全片及 80% 上限时强制左对齐（起点 0 固定贴左，留白全在右侧）
    if (span >= totalFrames) return 0;
    return Math.max(0, Math.min(totalFrames - span, start));
  }

  function formatZoomLabel(viewStart, viewEnd, totalFrames) {
    const span = Math.max(1, viewEnd - viewStart);
    if (span > totalFrames && totalFrames > 0) {
      const pct = Math.max(80, Math.min(100, Math.round((totalFrames / span) * 100)));
      return t("review.zoom_label_pct", { total: totalFrames, pct });
    }
    const visStart = Math.max(0, viewStart);
    const visEnd = Math.min(totalFrames, viewEnd);
    return t("review.zoom_label_range", { start: visStart, end: visEnd, span });
  }

  function formatTick(val) {
    if (Math.abs(val) < 0.05) return "0";
    if (Math.abs(val - Math.round(val)) < 0.05) return String(Math.round(val));
    return val.toFixed(1);
  }

  function frameToX(frameIdx, width) {
    const span = Math.max(1, state.viewEnd - state.viewStart);
    return ((frameIdx - state.viewStart) / span) * width;
  }

  function xToRawFrame(x, width) {
    const span = Math.max(1, state.viewEnd - state.viewStart);
    return Math.floor(state.viewStart + (x / Math.max(1, width)) * span);
  }

  function xToFrame(x, width) {
    return Math.max(0, Math.min(state.totalFrames - 1, xToRawFrame(x, width)));
  }

  function syncRangeScrollbar() {
    const thumb = el("rvRangeThumb");
    if (!thumb || state.totalFrames <= 0) return;
    const total = state.totalFrames;
    const span = Math.max(1, state.viewEnd - state.viewStart);
    let leftPct = 0;
    let widthPct = 100;
    if (span < total) {
      leftPct = (Math.max(0, state.viewStart) / total) * 100;
      widthPct = (span / total) * 100;
      if (leftPct + widthPct > 100) leftPct = Math.max(0, 100 - widthPct);
    }
    thumb.style.left = `${leftPct.toFixed(3)}%`;
    thumb.style.width = `${Math.max(0.5, widthPct).toFixed(3)}%`;
    const isRangeDragging =
      state.dragMode === "range-move" ||
      state.dragMode === "range-left" ||
      state.dragMode === "range-right";
    thumb.classList.toggle("dragging", isRangeDragging);
  }

  function getActiveThemeName() {
    return typeof document !== "undefined" && document.documentElement?.dataset?.theme === "light"
      ? "light"
      : "dark";
  }

  function getTimelinePalette(theme = getActiveThemeName()) {
    if (theme === "light") {
      return {
        stripBg: "#eef2f7",
        stripInfer: "#3b82f6",
        stripReuse: "#99f6e4",
        stripReuseEdge: "#0d9488",
        stripManualBar: "#d97706",
        stripManualWash: "rgba(245, 158, 11, 0.26)",
        curveGapBg: "#e2e8f0",
        plotBg: "#ffffff",
        gridLine: "#e2e8f0",
        tickText: "#64748b",
        plotTitle: "#334155",
        thresholdLine: "#d97706",
        thresholdBadge: "#b45309",
        divider: "#cbd5e1",
        upperLine: "#2563eb",
        upperFillTop: "rgba(37, 99, 235, 0.2)",
        upperFillBottom: "rgba(37, 99, 235, 0.02)",
        upperPeak: "#1d4ed8",
        lowerLine: "#0d9488",
        lowerFillTop: "rgba(13, 148, 136, 0.2)",
        lowerFillBottom: "rgba(13, 148, 136, 0.02)",
        lowerPeak: "#0f766e",
        boundLineStrip: "rgba(100, 116, 139, 0.45)",
        boundLineCurve: "rgba(100, 116, 139, 0.38)",
        hoverLine: "rgba(71, 85, 105, 0.35)",
        playheadStrip: "#0f172a",
        playheadCurve: "#0f172a",
        paintBorder: "#0f172a",
      };
    }
    return {
      stripBg: "#0b0f14",
      stripInfer: "#3b82f6",
      stripReuse: "#115e59",
      stripReuseEdge: "#14b8a6",
      stripManualBar: "#f59e0b",
      stripManualWash: "rgba(245, 158, 11, 0.25)",
      curveGapBg: "#070a0e",
      plotBg: "#0b0f14",
      gridLine: "#16202e",
      tickText: "#64748b",
      plotTitle: "#cbd5e1",
      thresholdLine: "#f59e0b",
      thresholdBadge: "#fcd34d",
      divider: "#1e293b",
      upperLine: "#60a5fa",
      upperFillTop: "rgba(59, 130, 246, 0.28)",
      upperFillBottom: "rgba(59, 130, 246, 0.02)",
      upperPeak: "#38bdf8",
      lowerLine: "#2dd4bf",
      lowerFillTop: "rgba(20, 184, 166, 0.26)",
      lowerFillBottom: "rgba(20, 184, 166, 0.02)",
      lowerPeak: "#5eead4",
      boundLineStrip: "rgba(148, 163, 184, 0.45)",
      boundLineCurve: "rgba(148, 163, 184, 0.35)",
      hoverLine: "rgba(148, 163, 184, 0.35)",
      playheadStrip: "#f8fafc",
      playheadCurve: "#f8fafc",
      paintBorder: "#f8fafc",
    };
  }

  function drawSubPlot(
    cctx,
    w,
    y0,
    subH,
    series,
    yMax,
    thresholdVal,
    {
      label,
      thresholdLabel,
      lineColor,
      fillTop,
      fillBottom,
      peakColor,
      palette,
      visStart,
      visEnd,
      span,
      pxPerFrame,
      contentX0,
      contentX1,
      skipNaN = false,
    }
  ) {
    const padTop = 16;
    const padBot = 10;
    const plotH = Math.max(20, subH - padTop - padBot);
    const valToY = (v) => {
      const clamped = Math.max(0, Math.min(v, yMax));
      return y0 + padTop + plotH * (1 - clamped / Math.max(1e-6, yMax));
    };
    const baseY = y0 + padTop + plotH;

    // Background
    cctx.fillStyle = palette.plotBg;
    cctx.fillRect(0, y0, w, subH);

    // Pure numeric score gridlines (zero '%')
    cctx.strokeStyle = palette.gridLine;
    cctx.lineWidth = 1;
    cctx.fillStyle = palette.tickText;
    cctx.font = "10px ui-monospace, Consolas, monospace";
    const ticks = [0, yMax / 3, (yMax * 2) / 3, yMax];
    for (const g of ticks) {
      const gy = Math.round(valToY(g)) + 0.5;
      cctx.beginPath();
      cctx.moveTo(0, gy);
      cctx.lineTo(w, gy);
      cctx.stroke();
      cctx.fillText(formatTick(g), 6, gy - 2);
    }

    // Build curve points (grouped into segments when skipping NaN endpoints)
    const segments = [];
    let curSeg = [];
    const clippedXs = [];
    const flushSeg = () => {
      if (curSeg.length > 0) {
        segments.push(curSeg);
        curSeg = [];
      }
    };

    if (visEnd > visStart) {
      if (pxPerFrame >= 0.75) {
        for (let i = visStart; i < visEnd; i++) {
          const val = series[i];
          if (skipNaN && !Number.isFinite(val)) {
            flushSeg();
            continue;
          }
          const safeVal = Number.isFinite(val) ? val : 0;
          const x = frameToX(i + 0.5, w);
          curSeg.push([x, valToY(safeVal)]);
          if (safeVal > yMax) clippedXs.push(x);
        }
        flushSeg();
      } else {
        const framesPerPx = span / w;
        const pxStart = Math.max(0, Math.floor(frameToX(visStart, w)));
        const pxEnd = Math.min(w, Math.ceil(frameToX(visEnd, w)));
        for (let px = pxStart; px < pxEnd; px++) {
          const rawF0 = Math.floor(state.viewStart + px * framesPerPx);
          const rawF1 = Math.floor(state.viewStart + (px + 1) * framesPerPx);
          if (rawF1 < visStart || rawF0 >= visEnd) continue;
          const xCenter = Math.max(contentX0, Math.min(contentX1, px + 0.5));
          const f0 = Math.max(visStart, rawF0);
          const f1 = Math.min(visEnd, Math.max(f0 + 1, rawF1));
          let maxVal = -1;
          for (let f = f0; f < f1; f++) {
            const v = series[f];
            if (skipNaN && !Number.isFinite(v)) continue;
            const sv = Number.isFinite(v) ? v : 0;
            if (sv > maxVal) maxVal = sv;
          }
          if (maxVal < 0) {
            flushSeg();
            continue;
          }
          curSeg.push([xCenter, valToY(maxVal)]);
          if (maxVal > yMax) clippedXs.push(xCenter);
        }
        flushSeg();
      }
    }

    for (const pts of segments) {
      if (pts.length === 0) continue;
      if (pts.length >= 2) {
        cctx.beginPath();
        cctx.moveTo(pts[0][0], baseY);
        for (let i = 0; i < pts.length; i++) cctx.lineTo(pts[i][0], pts[i][1]);
        cctx.lineTo(pts[pts.length - 1][0], baseY);
        cctx.closePath();
        const grad = cctx.createLinearGradient(0, y0 + padTop, 0, baseY);
        grad.addColorStop(0, fillTop);
        grad.addColorStop(1, fillBottom);
        cctx.fillStyle = grad;
        cctx.fill();

        cctx.beginPath();
        cctx.moveTo(pts[0][0], pts[0][1]);
        for (let i = 1; i < pts.length; i++) cctx.lineTo(pts[i][0], pts[i][1]);
        cctx.strokeStyle = lineColor;
        cctx.lineWidth = 1.4;
        cctx.stroke();
      } else {
        cctx.fillStyle = lineColor;
        cctx.beginPath();
        cctx.arc(pts[0][0], pts[0][1], 1.8, 0, Math.PI * 2);
        cctx.fill();
      }
    }

    if (clippedXs.length > 0) {
      cctx.fillStyle = peakColor;
      for (let i = 0; i < clippedXs.length; i++) {
        cctx.beginPath();
        cctx.arc(clippedXs[i], y0 + padTop, 2.0, 0, Math.PI * 2);
        cctx.fill();
      }
    }

    // Horizontal threshold line
    const thX0 = Math.max(0, contentX0);
    const thX1 = Math.min(w, contentX1);
    if (thX1 > thX0) {
      const ty = Math.round(valToY(thresholdVal)) + 0.5;
      cctx.save();
      cctx.strokeStyle = palette.thresholdLine;
      cctx.lineWidth = 1.5;
      cctx.setLineDash([5, 3]);
      cctx.beginPath();
      cctx.moveTo(thX0, ty);
      cctx.lineTo(thX1, ty);
      cctx.stroke();
      cctx.restore();
    }

    // Sub-plot title (top-left) and threshold badge (top-right)
    const uiFont =
      (typeof window !== "undefined" &&
        window.getComputedStyle?.(document.documentElement)?.getPropertyValue("--font")?.trim()) ||
      "system-ui, -apple-system, 'Segoe UI', sans-serif";
    cctx.font = `10.5px ${uiFont}`;
    cctx.fillStyle = palette.plotTitle;
    cctx.fillText(label, 38, y0 + 12);

    const badgeText = thresholdVal > yMax ? `${thresholdLabel} ↑` : thresholdLabel;
    cctx.font = "10.5px ui-monospace, Consolas, monospace";
    const tw = cctx.measureText(badgeText).width;
    cctx.fillStyle = palette.thresholdBadge;
    cctx.fillText(badgeText, Math.max(8, w - tw - 8), y0 + 12);
  }

  function rebuildTimelineStaticLayers(w, stripH, curveH, dpr, staticKey, palette) {
    const pw = Math.floor(w * dpr);
    const pStripH = Math.floor(stripH * dpr);
    const pCurveH = Math.floor(curveH * dpr);
    const stripOff = tlCache.stripCanvas || el("rvStripCanvas");
    const curveOff = tlCache.curveCanvas || el("rvCurveCanvas");
    if (stripOff.width !== pw || stripOff.height !== pStripH) {
      stripOff.width = pw;
      stripOff.height = pStripH;
    }
    if (curveOff.width !== pw || curveOff.height !== pCurveH) {
      curveOff.width = pw;
      curveOff.height = pCurveH;
    }

    const total = state.totalFrames;
    const span = Math.max(1, state.viewEnd - state.viewStart);
    const pxPerFrame = w / span;
    const visStart = Math.max(0, state.viewStart);
    const visEnd = Math.min(total, state.viewEnd);
    const contentX0 = frameToX(0, w);
    const contentX1 = frameToX(total, w);

    // --- A. Status Strip (blue=infer, teal=reuse, amber=manual override) ---
    const sctx = stripOff.getContext("2d");
    sctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    sctx.fillStyle = palette.stripBg;
    sctx.fillRect(0, 0, w, stripH);

    if (visEnd > visStart) {
      if (pxPerFrame >= 1.0) {
        for (let i = visStart; i < visEnd; i++) {
          const x = frameToX(i, w);
          const fw = Math.max(1, pxPerFrame + 0.35);
          const isInfer = state.decisions[i] === 1;
          sctx.fillStyle = isInfer ? palette.stripInfer : palette.stripReuse;
          sctx.fillRect(x, 0, fw, stripH);
          if (!isInfer) {
            sctx.fillStyle = palette.stripReuseEdge;
            sctx.fillRect(x, stripH - 3, fw, 3);
          }
          if (state.manualOverrides[i] !== -1) {
            sctx.fillStyle = palette.stripManualBar;
            sctx.fillRect(x, 0, fw, 4);
            sctx.fillStyle = palette.stripManualWash;
            sctx.fillRect(x, 4, fw, stripH - 4);
          }
        }
      } else {
        const framesPerPx = span / w;
        const pxStart = Math.max(0, Math.floor(frameToX(visStart, w)));
        const pxEnd = Math.min(w, Math.ceil(frameToX(visEnd, w)));
        for (let px = pxStart; px < pxEnd; px++) {
          const rawF0 = Math.floor(state.viewStart + px * framesPerPx);
          const rawF1 = Math.floor(state.viewStart + (px + 1) * framesPerPx);
          if (rawF1 < visStart || rawF0 >= visEnd) continue;
          const drawX0 = Math.max(px, contentX0);
          const drawX1 = Math.min(px + 1, contentX1);
          const drawW = drawX1 - drawX0;
          if (drawW <= 0) continue;
          const f0 = Math.max(visStart, rawF0);
          const f1 = Math.min(visEnd, Math.max(f0 + 1, rawF1));
          let hasInfer = false;
          let hasManual = false;
          for (let f = f0; f < f1; f++) {
            if (state.decisions[f] === 1) hasInfer = true;
            if (state.manualOverrides[f] !== -1) hasManual = true;
            if (hasInfer && hasManual) break;
          }
          sctx.fillStyle = hasInfer ? palette.stripInfer : palette.stripReuse;
          sctx.fillRect(drawX0, 0, drawW, stripH);
          if (!hasInfer) {
            sctx.fillStyle = palette.stripReuseEdge;
            sctx.fillRect(drawX0, stripH - 3, drawW, 3);
          }
          if (hasManual) {
            sctx.fillStyle = palette.stripManualBar;
            sctx.fillRect(drawX0, 0, drawW, 4);
            sctx.fillStyle = palette.stripManualWash;
            sctx.fillRect(drawX0, 4, drawW, stripH - 4);
          }
        }
      }
    }

    if (state.viewEnd > total) {
      sctx.strokeStyle = palette.boundLineStrip;
      sctx.lineWidth = 1;
      const bx = Math.round(contentX1) - 0.5;
      sctx.beginPath();
      sctx.moveTo(bx, 0);
      sctx.lineTo(bx, stripH);
      sctx.stroke();
    }

    // --- B. Dual Stacked Difference Score Curves ---
    const cctx = curveOff.getContext("2d");
    cctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    cctx.fillStyle = palette.curveGapBg;
    cctx.fillRect(0, 0, w, curveH);

    const gap = 6;
    const upperH = Math.max(40, Math.floor((curveH - gap) * 0.5));
    const lowerY0 = upperH + gap;
    const lowerH = Math.max(40, curveH - lowerY0);

    const upperMax = FIXED_UPPER_Y_MAX;
    const lowerMax = FIXED_LOWER_Y_MAX;
    const mainTh = state.looseness;
    const slowTh = state.looseness * state.slowRatio;

    const common = {
      palette,
      visStart,
      visEnd,
      span,
      pxPerFrame,
      contentX0,
      contentX1,
    };

    drawSubPlot(cctx, w, 0, upperH, state.vsPrevScore, upperMax, mainTh, {
      ...common,
      label: t("review.vs_prev"),
      thresholdLabel: t("review.curve_upper_threshold", { val: mainTh.toFixed(1) }),
      lineColor: palette.upperLine,
      fillTop: palette.upperFillTop,
      fillBottom: palette.upperFillBottom,
      peakColor: palette.upperPeak,
      skipNaN: false,
    });

    // Divider line between upper & lower plots
    cctx.fillStyle = palette.divider;
    cctx.fillRect(0, upperH, w, 1);
    cctx.fillRect(0, lowerY0 - 1, w, 1);

    drawSubPlot(cctx, w, lowerY0, lowerH, state.minAdjScore, lowerMax, slowTh, {
      ...common,
      label: t("review.min_adj"),
      thresholdLabel: t("review.curve_lower_threshold", {
        val: slowTh.toFixed(1),
        ratio: state.slowRatio.toFixed(2),
      }),
      lineColor: palette.lowerLine,
      fillTop: palette.lowerFillTop,
      fillBottom: palette.lowerFillBottom,
      peakColor: palette.lowerPeak,
      skipNaN: true,
    });

    if (state.viewEnd > total) {
      cctx.strokeStyle = palette.boundLineCurve;
      cctx.lineWidth = 1;
      const bx = Math.round(contentX1) - 0.5;
      cctx.beginPath();
      cctx.moveTo(bx, 0);
      cctx.lineTo(bx, curveH);
      cctx.stroke();
    }

    tlCache.w = w;
    tlCache.stripH = stripH;
    tlCache.curveH = curveH;
    tlCache.dpr = dpr;
    tlCache.staticKey = staticKey;
    tlCache.dirtyStatic = false;
  }

  function flushTimeline() {
    if (!state.open || !state.analysis || state.totalFrames <= 0) return;
    const wrap = el("rvTimelineWrap");
    if (!wrap) return;
    const w = wrap.clientWidth;
    const stripH = 26;
    const curveH = Math.max(90, wrap.clientHeight - stripH);
    if (w <= 0) return;

    const theme = getActiveThemeName();
    const palette = getTimelinePalette(theme);
    const dpr = window.devicePixelRatio || 1;
    const staticKey = [
      theme,
      getLanguage(),
      state.analysis.revision ?? 0,
      state.analysis.analysis_id ?? "",
      state.totalFrames,
      state.viewStart,
      state.viewEnd,
      state.looseness,
      state.slowRatio,
      state.manualOverrideCount,
      w,
      curveH,
      dpr,
    ].join("|");

    if (tlCache.dirtyStatic || tlCache.staticKey !== staticKey) {
      el("rvZoomLabel").textContent = formatZoomLabel(state.viewStart, state.viewEnd, state.totalFrames);
      rebuildTimelineStaticLayers(w, stripH, curveH, dpr, staticKey, palette);
    }

    syncRangeScrollbar();

    const pw = Math.floor(w * dpr);
    const pStripH = Math.floor(stripH * dpr);
    const pCurveH = Math.floor(curveH * dpr);
    const stripCanvas = el("rvStripCanvas");
    const curveCanvas = el("rvCurveCanvas");
    if (stripCanvas.width !== pw || stripCanvas.height !== pStripH) {
      stripCanvas.width = pw;
      stripCanvas.height = pStripH;
    }
    if (curveCanvas.width !== pw || curveCanvas.height !== pCurveH) {
      curveCanvas.width = pw;
      curveCanvas.height = pCurveH;
    }

    const phX = frameToX(state.currentFrame + 0.5, w);

    // Composite strip + dynamic paint selection & playhead
    const sctx = stripCanvas.getContext("2d");
    sctx.setTransform(1, 0, 0, 1, 0, 0);
    if (tlCache.stripCanvas) {
      sctx.drawImage(tlCache.stripCanvas, 0, 0);
    }
    sctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (state.dragMode === "paint") {
      const a = Math.min(state.dragStartFrame, state.dragEndFrame);
      const b = Math.max(state.dragStartFrame, state.dragEndFrame);
      const x1 = frameToX(a, w);
      const x2 = frameToX(b + 1, w);
      sctx.fillStyle = state.activeTool === "reuse"
        ? "rgba(20, 184, 166, 0.45)"
        : state.activeTool === "infer"
          ? "rgba(59, 130, 246, 0.45)"
          : "rgba(245, 158, 11, 0.45)";
      sctx.fillRect(x1, 0, Math.max(2, x2 - x1), stripH);
      sctx.strokeStyle = palette.paintBorder;
      sctx.lineWidth = 1.5;
      sctx.strokeRect(x1 + 0.5, 0.5, Math.max(2, x2 - x1) - 1, stripH - 1);
    }
    sctx.fillStyle = palette.playheadStrip;
    sctx.fillRect(phX - 1, 0, 2, stripH);

    // Composite dual curves + hover crosshair & playhead
    const cctx = curveCanvas.getContext("2d");
    cctx.setTransform(1, 0, 0, 1, 0, 0);
    if (tlCache.curveCanvas) {
      cctx.drawImage(tlCache.curveCanvas, 0, 0);
    }
    cctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (
      state.hoverFrame >= 0 &&
      state.hoverFrame < state.totalFrames &&
      state.hoverFrame >= state.viewStart &&
      state.hoverFrame < state.viewEnd
    ) {
      const hx = frameToX(state.hoverFrame + 0.5, w);
      cctx.strokeStyle = palette.hoverLine;
      cctx.lineWidth = 1;
      cctx.beginPath();
      cctx.moveTo(hx, 0);
      cctx.lineTo(hx, curveH);
      cctx.stroke();
    }
    cctx.strokeStyle = palette.playheadCurve;
    cctx.lineWidth = 1.5;
    cctx.beginPath();
    cctx.moveTo(phX, 0);
    cctx.lineTo(phX, curveH);
    cctx.stroke();
  }

  function renderTimeline({ forceStatic = false, immediate = false } = {}) {
    if (!state.open || !state.analysis || state.totalFrames <= 0) return;
    if (forceStatic) {
      invalidateTimelineStatic();
    }
    if (immediate) {
      cancelTimelineRaf();
      flushTimeline();
      return;
    }
    if (tlCache.rafId !== null) return;
    tlCache.rafId = requestAnimationFrame(() => {
      tlCache.rafId = null;
      flushTimeline();
    });
  }

  function zoomTimeline(factor, anchorRatio = 0.5) {
    if (state.totalFrames <= 0) return;
    const minSpan = Math.min(state.totalFrames, 24);
    const maxSpan = Math.max(state.totalFrames, Math.floor(state.totalFrames * 1.25));
    const curSpan = Math.max(1, state.viewEnd - state.viewStart);
    const visStart = Math.max(0, state.viewStart);
    const visEnd = Math.min(state.totalFrames, state.viewEnd);

    let anchorFrame;
    if (anchorRatio <= 0) anchorFrame = visStart;
    else if (anchorRatio >= 1) anchorFrame = visEnd;
    else anchorFrame = state.viewStart + curSpan * anchorRatio;

    const newSpan = Math.max(minSpan, Math.min(maxSpan, Math.round(curSpan * factor)));
    let rawStart;
    if (newSpan >= state.totalFrames) {
      rawStart = 0;
    } else if (anchorRatio <= 0) {
      rawStart = anchorFrame;
    } else if (anchorRatio >= 1) {
      rawStart = anchorFrame - newSpan;
    } else {
      rawStart = anchorFrame - newSpan * anchorRatio;
    }

    const newStart = clampViewStart(Math.round(rawStart), newSpan, state.totalFrames);
    state.viewStart = newStart;
    state.viewEnd = newStart + newSpan;
    renderTimeline({ forceStatic: true });
  }

  // Edge auto-pan during scrub when zoomed in and cursor enters left/right hot zones
  function computeEdgeAutoPanSpeed(clientX, rect) {
    const span = state.viewEnd - state.viewStart;
    if (span >= state.totalFrames) return 0;
    let intensity = 0;
    if (clientX < rect.left + EDGE_PAN_ZONE_PX && state.viewStart > 0) {
      const dist = rect.left + EDGE_PAN_ZONE_PX - clientX;
      intensity = -Math.min(1.6, Math.max(0.08, dist / EDGE_PAN_ZONE_PX));
    } else if (clientX > rect.right - EDGE_PAN_ZONE_PX && state.viewEnd < state.totalFrames) {
      const dist = clientX - (rect.right - EDGE_PAN_ZONE_PX);
      intensity = Math.min(1.6, Math.max(0.08, dist / EDGE_PAN_ZONE_PX));
    }
    return intensity;
  }

  function stepEdgeAutoPan(ts) {
    if (!state.open || state.dragMode !== "scrub") {
      stopAutoPan();
      return;
    }
    const wrapRect = state.dragWrapRect || getTimelineRect();
    const intensity = computeEdgeAutoPanSpeed(state.scrubClientX, wrapRect);
    if (intensity === 0) {
      stopAutoPan();
      return;
    }
    if (!state.autoPanLastTs) {
      state.autoPanLastTs = ts;
    }
    const dt = Math.min(0.05, Math.max(0, (ts - state.autoPanLastTs) / 1000));
    state.autoPanLastTs = ts;

    const span = Math.max(1, state.viewEnd - state.viewStart);
    state.autoPanCarry += intensity * span * 1.4 * dt;
    const step = state.autoPanCarry > 0
      ? Math.floor(state.autoPanCarry)
      : Math.ceil(state.autoPanCarry);
    if (step !== 0) {
      state.autoPanCarry -= step;
      const newStart = clampViewStart(state.viewStart + step, span, state.totalFrames);
      if (newStart !== state.viewStart) {
        state.viewStart = newStart;
        state.viewEnd = newStart + span;
        invalidateTimelineStatic();
        const f = xToFrame(state.scrubClientX - wrapRect.left, wrapRect.width);
        state.currentFrame = f;
        renderMainFrame({ mode: "scrub" });
        renderTimeline({ forceStatic: true });
      }
    }

    state.autoPanRafId = requestAnimationFrame(stepEdgeAutoPan);
  }

  function ensureAutoPanRunning() {
    if (state.autoPanRafId !== null || state.dragMode !== "scrub") return;
    const wrapRect = state.dragWrapRect || getTimelineRect();
    if (computeEdgeAutoPanSpeed(state.scrubClientX, wrapRect) === 0) return;
    state.autoPanLastTs = 0;
    state.autoPanCarry = 0;
    state.autoPanRafId = requestAnimationFrame(stepEdgeAutoPan);
  }

  // =========================================================================
  // 5. COMMIT THRESHOLDS & OVERRIDES SYNC
  // =========================================================================
  function commitThresholds(reqStrictness, reqSlowRatio = state.slowRatio) {
    if (!state.video || !state.open) return Promise.resolve();
    const normRatio = normalizeSlowRatio(reqSlowRatio);
    const seq = ++state.recalcSeq;
    const hadOverrides =
      Number(state.analysis?.manual_override_frames ?? state.analysis?.stats?.manual_override_frames ?? 0) > 0;
    const wasConfirmed = state.confirmed;
    const stateEl = el("rvRecalcState");
    clearRecalcIndicatorTimer();
    stateEl.classList.add("hidden");
    state.recalcBusy = true;
    state.recalcIndicatorTimer = setTimeout(() => {
      state.recalcIndicatorTimer = null;
      if (!state.open || seq !== state.recalcSeq || !state.recalcBusy) return;
      stateEl.textContent = t("review.syncing");
      stateEl.classList.remove("hidden");
    }, RECALC_INDICATOR_DELAY_MS);

    const p = (async () => {
      try {
        const res = await api.recalculate(state.video.video_id, {
          strategy: "reuse",
          strictness: reqStrictness,
          slow_ratio: normRatio,
        });
        if (!state.open || seq !== state.recalcSeq) return;
        if (state.analysis && res.revision < state.analysis.revision) return;

        state.analysis = res;
        state.strategy = "reuse";
        state.committedLooseness = res.strictness ?? reqStrictness;
        state.committedSlowRatio = normalizeSlowRatio(res.slow_ratio ?? normRatio);
        state.undoStack = [];
        state.redoStack = [];
        state.confirmed = false;
        if (state.video) {
          state.video.confirmed = false;
          state.video.status = "analyzed";
          state.video.strategy = res.strategy;
          state.video.strictness = res.strictness;
          state.video.slow_ratio = state.committedSlowRatio;
          if (state.video.config) {
            state.video.config = {
              ...state.video.config,
              strategy: res.strategy,
              strictness: res.strictness,
              slow_ratio: state.committedSlowRatio,
            };
          }
          state.video.reuse_rate = res.stats?.reuse_rate;
          state.video.infer_frames = res.stats?.infer_frames;
          state.video.reuse_frames = res.stats?.reuse_frames;
          onVideoUpdated?.(state.video);
        }

        if (state.looseness === reqStrictness && Math.abs(state.slowRatio - normRatio) < 1e-6) {
          buildDerivedArrays();
          updateTopbarUI();
          updateThresholdLabels();
          updateStatsUI();
          updateMainOverlayAndCounter();
          renderCurrentMetricsCard();
          renderTimeline({ forceStatic: true });
        }
        stateEl.classList.add("hidden");

        if (hadOverrides && wasConfirmed) {
          toast(t("toast.review_recalc_cleared_both"));
        } else if (hadOverrides) {
          toast(t("toast.review_recalc_cleared_manual"));
        } else if (wasConfirmed) {
          toast(t("toast.review_recalc_unlocked"));
        }
      } catch (err) {
        if (seq === state.recalcSeq) {
          stateEl.classList.add("hidden");
          toast(t("toast.review_save_threshold_failed", { error: err.message }), "error");
        }
      } finally {
        if (seq === state.recalcSeq) {
          clearRecalcIndicatorTimer();
          stateEl.classList.add("hidden");
          state.recalcBusy = false;
          state.recalcPromise = null;
        }
      }
    })();

    state.recalcPromise = p;
    return p;
  }

  async function commitOverridesPayload(payload, { undoSnapshot = null, redoSnapshot = null, label = "" } = {}) {
    if (!state.video || !state.analysis || state.overrideBusy) return false;
    state.overrideBusy = true;
    const wasConfirmed = state.confirmed;
    try {
      const res = await api.applyOverrides(state.video.video_id, payload);
      if (!state.open) return false;
      if (undoSnapshot !== null) {
        state.undoStack.push(undoSnapshot);
        if (state.undoStack.length > MAX_UNDO_STEPS) state.undoStack.shift();
      }
      if (redoSnapshot !== null) {
        state.redoStack.push(redoSnapshot);
        if (state.redoStack.length > MAX_UNDO_STEPS) state.redoStack.shift();
      }
      state.analysis = res;
      state.confirmed = false;
      if (state.video) {
        state.video.confirmed = false;
        state.video.status = "analyzed";
        state.video.reuse_rate = res.stats?.reuse_rate;
        state.video.infer_frames = res.stats?.infer_frames;
        state.video.reuse_frames = res.stats?.reuse_frames;
        onVideoUpdated?.(state.video);
      }
      buildDerivedArrays();
      updateTopbarUI();
      updateStatsUI();
      renderMainFrame();
      renderTimeline({ forceStatic: true });
      if (wasConfirmed) {
        toast(label ? t("toast.review_edit_unlocked", { label }) : t("toast.review_edit_unlocked_default"));
      } else if (label) {
        toast(label);
      }
      return true;
    } catch (err) {
      toast(t("toast.review_edit_failed", { error: err.message }), "error");
      return false;
    } finally {
      state.overrideBusy = false;
      updateStatsUI();
    }
  }

  async function applyBatchOverride(startF, endF, tool) {
    if (!state.analysis) return;
    const a = Math.max(0, Math.min(startF, endF));
    const b = Math.min(state.totalFrames - 1, Math.max(startF, endF));
    if (tool === "reuse" && a === 0 && b === 0) {
      toast(t("toast.review_frame0_locked"));
      return;
    }
    const action = tool === "reuse" ? "reuse" : tool === "infer" ? "infer" : "clear";
    const snapshot = compressOverridesToOps(state.manualOverrides);
    const labelMap = {
      infer: t("review.tool_infer"),
      reuse: t("review.tool_reuse"),
      clear: t("review.tool_erase"),
    };
    const prevRedo = state.redoStack;
    state.redoStack = [];
    const ok = await commitOverridesPayload(
      { operations: [{ start: a, end: b, action }] },
      { undoSnapshot: snapshot, label: t("toast.review_batch_label", { action: labelMap[action], a, b }) }
    );
    if (!ok) state.redoStack = prevRedo;
  }

  async function undoOverride() {
    if (state.undoStack.length === 0 || state.overrideBusy) return;
    const currentSnap = compressOverridesToOps(state.manualOverrides);
    const targetSnap = state.undoStack.pop();
    const ok = await commitOverridesPayload(
      { operations: targetSnap, replace_all: true },
      { redoSnapshot: currentSnap, label: t("toast.review_undone") }
    );
    if (!ok) state.undoStack.push(targetSnap);
  }

  async function redoOverride() {
    if (state.redoStack.length === 0 || state.overrideBusy) return;
    const currentSnap = compressOverridesToOps(state.manualOverrides);
    const targetSnap = state.redoStack.pop();
    const ok = await commitOverridesPayload(
      { operations: targetSnap, replace_all: true },
      { undoSnapshot: currentSnap, label: t("toast.review_redone") }
    );
    if (!ok) state.redoStack.push(targetSnap);
  }

  async function resetAllOverrides() {
    if (state.manualOverrideCount === 0 || state.overrideBusy) return;
    const snapshot = compressOverridesToOps(state.manualOverrides);
    const prevRedo = state.redoStack;
    state.redoStack = [];
    const ok = await commitOverridesPayload(
      { reset: true },
      { undoSnapshot: snapshot, label: t("toast.review_reset_all") }
    );
    if (!ok) state.redoStack = prevRedo;
  }

  // =========================================================================
  // 6. MAIN PLAYBACK & NAVIGATION
  // =========================================================================
  function jumpToFrame(f, { mode = "jump" } = {}) {
    if (state.totalFrames <= 0) return;
    state.currentFrame = Math.max(0, Math.min(state.totalFrames - 1, Math.floor(f)));
    renderMainFrame({ mode });
    renderTimeline();
  }

  function stopMainPlayback() {
    state.isPlaying = false;
    const btn = el("btnRvPlayPause");
    if (btn) btn.textContent = t("review.play");
    if (state.playTimer) {
      clearInterval(state.playTimer);
      state.playTimer = null;
    }
    pool.pausePrefetch();
  }

  function toggleMainPlayback() {
    if (state.totalFrames <= 0) return;
    if (state.isPlaying) {
      stopMainPlayback();
      return;
    }
    state.isPlaying = true;
    pool.resumePrefetch();
    el("btnRvPlayPause").textContent = t("review.pause");
    const intervalMs = Math.max(16, Math.round(1000 / Math.max(1, state.fps || 24)));
    state.playTimer = setInterval(() => {
      if (!state.open || !state.isPlaying) {
        stopMainPlayback();
        return;
      }
      const next = state.currentFrame + 1 >= state.totalFrames ? 0 : state.currentFrame + 1;
      jumpToFrame(next, { mode: "play" });
    }, intervalMs);
  }

  // =========================================================================
  // 7. EVENT BINDINGS & UNSAVED CHANGES GUARD
  // =========================================================================
  function updateTooltip(clientX, clientY, text) {
    const wrapRect = getTimelineRect();
    const tip = el("rvTimelineTooltip");
    tip.textContent = text;
    tip.classList.remove("hidden");
    const tipW = tip.offsetWidth || 160;
    let left = clientX - wrapRect.left + 12;
    if (left + tipW > wrapRect.width - 8) left = clientX - wrapRect.left - tipW - 12;
    left = Math.max(4, Math.min(Math.max(4, wrapRect.width - tipW - 4), left));
    const top = Math.max(-28, clientY - wrapRect.top - 32);
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }

  function hasUnsavedChanges() {
    const init = state.initialSnapshot;
    if (!init || !state.analysis) return false;
    if (state.strategy !== init.strategy) return true;
    if (Number(state.looseness) !== Number(init.looseness)) return true;
    if (Math.abs(Number(state.slowRatio) - Number(init.slowRatio)) > 1e-6) return true;
    if (Boolean(state.confirmed) !== Boolean(init.confirmed)) return true;
    const curOv = state.manualOverrides || [];
    const initOv = init.manualOverrides || [];
    if (curOv.length !== initOv.length) return true;
    for (let i = 0; i < curOv.length; i++) {
      if (curOv[i] !== initOv[i]) return true;
    }
    return false;
  }

  function closeReviewCancelModal() {
    const modal = el("reviewCancelModal");
    if (modal) modal.classList.remove("open");
    document.body.classList.toggle("modal-open", Boolean(document.querySelector(".modal-backdrop.open")));
  }

  function openReviewCancelModal() {
    const modal = el("reviewCancelModal");
    if (!modal) return false;
    modal.classList.add("open");
    document.body.classList.add("modal-open");
    return true;
  }

  function finishClose() {
    closeReviewCancelModal();
    closeWorkbench();
    if (isStandaloneWindow) {
      onRequestCloseWindow?.();
    } else {
      onBackToQueue?.();
    }
  }

  function requestCancelOrClose() {
    if (!state.open) {
      if (isStandaloneWindow) onRequestCloseWindow?.();
      return;
    }
    if (!hasUnsavedChanges()) {
      finishClose();
      return;
    }
    openReviewCancelModal();
  }

  async function saveChangesAndClose() {
    const v = state.video;
    if (!v) return;
    const confirmBtn = el("btnRvConfirm");
    const saveOnlyBtn = el("btnSaveOnlyCloseReview");
    const saveStartBtn = el("btnSaveAndCloseReview");
    if (confirmBtn) confirmBtn.disabled = true;
    if (saveOnlyBtn) saveOnlyBtn.disabled = true;
    if (saveStartBtn) saveStartBtn.disabled = true;
    try {
      if (state.recalcPromise) {
        await state.recalcPromise;
      }
      if (
        state.looseness !== state.committedLooseness ||
        Math.abs(state.slowRatio - state.committedSlowRatio) > 1e-6
      ) {
        await commitThresholds(state.looseness, state.slowRatio);
      }
      const updated = await api.getVideo(v.video_id);
      state.video = { ...state.video, ...updated };
      state.confirmed = Boolean(updated.confirmed);
      state.initialSnapshot = {
        strategy: state.strategy,
        looseness: state.looseness,
        slowRatio: state.slowRatio,
        manualOverrides: Array.from(state.manualOverrides),
        confirmed: Boolean(updated.confirmed),
      };
      onVideoUpdated?.(updated);
      toast(t("toast.review_saved_close"));
      finishClose();
    } catch (err) {
      toast(t("toast.review_save_failed", { error: err.message }), "error");
    } finally {
      if (confirmBtn) confirmBtn.disabled = false;
      if (saveOnlyBtn) saveOnlyBtn.disabled = false;
      if (saveStartBtn) saveStartBtn.disabled = false;
    }
  }

  async function confirmAndClose() {
    const v = state.video;
    if (!v) return;
    const confirmBtn = el("btnRvConfirm");
    const saveOnlyBtn = el("btnSaveOnlyCloseReview");
    const saveCloseBtn = el("btnSaveAndCloseReview");
    if (confirmBtn) confirmBtn.disabled = true;
    if (saveOnlyBtn) saveOnlyBtn.disabled = true;
    if (saveCloseBtn) saveCloseBtn.disabled = true;
    try {
      if (state.recalcPromise) {
        await state.recalcPromise;
      }
      if (
        state.looseness !== state.committedLooseness ||
        Math.abs(state.slowRatio - state.committedSlowRatio) > 1e-6
      ) {
        await commitThresholds(state.looseness, state.slowRatio);
      }
      await api.confirmVideo(v.video_id);
      let startedOk = false;
      let startErr = null;
      try {
        await api.startVideo(v.video_id);
        startedOk = true;
      } catch (err) {
        startErr = err;
      }
      const updated = await api.getVideo(v.video_id);
      state.video = { ...state.video, ...updated };
      state.confirmed = true;
      state.initialSnapshot = {
        strategy: state.strategy,
        looseness: state.looseness,
        slowRatio: state.slowRatio,
        manualOverrides: Array.from(state.manualOverrides),
        confirmed: true,
      };
      onVideoUpdated?.(updated);
      if (startedOk) {
        toast(t("toast.review_started_upscale"));
      } else {
        toast(t("toast.review_confirmed_start_failed", { error: startErr?.message || t("common.unknown_error") }), "error");
      }
      finishClose();
    } catch (err) {
      toast(t("toast.review_op_failed", { error: err.message }), "error");
    } finally {
      if (confirmBtn) confirmBtn.disabled = false;
      if (saveOnlyBtn) saveOnlyBtn.disabled = false;
      if (saveCloseBtn) saveCloseBtn.disabled = false;
    }
  }

  function bindEvents() {
    const saveOnlyBtn = el("btnSaveOnlyCloseReview");
    if (saveOnlyBtn) {
      saveOnlyBtn.addEventListener("click", saveChangesAndClose);
    }

    const saveCloseBtn = el("btnSaveAndCloseReview");
    if (saveCloseBtn) {
      saveCloseBtn.addEventListener("click", confirmAndClose);
    }

    el("btnRvConfirm").addEventListener("click", async () => {
      const v = state.video;
      if (!v) return;
      if (!state.confirmed) {
        await confirmAndClose();
        return;
      }
      const btn = el("btnRvConfirm");
      btn.disabled = true;
      try {
        const updated = await api.unconfirmVideo(v.video_id);
        state.video = { ...state.video, ...updated };
        state.confirmed = false;
        updateTopbarUI();
        onVideoUpdated?.(updated);
        toast(t("toast.review_unconfirmed"));
      } catch (err) {
        toast(t("toast.review_op_failed", { error: err.message }), "error");
      } finally {
        btn.disabled = false;
      }
    });

    // Transport buttons
    el("btnRvPrev").addEventListener("click", () => {
      stopMainPlayback();
      jumpToFrame(state.currentFrame - 1);
    });
    el("btnRvNext").addEventListener("click", () => {
      stopMainPlayback();
      jumpToFrame(state.currentFrame + 1);
    });
    el("btnRvPlayPause").addEventListener("click", toggleMainPlayback);

    const holdRepBtn = el("btnRvHoldRep");
    holdRepBtn.addEventListener("mousedown", () => {
      state.isHoldingRep = true;
      renderMainFrame();
    });
    holdRepBtn.addEventListener("mouseup", () => {
      state.isHoldingRep = false;
      renderMainFrame();
    });
    holdRepBtn.addEventListener("mouseleave", () => {
      if (state.isHoldingRep) {
        state.isHoldingRep = false;
        renderMainFrame();
      }
    });

    // Dual threshold sliders: 60fps pure local recompute on input, commit once on change
    const slider = el("rvLoosenessSlider");
    slider.addEventListener("input", (e) => {
      applyLocalThresholdPreview(Number(e.target.value), state.slowRatio);
    });
    slider.addEventListener("change", (e) => {
      const val = Math.max(0, Math.min(100, Math.round(Number(e.target.value))));
      applyLocalThresholdPreview(val, state.slowRatio);
      commitThresholds(val, state.slowRatio);
    });

    const slowSlider = el("rvSlowRatioSlider");
    if (slowSlider) {
      slowSlider.addEventListener("input", (e) => {
        applyLocalThresholdPreview(state.looseness, Number(e.target.value));
      });
      slowSlider.addEventListener("change", (e) => {
        const r = normalizeSlowRatio(e.target.value);
        applyLocalThresholdPreview(state.looseness, r);
        commitThresholds(state.looseness, r);
      });
    }

    el("rvBtnResetThresholds")?.addEventListener("click", () => {
      applyLocalThresholdPreview(DEFAULT_STRICTNESS, DEFAULT_SLOW_RATIO);
      commitThresholds(DEFAULT_STRICTNESS, DEFAULT_SLOW_RATIO);
    });

    // Tools & undo/redo/reset
    el("rvToolPointer").addEventListener("click", () => setTool("pointer"));
    el("rvToolInfer").addEventListener("click", () => setTool("infer"));
    el("rvToolReuse").addEventListener("click", () => setTool("reuse"));
    el("rvToolErase").addEventListener("click", () => setTool("erase"));
    el("rvBtnUndo").addEventListener("click", undoOverride);
    el("rvBtnRedo").addEventListener("click", redoOverride);
    el("rvBtnResetOverrides").addEventListener("click", resetAllOverrides);

    // Zoom controls
    el("rvBtnZoomIn").addEventListener("click", () => zoomTimeline(0.65, 0.5));
    el("rvBtnZoomOut").addEventListener("click", () => zoomTimeline(1.5, 0.5));
    el("rvBtnZoomReset").addEventListener("click", () => {
      state.viewStart = 0;
      state.viewEnd = state.totalFrames;
      renderTimeline({ forceStatic: true });
    });

    // Strip & curve mouse interaction
    const panel = el("rvTimelinePanel");
    const stripCanvas = el("rvStripCanvas");
    const curveCanvas = el("rvCurveCanvas");
    const wrap = el("rvTimelineWrap");
    const rangeBar = el("rvRangeBar");
    const rangeTrack = el("rvRangeTrack");

    const startScrub = (e) => {
      const wrapRect = getTimelineRect(wrap);
      state.dragWrapRect = wrapRect;
      state.scrubClientX = e.clientX;
      const f = xToFrame(e.clientX - wrapRect.left, wrapRect.width);
      stopMainPlayback();
      state.dragMode = "scrub";
      pool.pausePrefetch();
      jumpToFrame(f, { mode: "scrub" });
      ensureAutoPanRunning();
    };

    stripCanvas.addEventListener("mousedown", (e) => {
      if (!state.open || !state.analysis || e.button !== 0) return;
      if (state.activeTool === "pointer") {
        startScrub(e);
        return;
      }
      const wrapRect = getTimelineRect(wrap);
      state.dragWrapRect = wrapRect;
      const f = xToFrame(e.clientX - wrapRect.left, wrapRect.width);
      state.dragMode = "paint";
      state.dragStartFrame = f;
      state.dragEndFrame = f;
      renderTimeline();
    });

    curveCanvas.addEventListener("mousedown", (e) => {
      if (!state.open || !state.analysis || e.button !== 0) return;
      startScrub(e);
    });

    // Bottom range scrollbar interactions
    if (rangeTrack) {
      rangeTrack.addEventListener("mousedown", (e) => {
        if (!state.open || !state.analysis || e.button !== 0 || state.totalFrames <= 0) return;
        const handleEl = e.target.closest?.("[data-range-handle]");
        if (handleEl) {
          e.preventDefault();
          e.stopPropagation();
          const kind = handleEl.dataset.rangeHandle;
          state.dragMode = kind === "left" ? "range-left" : kind === "right" ? "range-right" : "range-move";
          state.rangeDragStartX = e.clientX;
          state.rangeDragStartViewStart = state.viewStart;
          state.rangeDragStartViewEnd = state.viewEnd;
          updateTimelineCursor();
          syncRangeScrollbar();
          return;
        }
        // Track click: center current viewport span at clicked position
        const rect = rangeTrack.getBoundingClientRect();
        if (rect.width <= 0) return;
        const span = state.viewEnd - state.viewStart;
        if (span >= state.totalFrames) return;
        const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
        const targetCenter = Math.round(ratio * state.totalFrames);
        const newStart = clampViewStart(Math.round(targetCenter - span * 0.5), span, state.totalFrames);
        state.viewStart = newStart;
        state.viewEnd = newStart + span;
        renderTimeline({ forceStatic: true });
      });
    }

    window.addEventListener("mousemove", (e) => {
      if (!state.open || !state.analysis) return;

      if (state.dragMode === "range-move" || state.dragMode === "range-left" || state.dragMode === "range-right") {
        if (!rangeTrack) return;
        const rect = rangeTrack.getBoundingClientRect();
        if (rect.width <= 0) return;
        const total = state.totalFrames;
        const minSpan = Math.min(total, 24);
        const dxFrames = Math.round(((e.clientX - state.rangeDragStartX) / rect.width) * total);

        if (state.dragMode === "range-move") {
          const span = state.rangeDragStartViewEnd - state.rangeDragStartViewStart;
          if (span < total) {
            const newStart = clampViewStart(state.rangeDragStartViewStart + dxFrames, span, total);
            state.viewStart = newStart;
            state.viewEnd = newStart + span;
            renderTimeline({ forceStatic: true });
          }
        } else if (state.dragMode === "range-left") {
          const fixedEnd = Math.min(total, state.rangeDragStartViewEnd);
          const maxLeft = Math.max(0, fixedEnd - minSpan);
          const newStart = Math.max(0, Math.min(maxLeft, state.rangeDragStartViewStart + dxFrames));
          state.viewStart = newStart;
          state.viewEnd = fixedEnd;
          renderTimeline({ forceStatic: true });
        } else {
          const fixedStart = Math.max(0, state.rangeDragStartViewStart);
          const minRight = Math.min(total, fixedStart + minSpan);
          const newEnd = Math.max(minRight, Math.min(total, state.rangeDragStartViewEnd + dxFrames));
          state.viewStart = fixedStart;
          state.viewEnd = newEnd;
          renderTimeline({ forceStatic: true });
        }
        return;
      }

      const wrapRect = state.dragMode && state.dragWrapRect ? state.dragWrapRect : getTimelineRect(wrap);

      if (state.dragMode === "scrub") {
        state.scrubClientX = e.clientX;
        const f = xToFrame(e.clientX - wrapRect.left, wrapRect.width);
        if (f !== state.currentFrame) {
          jumpToFrame(f, { mode: "scrub" });
        }
        ensureAutoPanRunning();
        return;
      }

      if (state.dragMode === "paint") {
        state.dragEndFrame = xToFrame(e.clientX - wrapRect.left, wrapRect.width);
        const a = Math.min(state.dragStartFrame, state.dragEndFrame);
        const b = Math.max(state.dragStartFrame, state.dragEndFrame);
        const actionText =
          state.activeTool === "reuse"
            ? t("review.tool_reuse")
            : state.activeTool === "infer"
            ? t("review.tool_infer")
            : t("review.tool_erase");
        updateTooltip(e.clientX, e.clientY, t("review.paint_tooltip", { a, b, count: b - a + 1, action: actionText }));
        renderTimeline();
        return;
      }

      const inside =
        e.clientY >= wrapRect.top &&
        e.clientY <= wrapRect.bottom &&
        e.clientX >= wrapRect.left &&
        e.clientX <= wrapRect.right;
      if (state.hoverTimeline !== inside) {
        state.hoverTimeline = inside;
        updateTimelineCursor();
      }
      if (inside) {
        const rawF = xToRawFrame(e.clientX - wrapRect.left, wrapRect.width);
        if (rawF >= 0 && rawF < state.totalFrames) {
          state.hoverFrame = rawF;
          el("rvTimelineTooltip").classList.add("hidden");
          renderTimeline();
        } else if (state.hoverFrame !== -1) {
          state.hoverFrame = -1;
          el("rvTimelineTooltip").classList.add("hidden");
          renderTimeline();
        } else {
          el("rvTimelineTooltip").classList.add("hidden");
        }
      } else if (state.hoverFrame !== -1) {
        state.hoverFrame = -1;
        el("rvTimelineTooltip").classList.add("hidden");
        renderTimeline();
      }
    });

    window.addEventListener("mouseup", () => {
      state.dragWrapRect = null;
      if (state.dragMode === "paint") {
        const a = state.dragStartFrame;
        const b = state.dragEndFrame;
        const tool = state.activeTool;
        state.dragMode = null;
        el("rvTimelineTooltip").classList.add("hidden");
        updateTimelineCursor();
        applyBatchOverride(a, b, tool);
        return;
      }
      if (state.dragMode === "scrub") {
        stopAutoPan();
        state.dragMode = null;
        updateTimelineCursor();
        if (state.open && state.analysis) {
          const activeTarget = state.isHoldingRep ? (state.reps[state.currentFrame] ?? 0) : state.currentFrame;
          if (state.mainDisplayedIdx !== activeTarget) {
            if (pool.getCached(activeTarget) || (pool.fgIdx !== activeTarget && pool.pendingFgIdx !== activeTarget)) {
              renderMainFrame({ mode: "jump" });
            }
          }
          if (!state.isHoldingRep) {
            scheduleRepWarmup(state.reps[state.currentFrame] ?? 0);
          }
        }
        return;
      }
      if (
        state.dragMode === "range-move" ||
        state.dragMode === "range-left" ||
        state.dragMode === "range-right"
      ) {
        state.dragMode = null;
        updateTimelineCursor();
        syncRangeScrollbar();
        return;
      }
      state.dragMode = null;
      updateTimelineCursor();
    });

    // Wheel zoom on timeline panel (excluding toolbar & bottom range scrollbar), with boundary anchor snapping
    const wheelTarget = panel || wrap;
    wheelTarget.addEventListener("wheel", (e) => {
      if (!state.open || !state.analysis) return;
      if (e.target.closest?.(".rv-tl-toolbar")) return;
      if (rangeBar && rangeBar.contains(e.target)) return;
      e.preventDefault();
      const rect = getTimelineRect(wrap);
      const rawRatio = (e.clientX - rect.left) / Math.max(1, rect.width);
      let ratio;
      if (e.clientX <= rect.left + 12 || rawRatio <= 0.03) {
        ratio = 0;
      } else if (e.clientX >= rect.right - 12 || rawRatio >= 0.97) {
        ratio = 1;
      } else {
        ratio = Math.max(0, Math.min(1, rawRatio));
      }
      zoomTimeline(e.deltaY < 0 ? 0.78 : 1.28, ratio);
    }, { passive: false });

    // Global keyboard shortcuts (scoped strictly when workbench is open)
    window.addEventListener("keydown", (e) => {
      if (!state.open) return;
      const tag = e.target?.tagName;
      if (tag === "INPUT" && e.target.type !== "range") return;
      if (tag === "TEXTAREA" || tag === "SELECT") return;

      const lower = e.key.toLowerCase();
      if ((e.ctrlKey || e.metaKey) && lower === "z") {
        e.preventDefault();
        if (e.shiftKey) redoOverride();
        else undoOverride();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && lower === "y") {
        e.preventDefault();
        redoOverride();
        return;
      }

      if (e.code === "Space") {
        e.preventDefault();
        toggleMainPlayback();
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        stopMainPlayback();
        jumpToFrame(state.currentFrame - 1);
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        stopMainPlayback();
        jumpToFrame(state.currentFrame + 1);
      } else if (lower === "r") {
        e.preventDefault();
        if (!state.isHoldingRep) {
          state.isHoldingRep = true;
          renderMainFrame();
        }
      } else if (lower === "v") {
        setTool("pointer");
      } else if (lower === "b") {
        setTool("infer");
      } else if (lower === "g") {
        setTool("reuse");
      } else if (lower === "e") {
        setTool("erase");
      }
    });

    window.addEventListener("keyup", (e) => {
      if (!state.open) return;
      if (e.key.toLowerCase() === "r" && state.isHoldingRep) {
        state.isHoldingRep = false;
        renderMainFrame();
      }
    });

    window.addEventListener("blur", () => {
      state.hoverTimeline = false;
      stopAutoPan();
      if (state.dragMode) {
        state.dragMode = null;
        state.dragWrapRect = null;
        syncRangeScrollbar();
      }
      if (state.hoverFrame !== -1) {
        state.hoverFrame = -1;
        el("rvTimelineTooltip")?.classList.add("hidden");
        if (state.open && state.analysis) renderTimeline();
      }
      updateTimelineCursor();
    });

    const releaseOnUnload = () => {
      if (!state.open) return;
      const vid = state.video?.video_id;
      pool.cancelAll();
      if (vid) api.releasePreviewDecoderBeacon(vid);
    };
    window.addEventListener("pagehide", releaseOnUnload);
    window.addEventListener("beforeunload", releaseOnUnload);

    const onThemeChange = () => {
      if (!state.open) return;
      renderTimeline({ forceStatic: true, immediate: true });
    };
    window.addEventListener("framescale:themechange", onThemeChange);

    const onLanguageChange = () => {
      refreshLanguage();
    };
    window.addEventListener("framescale:languagechange", onLanguageChange);

    const onViewportResize = () => {
      if (!state.open) return;
      state.dragWrapRect = null;
      fitMainCanvas();
      renderTimeline({ forceStatic: true, immediate: true });
    };
    window.addEventListener("resize", onViewportResize);

    if (typeof ResizeObserver === "function") {
      const ro = new ResizeObserver(() => {
        if (!state.open) return;
        requestAnimationFrame(onViewportResize);
      });
      const stageEl = el("rvMainStage");
      const wrapEl = el("rvTimelineWrap");
      if (stageEl) ro.observe(stageEl);
      if (wrapEl) ro.observe(wrapEl);
    }
  }

  // =========================================================================
  // 8. PUBLIC LIFECYCLE
  // =========================================================================
  async function openWorkbench(video) {
    if (!video) return false;
    clearTimers();
    state.open = true;
    state.video = { ...video };
    state.analysis = null;
    state.confirmed = Boolean(video.confirmed);
    state.fps = parseFps(video.fps) || 24;
    state.currentFrame = 0;
    state.mainDisplayedIdx = -1;
    state.dragWrapRect = null;
    state.isHoldingRep = false;
    state.undoStack = [];
    state.redoStack = [];
    state.localStats = null;
    invalidateTimelineStatic();
    setTool("pointer");
    pool.reset(video.video_id);
    el("rvRecalcState").classList.add("hidden");

    document.body.classList.add("review-mode");
    el("queueView").classList.add("hidden");
    el("reviewView").classList.add("active");
    updateTopbarUI();

    try {
      const analysis = await api.getAnalysis(video.video_id);
      if (!state.open || state.video?.video_id !== video.video_id) return false;
      state.analysis = analysis;
      state.strategy = "reuse";
      state.looseness = analysis.strictness ?? DEFAULT_STRICTNESS;
      state.committedLooseness = state.looseness;
      state.slowRatio = normalizeSlowRatio(analysis.slow_ratio ?? DEFAULT_SLOW_RATIO);
      state.committedSlowRatio = state.slowRatio;

      state.totalFrames = analysis.reps.length;
      state.viewStart = 0;
      state.viewEnd = state.totalFrames;

      buildDerivedArrays();
      state.initialSnapshot = {
        strategy: state.strategy,
        looseness: state.looseness,
        slowRatio: state.slowRatio,
        manualOverrides: Array.from(state.manualOverrides),
        confirmed: Boolean(state.confirmed),
      };
      updateTopbarUI();
      updateThresholdLabels();
      updateStatsUI();
      fitMainCanvas();
      renderMainFrame();
      renderTimeline({ forceStatic: true, immediate: true });
      return true;
    } catch (err) {
      toast(t("toast.review_load_failed", { error: err.message }), "error");
      closeWorkbench();
      if (isStandaloneWindow) onRequestCloseWindow?.();
      else onBackToQueue?.();
      return false;
    }
  }

  function closeWorkbench() {
    const closingVid = state.video?.video_id || null;
    clearTimers();
    pool.reset(null);
    el("rvFrameLoading")?.classList.add("hidden");
    state.open = false;
    state.hoverTimeline = false;
    state.hoverFrame = -1;
    state.dragMode = null;
    state.dragWrapRect = null;
    updateTimelineCursor();
    state.video = null;
    state.analysis = null;
    state.initialSnapshot = null;
    state.localStats = null;
    el("reviewView").classList.remove("active");
    if (!isStandaloneWindow) {
      el("queueView").classList.remove("hidden");
    }
    document.body.classList.remove("review-mode");
    if (closingVid) {
      api.releasePreviewDecoder(closingVid);
    }
  }

  function syncVideoMeta(video) {
    if (!state.open || !video || state.video?.video_id !== video.video_id) return;
    state.video = { ...state.video, ...video };
    state.confirmed = Boolean(video.confirmed);
    updateTopbarUI();
  }

  function refreshTheme() {
    if (!state.open) return;
    renderTimeline({ forceStatic: true, immediate: true });
  }

  function refreshLanguage() {
    if (!state.open) return;
    updateTopbarUI();
    updateThresholdLabels();
    updateStatsUI();
    updateMainOverlayAndCounter();
    renderCurrentMetricsCard();
    const playBtn = el("btnRvPlayPause");
    if (playBtn) playBtn.textContent = state.isPlaying ? t("review.pause") : t("review.play");
    renderTimeline({ forceStatic: true, immediate: true });
  }

  bindEvents();

  return {
    open: openWorkbench,
    close: closeWorkbench,
    requestClose: requestCancelOrClose,
    syncVideoMeta,
    refreshTheme,
    refreshLanguage,
    isOpen: () => state.open,
    getVideoId: () => state.video?.video_id || null,
  };
}
