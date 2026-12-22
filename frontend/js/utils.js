// Pure helpers matching reuse.py thresholds and formatting rules.

import { t } from "./i18n.js";

export const FALLBACK_THUMB_DATA_URL =
  "data:image/svg+xml;charset=utf-8," +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="56" height="32" viewBox="0 0 56 32">' +
      '<rect width="56" height="32" fill="#0d131b"/>' +
      '<rect x="19" y="9" width="18" height="14" rx="2" fill="none" stroke="#334155" stroke-width="1.5"/>' +
      '<path d="M25.5 13L31.5 16L25.5 19Z" fill="#475569"/>' +
    "</svg>"
  );

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function basename(pathStr) {
  const s = String(pathStr ?? "");
  const parts = s.split(/[\\/]+/);
  return parts[parts.length - 1] || s;
}

export function parseFps(fpsStr) {
  const s = String(fpsStr ?? "");
  if (!s) return 0;
  if (s.includes("/")) {
    const [num, den] = s.split("/").map(Number);
    return den > 0 ? num / den : 0;
  }
  const v = Number(s);
  return Number.isFinite(v) ? v : 0;
}

export function formatFpsDisplay(fpsStr) {
  const v = parseFps(fpsStr);
  if (!v) return "—";
  return Math.abs(v - Math.round(v)) < 0.01 ? String(Math.round(v)) : v.toFixed(2);
}

export function formatDuration(sec) {
  const num = Number(sec);
  if (sec == null || !Number.isFinite(num) || num <= 0) return "—";
  const total = Math.max(0, Math.round(num));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n) => (n < 10 ? `0${n}` : String(n));
  if (h > 0) return `${pad(h)}:${pad(m)}:${pad(s)}`;
  return `${pad(m)}:${pad(s)}`;
}

export function formatEta(sec) {
  if (sec == null || !Number.isFinite(Number(sec)) || Number(sec) < 0) return t("common.estimating");
  const s = Math.max(0, Math.round(Number(sec)));
  if (s < 60) return `${s}s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rs = s % 60;
  if (h > 0) return `${h}h${m < 10 ? "0" : ""}${m}m`;
  return `${m}m${rs < 10 ? "0" : ""}${rs}s`;
}

export function formatBytesMB(bytes) {
  const b = Number(bytes || 0);
  if (!Number.isFinite(b) || b <= 0) return "0.0 MB";
  if (b >= 1024 * 1024 * 1024) return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatRate(val) {
  if (val == null || !Number.isFinite(Number(val)) || Number(val) <= 0) return "—";
  return Number(val).toFixed(1);
}

export function resolveScale(height, scaleMode = "2") {
  if (scaleMode === "2") return 2;
  if (scaleMode === "3") return 3;
  if (scaleMode === "4") return 4;
  if (scaleMode === "auto") return Number(height) < 540 ? 4 : 2;
  return 2;
}

export function normalizeScaleMode(scaleMode) {
  if (scaleMode === "2" || scaleMode === "3" || scaleMode === "4") return scaleMode;
  return "2";
}

export const REALCUGAN_MODELS = new Set(["models-se", "models-pro", "models-nose"]);
let _knownModelsMap = {};

export function setModelCatalog(modelsMap) {
  _knownModelsMap = modelsMap && typeof modelsMap === "object" ? modelsMap : {};
}

function _lookupModelMeta(modelId, meta = null) {
  if (meta && typeof meta === "object") return meta;
  const s = String(modelId ?? "").trim();
  if (s && Object.prototype.hasOwnProperty.call(_knownModelsMap, s)) {
    return _knownModelsMap[s];
  }
  return null;
}

export const BUILTIN_MODEL_LABELS = {
  "models-se": "models-se",
  "models-pro": "models-pro",
  "models-nose": "models-nose",
  "realesr-animevideov3": "animevideov3",
  "realesrgan-plus-anime": "plus-anime",
  "realesrgan-plus": "plus",
  "anime4k-v4-a": "Anime4K A",
  "anime4k-v4-a+a": "Anime4K A+A",
  "anime4k-v4-b": "Anime4K B",
  "anime4k-v4-b+b": "Anime4K B+B",
  "anime4k-v4-c": "Anime4K C",
  "anime4k-v4-c+a": "Anime4K C+A",
  "anime4k-v4.1-gan": "Anime4K v4.1 GAN",
};

export function inferModelEngine(modelId, meta = null) {
  const resolved = _lookupModelMeta(modelId, meta);
  if (resolved && resolved.engine) return String(resolved.engine);
  const s = String(modelId ?? "").trim();
  const low = s.toLowerCase();
  if (REALCUGAN_MODELS.has(s)) return "realcugan";
  if (low.startsWith("libplacebo:") || low.startsWith("anime4k") || low.endsWith(".glsl")) {
    return "libplacebo";
  }
  if (low.startsWith("realesrgan:") || low.startsWith("realesrgan-") || low.startsWith("realesr-")) {
    return "realesrgan";
  }
  return "realcugan";
}

export function engineDisplayName(engine) {
  if (engine === "realesrgan") return "Real-ESRGAN";
  if (engine === "libplacebo") return "libplacebo";
  return "Real-CUGAN";
}

export function modelSupportsNoise(modelId, meta = null) {
  const resolved = _lookupModelMeta(modelId, meta);
  if (resolved && typeof resolved.supports_noise === "boolean") return resolved.supports_noise;
  return inferModelEngine(modelId, resolved) === "realcugan";
}

export function modelShortLabel(name, meta = null) {
  const s = String(name ?? "").trim();
  if (!s) return "models-se";
  const resolved = _lookupModelMeta(s, meta);
  if (resolved && resolved.label) return String(resolved.label);
  if (Object.prototype.hasOwnProperty.call(BUILTIN_MODEL_LABELS, s)) return BUILTIN_MODEL_LABELS[s];
  if (s.startsWith("libplacebo:")) return s.slice("libplacebo:".length);
  if (s.toLowerCase().endsWith(".glsl")) return s.slice(0, -5);
  if (s.startsWith("realesrgan-") && s.length > 11) return s.slice(11);
  if (s.startsWith("realesr-") && s.length > 8) return s.slice(8);
  return s;
}

export function modelLabel(name, meta = null) {
  const s = String(name ?? "").trim();
  if (!s) return "Real-CUGAN";
  const resolved = _lookupModelMeta(s, meta);
  const engine = inferModelEngine(s, resolved);
  const prefix = engineDisplayName(engine);
  const shortName = modelShortLabel(s, resolved);
  return `${prefix} · ${shortName}`;
}

export const SCORE_TO_BLOCK_MAE = 0.03;
export const DEFAULT_STRICTNESS = 30;
export const MIN_SLOW_RATIO = 0.1;
export const MAX_SLOW_RATIO = 1.0;
export const DEFAULT_SLOW_RATIO = 0.5;
export const SLOW_THRESHOLD_RATIO = DEFAULT_SLOW_RATIO;

export function normalizeStrategy(strategy) {
  if (strategy === "off") return "off";
  return "reuse";
}

export function normalizeSlowRatio(ratio) {
  const raw = Number(ratio);
  if (!Number.isFinite(raw)) return DEFAULT_SLOW_RATIO;
  const clamped = Math.max(MIN_SLOW_RATIO, Math.min(MAX_SLOW_RATIO, raw));
  return Math.round(clamped * 100) / 100;
}

export function slowRatioToPercent(ratio) {
  const r = normalizeSlowRatio(ratio);
  return ((r - MIN_SLOW_RATIO) / (MAX_SLOW_RATIO - MIN_SLOW_RATIO)) * 100;
}

export function formatSlowRatio(ratio) {
  const r = normalizeSlowRatio(ratio);
  return Number(r.toFixed(2)).toString();
}

export function blockMaeToScore(blockMae) {
  const val = Number(blockMae);
  if (!Number.isFinite(val) || val <= 0) return 0;
  return val / SCORE_TO_BLOCK_MAE;
}

// Exact match with reuse.py: strictness_to_thresholds()
export function strictnessToThresholds(strategy, strictness, slowRatio = DEFAULT_SLOW_RATIO) {
  const s = Math.max(0, Math.min(100, Math.round(Number(strictness))));
  const r = normalizeSlowRatio(slowRatio);
  if (normalizeStrategy(strategy) === "off") return null;
  const blockMae = Math.round(s * 3) / 100;
  const slowBlockMae = Math.round(blockMae * r * 1e6) / 1e6;
  const score = s;
  const slowScore = s * r;
  return {
    blockMae,
    slowBlockMae,
    slowRatio: r,
    score,
    slowScore,
  };
}

export const DEFAULT_OUTPUT_FORMAT = "mp4";
export const SUPPORTED_OUTPUT_FORMATS = ["mp4", "mkv", "mov", "m4v"];
export const DEFAULT_IMAGE_OUTPUT_FORMAT = "png";
export const SUPPORTED_IMAGE_OUTPUT_FORMATS = ["png", "jpg", "jpeg", "webp"];
export const SUPPORTED_VIDEO_EXTENSIONS = new Set([".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm", ".ts"]);
export const SUPPORTED_IMAGE_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"]);
export const SUPPORTED_MEDIA_EXTENSIONS = new Set([
  ...SUPPORTED_VIDEO_EXTENSIONS,
  ...SUPPORTED_IMAGE_EXTENSIONS,
]);

export function fileExtension(pathStr) {
  const name = basename(pathStr);
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return "";
  return name.slice(dot).toLowerCase();
}

export function isImagePath(pathStr) {
  return SUPPORTED_IMAGE_EXTENSIONS.has(fileExtension(pathStr));
}

export function isImageItem(item) {
  if (!item) return false;
  if (item.media_type === "image") return true;
  if (item.media_type === "video") return false;
  return isImagePath(item.path || item.name || "");
}

export function normalizeOutputFormat(fmt) {
  const s = String(fmt ?? DEFAULT_OUTPUT_FORMAT).trim().toLowerCase().replace(/^\./, "");
  return SUPPORTED_OUTPUT_FORMATS.includes(s) ? s : DEFAULT_OUTPUT_FORMAT;
}

export function normalizeImageOutputFormat(fmt) {
  const s = String(fmt ?? DEFAULT_IMAGE_OUTPUT_FORMAT).trim().toLowerCase().replace(/^\./, "");
  return SUPPORTED_IMAGE_OUTPUT_FORMATS.includes(s) ? s : DEFAULT_IMAGE_OUTPUT_FORMAT;
}

export function buildParamSummary(video) {
  const c = video.config || {};
  const model = c.model || "models-se";
  const hasNoise = modelSupportsNoise(model);
  const modelSummary = hasNoise ? model : modelLabel(model);
  const noiseNum = Number(c.noise ?? -1);
  const noise =
    noiseNum < 0
      ? t("summary.denoise_off")
      : noiseNum === 0
      ? t("summary.denoise_zero")
      : t("summary.denoise_n", { n: noiseNum });
  const scale = resolveScale(video.height || 720, c.scale_mode || "2");
  if (isImageItem(video)) {
    const imgFmt = normalizeImageOutputFormat(c.output_format || DEFAULT_IMAGE_OUTPUT_FORMAT).toUpperCase();
    const parts = [modelSummary];
    if (hasNoise) parts.push(noise);
    parts.push(`${scale}×`, imgFmt);
    return parts.join(" · ");
  }
  const stratName =
    normalizeStrategy(c.strategy) === "off"
      ? t("summary.reuse_off")
      : t("summary.tolerance_pair", {
          s: c.strictness ?? DEFAULT_STRICTNESS,
          k: formatSlowRatio(c.slow_ratio ?? DEFAULT_SLOW_RATIO),
        });
  const fmt = normalizeOutputFormat(c.output_format);
  const enc = c.encoder_codec === "h264_nvenc" ? "NVENC" : "x264";
  const parts = [modelSummary];
  if (hasNoise) parts.push(noise);
  parts.push(`${scale}×`, stratName);
  if (fmt !== DEFAULT_OUTPUT_FORMAT) parts.push(fmt.toUpperCase());
  parts.push(enc);
  if (c.workflow_mode === "direct_3stage") parts.push(t("summary.skip_review"));
  return parts.join(" · ");
}

// PATCH /api/videos/{id}/config 成功后，以本次提交的配置补齐队列条目的嵌套 config。
// 这样即使响应沿用旧的嵌套 config（例如旧版后端/缓存响应），队列摘要仍能立即显示新值。
export function applyVideoConfigPatch(video, patch = {}) {
  const base = video || {};
  const isImg = isImageItem(base);
  const nextConfig = { ...(base.config || {}), ...(patch || {}) };
  if (isImg) {
    nextConfig.strategy = "off";
    nextConfig.workflow_mode = "direct_3stage";
    nextConfig.output_format = normalizeImageOutputFormat(nextConfig.output_format || DEFAULT_IMAGE_OUTPUT_FORMAT);
  } else {
    if (nextConfig.strategy != null) nextConfig.strategy = normalizeStrategy(nextConfig.strategy);
    if (nextConfig.strictness != null) nextConfig.strictness = Number(nextConfig.strictness);
    if (nextConfig.slow_ratio != null) nextConfig.slow_ratio = normalizeSlowRatio(nextConfig.slow_ratio);
    if (nextConfig.output_format != null) nextConfig.output_format = normalizeOutputFormat(nextConfig.output_format);
  }
  return {
    ...base,
    strategy: nextConfig.strategy ?? base.strategy,
    strictness: nextConfig.strictness ?? base.strictness,
    slow_ratio: nextConfig.slow_ratio ?? base.slow_ratio,
    workflow_mode: nextConfig.workflow_mode ?? base.workflow_mode,
    config: nextConfig,
  };
}

export function noiseLabel(n) {
  return String(Number(n));
}

export function encoderPresetList(codec) {
  return codec === "h264_nvenc"
    ? ["p1", "p2", "p3", "p4", "p5", "p6", "p7"]
    : ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"];
}

// 4s sliding window smoother for per-video speed & ETA display
export class RateSmoother {
  constructor(windowMs = 4500) {
    this.windowMs = windowMs;
    this.buckets = new Map(); // videoId -> { key -> Array<[ts, val]> }
  }

  push(videoId, key, val) {
    if (val == null || !Number.isFinite(Number(val)) || Number(val) <= 0) {
      return this.get(videoId, key);
    }
    const now = performance.now();
    if (!this.buckets.has(videoId)) this.buckets.set(videoId, new Map());
    const inner = this.buckets.get(videoId);
    if (!inner.has(key)) inner.set(key, []);
    const arr = inner.get(key);
    arr.push([now, Number(val)]);
    const cutoff = now - this.windowMs;
    while (arr.length > 1 && arr[0][0] < cutoff) arr.shift();
    return this.avg(arr);
  }

  get(videoId, key) {
    const inner = this.buckets.get(videoId);
    if (!inner) return null;
    const arr = inner.get(key);
    if (!arr || !arr.length) return null;
    const cutoff = performance.now() - this.windowMs * 2;
    if (arr[arr.length - 1][0] < cutoff) return null;
    return this.avg(arr);
  }

  avg(arr) {
    if (!arr.length) return null;
    let sum = 0;
    for (const [, v] of arr) sum += v;
    return sum / arr.length;
  }

  clear(videoId) {
    this.buckets.delete(videoId);
  }
}
