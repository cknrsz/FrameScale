import { api, desktopBridge, hasNativeBridge, connectSSE } from "./api.js";
import {
  closeAllCustomSelects,
  hasOpenCustomSelect,
  initCustomSelect,
  syncAllCustomSelects,
  syncCustomSelect,
} from "./select.js";
import {
  DEFAULT_LANGUAGE,
  SUPPORTED_LANGUAGES,
  applyI18n,
  getLanguage,
  initI18n,
  normalizeLanguage,
  setLanguage,
  t,
  tPlural,
} from "./i18n.js";
import {
  DEFAULT_IMAGE_OUTPUT_FORMAT,
  DEFAULT_SLOW_RATIO,
  DEFAULT_STRICTNESS,
  FALLBACK_THUMB_DATA_URL,
  RateSmoother,
  SUPPORTED_IMAGE_EXTENSIONS,
  SUPPORTED_MEDIA_EXTENSIONS,
  SUPPORTED_VIDEO_EXTENSIONS,
  applyVideoConfigPatch,
  basename,
  buildParamSummary,
  encoderPresetList,
  escapeHtml,
  fileExtension,
  formatBytesMB,
  formatDuration,
  formatEta,
  formatFpsDisplay,
  formatRate,
  inferModelEngine,
  isImageItem,
  isImagePath,
  modelLabel,
  modelShortLabel,
  modelSupportsNoise,
  noiseLabel,
  normalizeImageOutputFormat,
  normalizeOutputFormat,
  normalizeScaleMode,
  normalizeSlowRatio,
  normalizeStrategy,
  resolveScale,
  setModelCatalog,
  slowRatioToPercent,
} from "./utils.js";

(() => {
  "use strict";

  const startupMetrics = {
    module_start_ms: Math.round(performance.now() * 10) / 10,
    queue_rendered_ms: null,
    first_raf_ms: null,
    sse_connected_ms: null,
  };
  let uiReadyNotified = false;
  let initialSseConnectedHandled = false;

  const state = {
    config: null,
    systemCheck: null,
    videos: [],
    probingPlaceholders: [], // [{ tempId, name, path }]
    presetModal: {
      mode: "add",
      paths: [],
      editId: null,
      items: [],
      probeSeq: 0,
      sharedPreset: null,
      selectedIndex: null,
    },
    cancelModal: { scope: "single", videoId: null },
    reviewVideoId: null,
    reviewingVideoIds: new Set(),
    errorVideoId: null,
    manualNextAction: "add",
    pausingIds: new Set(),
    // Activity log & settings drawer state
    logsOpen: false,
    settingsOpen: false,
    logs: [],
    logDir: "",
    logLevelFilter: "all", // "all" | "warn_error"
    logVideoFilter: "",
    afterComplete: {
      open: false,
      action: null,
      token: null,
      remaining: 0,
      timer: null,
    },
    update: {
      currentVersion: null,
      checking: false,
      pendingAutoResult: null,
      activeResult: null,
      phase: "idle",
      applying: false,
    },
  };

  const DRAWER_SWITCH_MS = 220;
  const AFTER_COMPLETE_KEYS = {
    none: "afterComplete.action_none",
    exit: "afterComplete.action_exit",
    sleep: "afterComplete.action_sleep",
    shutdown: "afterComplete.action_shutdown",
  };
  function getAfterCompleteLabel(action) {
    const key = AFTER_COMPLETE_KEYS[action];
    return key ? t(key) : String(action || "");
  }
  let drawerSwitchTimer = null;

  const MAX_RENDERED_LOGS = 300;
  const MAX_STORED_LOGS = 600;
  const DRAG_WATCHDOG_MS = 140;
  const FLIP_DURATION_MS = 520;
  const FLIP_EASING = "cubic-bezier(0.22, 1, 0.36, 1)";
  const LANDING_MS = 240;
  const DRAG_THRESHOLD_PX = 4;
  const EDGE_HOTZONE_PX = 72;
  const MAX_SCROLL_SPEED = 18;
  const HYSTERESIS_RATIO = 0.48;
  const SUPPORTED_EXT_LABEL =
    "mp4 / mkv / mov / m4v / avi / webm / ts / png / jpg / jpeg / webp / bmp / tif / tiff";
  let dragWatchdogTimer = null;
  let lastDroppedId = null;
  let lastPreemptedId = null;

  const drag = {
    pending: false,
    active: false,
    landing: false,
    pendingFullRender: false,
    suppressNextClick: false,
    videoId: null,
    videoObj: null,
    startX: 0,
    startY: 0,
    clientX: 0,
    clientY: 0,
    offsetY: 0,
    rowLeft: 0,
    rowWidth: 0,
    rowHeight: 0,
    placeholderEl: null,
    preemptTarget: null, // { id, name, type: "gpu" | "cpu", el }
    rafId: null,
  };

  const urlParams = new URLSearchParams(window.location.search);
  const reviewWindowVideoId =
    urlParams.get("view") === "review" ? urlParams.get("video_id") : null;
  const isStandaloneReviewWindow = Boolean(reviewWindowVideoId);

  const smoother = new RateSmoother(4500);
  let workbench = null;
  let workbenchPromise = null;

  async function ensureWorkbench() {
    if (workbench) return workbench;
    if (!workbenchPromise) {
      workbenchPromise = import("./review.js").then(({ createReviewWorkbench }) => {
        workbench = createReviewWorkbench({
          isStandaloneWindow: isStandaloneReviewWindow,
          onRequestCloseWindow: () => {
            if (hasNativeBridge()) desktopBridge.forceCloseWindow();
            else window.close();
          },
          onBackToQueue: () => {
            state.reviewVideoId = null;
            renderQueue();
            maybeShowPendingUpdateModal();
          },
          onVideoUpdated: (updated) => {
            upsertVideo(updated);
            if (!updateVideoRow(updated)) renderQueue();
          },
          toast: (msg, kind) => toast(msg, kind),
        });
        return workbench;
      });
    }
    return workbenchPromise;
  }

  const THEME_STORAGE_KEY = "theme";
  const LANGUAGE_STORAGE_KEY = "language";
  const THEME_TRANSITION_MS = 460;
  let themeTransitionTimer = null;
  let i18nInitialized = false;

  function normalizeTheme(val) {
    return val === "light" ? "light" : "dark";
  }

  function getCurrentTheme() {
    return normalizeTheme(document.documentElement.dataset.theme);
  }

  function syncDesktopWindowTheme(theme, { animate = false } = {}) {
    desktopBridge.setWindowTheme(theme, animate).catch(() => {});
  }

  function syncDesktopWindowLanguage(lang) {
    desktopBridge.setWindowLanguage(lang).catch(() => {});
  }

  function refreshAllLocalizedUI() {
    applyI18n(document);
    applyTheme(getCurrentTheme(), { persist: false, notifyDesktop: false });
    applyWindowMaximizedUI(document.body.classList.contains("is-maximized"));
    syncSettingsUI();
    if (!isStandaloneReviewWindow) {
      renderQueue();
    }
    if (state.logsOpen) {
      renderActivityLogs();
    }
    if (el("presetModal")?.classList.contains("open")) {
      syncModelControls(el("optModel").value, el("optScale").value, el("optNoise").value);
      syncEncoderPresets(el("optCodec").value, el("optPreset").value);
    }
    syncAllCustomSelects();
    if (el("errorModal")?.classList.contains("open") && state.errorVideoId) {
      const errVideo = state.videos.find((x) => x.video_id === state.errorVideoId);
      if (errVideo) {
        const stageEl = el("errorModalStage");
        const stageText = resolveVideoErrorStage(errVideo);
        if (stageText) {
          stageEl.textContent = stageText;
          stageEl.classList.remove("hidden");
        } else {
          stageEl.textContent = "";
          stageEl.classList.add("hidden");
        }
        el("errorModalReason").textContent = resolveVideoErrorReason(errVideo);
      }
    }
    if (el("presetModal")?.classList.contains("open")) {
      const codec = el("optCodec")?.value || "libx264";
      const presetVal = el("optPreset")?.value || "";
      syncEncoderPresets(codec, presetVal);
      renderPresetVideoCards();
      updatePresetScopeUI();
      if (state.presetModal.mode === "add") {
        const summary = formatAddSelectionSummary(state.presetModal.paths, state.presetModal.meta || {});
        el("presetModalTitle").textContent = summary.title;
        el("presetFilesCount").textContent = summary.label;
        el("btnSavePreset").textContent = t("preset.btn_add_to_queue");
      } else {
        const v = state.videos.find((x) => x.video_id === state.presetModal.editId);
        if (v) {
          el("presetModalTitle").textContent =
            v.status === "completed"
              ? t("preset.title_rerun", { name: v.name })
              : t("preset.title_edit", { name: v.name });
          el("btnSavePreset").textContent =
            v.status === "completed" ? t("preset.btn_save_rerun") : t("preset.btn_save_changes");
          el("presetFilesCount").textContent = isImageItem(v) ? t("preset.current_image") : t("preset.current_video");
        }
      }
    }
    if (state.afterComplete.open && state.afterComplete.action) {
      const labelEl = el("afterCompleteActionLabel");
      if (labelEl) labelEl.textContent = getAfterCompleteLabel(state.afterComplete.action);
    }
    workbench?.refreshLanguage?.();
  }

  async function applyAppLanguage(nextLang, { persistStorage = true, notifyDesktop = true } = {}) {
    const code = normalizeLanguage(nextLang);
    if (!i18nInitialized) {
      await initI18n(code);
      i18nInitialized = true;
    } else {
      await setLanguage(code, { notify: true });
    }
    if (persistStorage) {
      try {
        window.localStorage.setItem(LANGUAGE_STORAGE_KEY, code);
      } catch (_) {}
    }
    if (notifyDesktop) {
      syncDesktopWindowLanguage(code);
    }
    refreshAllLocalizedUI();
    return code;
  }

  window.__setAppLanguage = (lang) => {
    applyAppLanguage(lang, { persistStorage: false, notifyDesktop: false }).catch(() => {});
  };

  function startThemeColorTransition() {
    const root = document.documentElement;
    if (!root) return;
    root.classList.add("theme-transitioning");
    if (themeTransitionTimer) clearTimeout(themeTransitionTimer);
    themeTransitionTimer = setTimeout(() => {
      themeTransitionTimer = null;
      root.classList.remove("theme-transitioning");
    }, THEME_TRANSITION_MS);
  }

  function applyTheme(nextTheme, { persist = true, notifyDesktop = true, animate = false } = {}) {
    const theme = normalizeTheme(nextTheme);
    const prevTheme = getCurrentTheme();
    const prefersReducedMotion =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const shouldAnimate = Boolean(animate && theme !== prevTheme && !prefersReducedMotion);
    if (shouldAnimate) {
      startThemeColorTransition();
    }
    document.documentElement.dataset.theme = theme;
    if (persist) {
      try {
        window.localStorage.setItem(THEME_STORAGE_KEY, theme);
      } catch (_) {}
    }
    const label = theme === "dark" ? t("theme.switch_to_light") : t("theme.switch_to_dark");
    document.querySelectorAll('[data-theme-toggle="true"]').forEach((btn) => {
      btn.setAttribute("data-state", theme);
      btn.setAttribute("aria-pressed", theme === "light" ? "true" : "false");
      btn.setAttribute("aria-label", label);
      btn.setAttribute("title", t("theme.toggle_title"));
    });
    if (notifyDesktop) {
      syncDesktopWindowTheme(theme, { animate: shouldAnimate });
    }
    try {
      window.dispatchEvent(new CustomEvent("framescale:themechange", { detail: { theme } }));
    } catch (_) {}
    workbench?.refreshTheme?.();
    return theme;
  }

  function initThemeController() {
    let initial = getCurrentTheme();
    try {
      const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
      if (saved === "light" || saved === "dark") initial = saved;
    } catch (_) {}
    applyTheme(initial, { persist: false, notifyDesktop: true });

    document.querySelectorAll('[data-theme-toggle="true"]').forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const next = getCurrentTheme() === "dark" ? "light" : "dark";
        applyTheme(next, { persist: true, notifyDesktop: true, animate: true });
      });
    });

    window.addEventListener("storage", (e) => {
      if (e.key === THEME_STORAGE_KEY) {
        applyTheme(normalizeTheme(e.newValue), { persist: false, notifyDesktop: true, animate: true });
      } else if (e.key === LANGUAGE_STORAGE_KEY && e.newValue) {
        applyAppLanguage(e.newValue, { persistStorage: false, notifyDesktop: false }).catch(() => {});
      }
    });

    window.addEventListener("pywebviewready", () => {
      syncDesktopWindowTheme(getCurrentTheme());
      if (i18nInitialized) syncDesktopWindowLanguage(getLanguage());
    });
  }

  // --- DOM refs ---
  const el = (id) => document.getElementById(id);

  // --- Toast ---
  function toast(msg, kind = "info") {
    const stack = el("toastStack");
    const node = document.createElement("div");
    let cls = "toast";
    if (kind === "error") cls += " error";
    else if (kind === "amber") cls += " amber";
    else if (kind === "blue") cls += " blue";
    node.className = cls;
    node.textContent = msg;
    stack.appendChild(node);
    setTimeout(() => {
      node.style.opacity = "0";
      node.style.transition = "opacity 0.25s";
      setTimeout(() => node.remove(), 260);
    }, kind === "error" ? 4200 : 3000);
  }

  // --- Modals ---
  function syncModalOpenState() {
    document.body.classList.toggle("modal-open", Boolean(document.querySelector(".modal-backdrop.open")));
  }
  function openModal(id) {
    el(id).classList.add("open");
    syncModalOpenState();
  }
  function closeModal(id) {
    if (id === "presetModal") closeAllCustomSelects();
    el(id).classList.remove("open");
    syncModalOpenState();
    if (id !== "updateModal") {
      setTimeout(() => maybeShowPendingUpdateModal(), 80);
    }
  }

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });

  // --- Skip banner ---
  function showSkipBanner(skipped) {
    const banner = el("skipBanner");
    const text = el("skipBannerText");
    if (!skipped || !skipped.length) {
      banner.classList.add("hidden");
      return;
    }
    const head = tPlural("queue.skip_banner_head", skipped.length);
    const items = skipped
      .slice(0, 8)
      .map(
        (s) =>
          `<li><strong>${escapeHtml(basename(s.path))}</strong>${escapeHtml(
            t("queue.skip_banner_item", { name: "", reason: s.reason || t("common.unknown_reason") })
          )}</li>`
      )
      .join("");
    const more =
      skipped.length > 8 ? `<li>${escapeHtml(tPlural("queue.skip_banner_more", skipped.length - 8))}</li>` : "";
    text.innerHTML = `${escapeHtml(head)}<ul class="skip-detail-list">${items}${more}</ul>`;
    banner.classList.remove("hidden");
  }
  el("btnCloseSkip").addEventListener("click", () => el("skipBanner").classList.add("hidden"));

  // --- Hardware & model defaults ---
  const ENGINE_GROUP_ORDER = ["realcugan", "realesrgan", "libplacebo"];
  const ENGINE_GROUP_I18N = {
    realcugan: "preset.model_group_realcugan",
    realesrgan: "preset.model_group_realesrgan",
    libplacebo: "preset.model_group_libplacebo",
  };
  let customSelectsInitialized = false;

  function availableModelsMap() {
    const models = state.systemCheck?.models;
    if (models && Object.keys(models).length > 0) return models;
    return {
      "models-se": {
        id: "models-se",
        engine: "realcugan",
        label: "models-se",
        order: 10,
        scales: [2, 3, 4],
        noise_by_scale: { 2: [-1, 0, 1, 2, 3], 3: [-1, 0, 3], 4: [-1, 0, 3] },
        supports_noise: true,
      },
      "models-pro": {
        id: "models-pro",
        engine: "realcugan",
        label: "models-pro",
        order: 20,
        scales: [2, 3],
        noise_by_scale: { 2: [-1, 0, 3], 3: [-1, 0, 3] },
        supports_noise: true,
      },
      "models-nose": {
        id: "models-nose",
        engine: "realcugan",
        label: "models-nose",
        order: 30,
        scales: [2],
        noise_by_scale: { 2: [0] },
        supports_noise: true,
      },
    };
  }

  function availableModelGroups() {
    const modelsMap = availableModelsMap();
    const apiGroups = state.systemCheck?.model_groups;
    const rawGroups = [];
    if (Array.isArray(apiGroups) && apiGroups.length > 0) {
      for (const grp of apiGroups) {
        if (!grp || !Array.isArray(grp.models) || grp.models.length === 0) continue;
        rawGroups.push({
          engine: grp.engine,
          label: t(ENGINE_GROUP_I18N[grp.engine] || grp.label || grp.engine),
          models: grp.models.map((item) => ({
            ...modelsMap[item.id],
            ...item,
            id: item.id,
          })),
        });
      }
      if (rawGroups.length > 0) return rawGroups;
    }
    const buckets = new Map();
    for (const [id, meta] of Object.entries(modelsMap)) {
      const engine = inferModelEngine(id, meta);
      if (!buckets.has(engine)) buckets.set(engine, []);
      buckets.get(engine).push({ id, ...meta, engine });
    }
    const sortedEngines = Array.from(buckets.keys()).sort((a, b) => {
      const ia = ENGINE_GROUP_ORDER.indexOf(a);
      const ib = ENGINE_GROUP_ORDER.indexOf(b);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    });
    for (const engine of sortedEngines) {
      const list = buckets.get(engine).sort((a, b) => {
        const oa = Number(a.order ?? 999);
        const ob = Number(b.order ?? 999);
        if (oa !== ob) return oa - ob;
        return String(a.id).localeCompare(String(b.id));
      });
      if (list.length > 0) {
        rawGroups.push({
          engine,
          label: t(ENGINE_GROUP_I18N[engine] || engine),
          models: list,
        });
      }
    }
    return rawGroups;
  }

  function modelOptionTag(meta) {
    if (!meta) return "";
    if (meta.hint_key) return t(meta.hint_key);
    const scales = Array.isArray(meta.scales) ? meta.scales : [];
    if (scales.length === 1 && Number(scales[0]) === 4) {
      return t("preset.model_tag_4x_only");
    }
    return "";
  }

  function updateModelPickerTrigger() {
    const modelSel = el("optModel");
    if (modelSel) syncCustomSelect(modelSel);
  }

  function initAllCustomSelects() {
    if (customSelectsInitialized) return;
    customSelectsInitialized = true;

    initCustomSelect(el("optModel"), {
      wrapperEl: el("modelPicker"),
      triggerEl: el("optModelTrigger"),
      valueEl: el("optModelValue"),
      minMenuWidth: 256,
      menuExtraWidth: 48,
      formatTrigger: (value) => {
        const modelsMap = availableModelsMap();
        const meta = modelsMap[value] || null;
        const fullLabel = modelLabel(value, meta);
        return { label: fullLabel, title: fullLabel };
      },
      formatOption: (item) => {
        const modelsMap = availableModelsMap();
        const meta = modelsMap[item.value] || null;
        return {
          label: modelShortLabel(item.value, meta),
          tag: modelOptionTag(meta),
          title: modelLabel(item.value, meta),
        };
      },
    });

    initCustomSelect(el("optScale"));
    initCustomSelect(el("optNoise"));
    initCustomSelect(el("optFormat"));
    initCustomSelect(el("optCodec"));
    initCustomSelect(el("optPreset"));
    initCustomSelect(el("logVideoFilter"), { minMenuWidth: 196 });
    initCustomSelect(el("settingDevice"));
    initCustomSelect(el("settingAfterComplete"));
    initCustomSelect(el("settingLanguage"));
  }

  function getDefaultPreset() {
    const cfg = state.config || {};
    const sys = state.systemCheck;
    const nvencProbe = sys?.encoders?.h264_nvenc?.available;
    const nvencAvail = Boolean(nvencProbe);
    const useNvencFallback = sys && !sys.config_exists && nvencAvail;

    let codec = useNvencFallback ? "h264_nvenc" : cfg.encoder_codec || (nvencAvail ? "h264_nvenc" : "libx264");
    if (nvencProbe === false && codec === "h264_nvenc") {
      codec = "libx264";
    }
    const preset = codec === "h264_nvenc" ? cfg.nvenc_preset || "p7" : cfg.x264_preset || "slow";
    const modelsMap = availableModelsMap();
    const preferredModel = cfg.model || "models-se";
    const model = modelsMap[preferredModel] ? preferredModel : Object.keys(modelsMap)[0] || "models-se";

    return {
      model,
      noise: Number(cfg.noise ?? -1),
      scale_mode: normalizeScaleMode(cfg.scale_mode),
      strategy: normalizeStrategy(cfg.strategy || "reuse"),
      strictness: Number(cfg.strictness ?? DEFAULT_STRICTNESS),
      slow_ratio: normalizeSlowRatio(cfg.slow_ratio ?? DEFAULT_SLOW_RATIO),
      workflow_mode: cfg.workflow_mode || "two_stage",
      output_format: normalizeOutputFormat(cfg.output_format),
      encoder_codec: codec,
      nvenc_cq: Number(cfg.nvenc_cq ?? 20),
      crf: Number(cfg.crf ?? 18),
      preset,
    };
  }

  function syncModelControls(selectedModel, selectedScale, selectedNoise) {
    const modelsMap = availableModelsMap();
    const groups = availableModelGroups();
    const modelSel = el("optModel");
    const scaleSel = el("optScale");
    const noiseSel = el("optNoise");

    const modelNames = groups.flatMap((g) => g.models.map((m) => m.id));
    modelSel.innerHTML = groups
      .map(
        (g) =>
          `<optgroup label="${escapeHtml(g.label)}">${g.models
            .map((m) => {
              const shortName = modelShortLabel(m.id, m);
              const tag = modelOptionTag(m);
              const text = tag ? `${shortName} (${tag})` : shortName;
              return `<option value="${escapeHtml(m.id)}">${escapeHtml(text)}</option>`;
            })
            .join("")}</optgroup>`
      )
      .join("");
    const activeModel = modelsMap[selectedModel] ? selectedModel : modelNames[0] || "models-se";
    modelSel.value = activeModel;
    updateModelPickerTrigger();

    const info = modelsMap[activeModel] || {
      scales: [2, 4],
      noise_by_scale: { 2: [-1, 0, 1, 2, 3], 4: [-1, 0, 3] },
      supports_noise: true,
    };
    const scales = Array.isArray(info.scales) && info.scales.length ? info.scales : [2];

    scaleSel.innerHTML = scales.map((s) => `<option value="${s}">×${s}</option>`).join("");

    const preferredScale = normalizeScaleMode(selectedScale);
    const activeScale = scales.includes(Number(preferredScale))
      ? preferredScale
      : scales.includes(2)
      ? "2"
      : String(scales[0] || 2);
    scaleSel.value = activeScale;

    const hasNoise = modelSupportsNoise(activeModel, info);
    if (!hasNoise) {
      noiseSel.innerHTML = `<option value="0">—</option>`;
      noiseSel.value = "0";
      noiseSel.disabled = true;
      noiseSel.title = t("preset.noise_na");
    } else {
      const noises = info.noise_by_scale?.[String(activeScale)] || [0];
      noiseSel.disabled = false;
      noiseSel.title = "";
      noiseSel.innerHTML = noises.map((n) => `<option value="${n}">${escapeHtml(noiseLabel(n))}</option>`).join("");
      const activeNoise = noises.includes(Number(selectedNoise)) ? Number(selectedNoise) : noises[0] ?? 0;
      noiseSel.value = String(activeNoise);
    }
    syncCustomSelect(scaleSel);
    syncCustomSelect(noiseSel);
  }

  function syncEncoderPresets(codec, selectedPreset) {
    const sel = el("optPreset");
    const codecSel = el("optCodec");
    const qLabel = el("optQualityLabel");
    const qInput = el("optQuality");
    const warnEl = el("codecWarnHint");
    const presets = encoderPresetList(codec);
    const nvencProbe = state.systemCheck?.encoders?.h264_nvenc?.available;

    if (codecSel) {
      const nvOpt = Array.from(codecSel.options).find((o) => o.value === "h264_nvenc");
      if (nvOpt) {
        nvOpt.disabled = nvencProbe === false;
        nvOpt.textContent =
          nvencProbe === false ? t("preset.encoder_nvenc_unavailable") : t("preset.encoder_nvenc");
      }
      const cpuOpt = Array.from(codecSel.options).find((o) => o.value === "libx264");
      if (cpuOpt) {
        cpuOpt.textContent = t("preset.encoder_cpu");
      }
    }

    sel.innerHTML = presets.map((p) => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join("");
    const fallback = codec === "h264_nvenc" ? state.config?.nvenc_preset || "p7" : state.config?.x264_preset || "slow";
    sel.value = presets.includes(selectedPreset) ? selectedPreset : fallback;
    qLabel.textContent = codec === "h264_nvenc" ? t("preset.quality_cq") : t("preset.quality_crf");
    qInput.min = codec === "h264_nvenc" ? "1" : "0";
    if (codecSel) syncCustomSelect(codecSel);
    syncCustomSelect(sel);

    const avail = state.systemCheck?.encoders?.[codec]?.available;
    if (nvencProbe === false) {
      warnEl.classList.remove("warn", "hidden");
      warnEl.classList.add("info");
      warnEl.textContent = t("preset.nvenc_fallback_hint");
    } else if (avail === false) {
      warnEl.classList.remove("info", "hidden");
      warnEl.classList.add("warn");
      warnEl.textContent = t("preset.codec_unsupported_hint", { codec });
    } else {
      warnEl.classList.add("hidden");
    }
  }

  function updateSliderPreview() {
    const activeSeg = document.querySelector("#strategyGroup .seg-btn.active");
    const strategy = normalizeStrategy(activeSeg ? activeSeg.dataset.val : "reuse");
    const sSlider = el("optStrictness");
    const kSlider = el("optSlowRatio");
    const val = Math.max(0, Math.min(100, Math.round(Number(sSlider.value))));
    const ratio = normalizeSlowRatio(kSlider.value);
    const panel = el("sliderPanel");
    const valEl = el("strictnessVal");
    const ratioValEl = el("slowRatioVal");
    const resetBtn = el("btnResetPresetThresholds");
    const skipBox = el("optSkipReview");
    const skipRow = el("skipReviewRow");

    sSlider.style.setProperty("--pct", `${val}%`);
    kSlider.style.setProperty("--pct", `${slowRatioToPercent(ratio).toFixed(2)}%`);
    valEl.textContent = String(val);
    ratioValEl.textContent = ratio.toFixed(2);
    if (resetBtn) {
      const isDefault = val === DEFAULT_STRICTNESS && Math.abs(ratio - DEFAULT_SLOW_RATIO) < 1e-6;
      resetBtn.classList.toggle("hidden", isDefault || strategy === "off");
    }

    if (strategy === "off") {
      panel.classList.add("disabled");
      skipBox.checked = true;
      skipBox.disabled = true;
      skipRow.classList.add("disabled");
      return;
    }

    panel.classList.remove("disabled");
    skipBox.disabled = false;
    skipRow.classList.remove("disabled");
  }

  // --- Drop helpers ---
  function formatAddSelectionSummary(paths, meta = {}) {
    const videoCount = Number.isInteger(meta.videoCount) ? meta.videoCount : null;
    const imageCount = Number.isInteger(meta.imageCount) ? meta.imageCount : null;
    const folderCount = Number.isInteger(meta.folderCount) ? meta.folderCount : null;
    const folderVideoCount = Number.isInteger(meta.folderVideoCount) ? meta.folderVideoCount : null;

    const effImgCount =
      imageCount !== null
        ? imageCount
        : videoCount !== null && folderCount === 0
        ? 0
        : (paths || []).filter((p) => isImagePath(p)).length;
    const effVidCount =
      videoCount !== null
        ? videoCount
        : folderCount === 0
        ? Math.max(0, paths.length - effImgCount)
        : 0;

    if (folderCount === 0 && effImgCount > 0 && effVidCount === 0) {
      return {
        title: tPlural("preset.title_add_images", effImgCount),
        label: tPlural("preset.label_add_images", effImgCount),
      };
    }

    if (folderCount === 0 && effImgCount > 0 && effVidCount > 0) {
      const videos = tPlural("units.videos", effVidCount);
      const images = tPlural("units.images", effImgCount);
      return {
        title: t("preset.title_add_mixed", { videos, images }),
        label: t("preset.label_add_mixed", { videos, images }),
      };
    }

    if (videoCount !== null && folderCount !== null) {
      if (folderCount === 0) {
        return {
          title: tPlural("preset.title_add_videos", paths.length),
          label: tPlural("preset.label_add_videos", paths.length),
        };
      }
      if (videoCount === 0 && effImgCount === 0) {
        const folders = tPlural("units.folders", folderCount);
        if (folderVideoCount !== null) {
          const files = tPlural("units.files", folderVideoCount);
          return {
            title: t("preset.title_add_folders_matched", { folders, files }),
            label: t("preset.label_add_folders_matched", { folders, files }),
          };
        }
        return {
          title: t("preset.title_add_folders_scan", { folders }),
          label: t("preset.label_add_folders_scan", { folders }),
        };
      }
      const parts = [];
      if (effVidCount > 0) parts.push(tPlural("units.videos", effVidCount));
      if (effImgCount > 0) parts.push(tPlural("units.images", effImgCount));
      if (folderCount > 0) parts.push(tPlural("units.folders", folderCount));
      const partsText = parts.join(t("common.list_sep"));
      const totalSuffix =
        folderVideoCount !== null
          ? tPlural("preset.combo_total_suffix", effVidCount + effImgCount + folderVideoCount)
          : "";
      return {
        title: t("preset.title_add_combo", { parts: partsText, totalSuffix }),
        label: t("preset.label_add_combo", { parts: partsText }),
      };
    }

    return {
      title: tPlural("preset.title_add_paths", paths.length),
      label: tPlural("preset.label_add_paths", paths.length),
    };
  }

  function formatIgnoredSummary(ignored) {
    const names = ignored.slice(0, 3).map((item) => item?.name || basename(item?.path || ""));
    const shown = names.filter(Boolean).join(t("common.list_sep"));
    const suffix = ignored.length > 3 ? t("drop.ignored_suffix", { count: ignored.length }) : "";
    if (ignored.length === 1 && ignored[0]?.reason) {
      return t("drop.ignored_single", {
        name: shown,
        reason: ignored[0].reason,
        exts: SUPPORTED_EXT_LABEL,
      });
    }
    return tPlural("drop.ignored_multi", ignored.length, {
      names: shown,
      suffix,
      exts: SUPPORTED_EXT_LABEL,
    });
  }

  // --- Preset modal ---
  let presetProbeSeq = 0;

  function isImagePresetItem(item) {
    if (!item || item.is_dir) return false;
    return isImageItem(item);
  }

  function isPresetSelectionAllImages() {
    const items = state.presetModal.items || [];
    if (!items.length) return false;
    if (state.presetModal.mode === "edit") {
      const v = state.videos.find((x) => x.video_id === state.presetModal.editId);
      return isImageItem(v || items[0]);
    }
    return items.every((item) => isImagePresetItem(item));
  }

  function isCurrentPresetFormImageOnly() {
    if (state.presetModal.mode === "edit") {
      return isPresetSelectionAllImages();
    }
    const items = state.presetModal.items || [];
    if (!items.length) return false;
    const idx = state.presetModal.selectedIndex;
    if (isMultiPresetMode() && idx != null && items[idx]) {
      return isImagePresetItem(items[idx]);
    }
    return items.every((item) => isImagePresetItem(item));
  }

  function updatePresetFormVisibility() {
    const imageOnly = isCurrentPresetFormImageOnly();
    el("strategyField")?.classList.toggle("hidden", imageOnly);
    el("sliderPanel")?.classList.toggle("hidden", imageOnly);
    el("advBox")?.classList.toggle("hidden", imageOnly);
    el("presetModal")?.classList.toggle("is-image-only", imageOnly);
  }

  function isMultiPresetMode() {
    return state.presetModal.mode === "add" && (state.presetModal.items || []).length > 1;
  }

  function clonePreset(p) {
    return p ? { ...p } : getDefaultPreset();
  }

  function effectivePresetForItem(item) {
    if (item && item.customPreset) return item.customPreset;
    return state.presetModal.sharedPreset || getDefaultPreset();
  }

  function presetsEqual(a, b, { imageOnly = false } = {}) {
    if (!a || !b) return false;
    const keys = imageOnly
      ? ["model", "noise", "scale_mode"]
      : [
          "model",
          "noise",
          "scale_mode",
          "strategy",
          "strictness",
          "slow_ratio",
          "workflow_mode",
          "output_format",
          "encoder_codec",
          "nvenc_cq",
          "crf",
          "preset",
        ];
    for (const k of keys) {
      if (k === "noise" && (!modelSupportsNoise(a.model) || !modelSupportsNoise(b.model))) {
        continue;
      }
      if (k === "slow_ratio") {
        if (Math.abs(normalizeSlowRatio(a[k]) - normalizeSlowRatio(b[k])) > 1e-6) return false;
      } else if (k === "noise" || k === "strictness" || k === "nvenc_cq" || k === "crf") {
        if (Number(a[k]) !== Number(b[k])) return false;
      } else {
        if (String(a[k] ?? "") !== String(b[k] ?? "")) return false;
      }
    }
    return true;
  }

  function readPresetFromForm(basePreset = null) {
    const base = basePreset || getDefaultPreset();
    const activeSeg = document.querySelector("#strategyGroup .seg-btn.active");
    const strategy = normalizeStrategy(activeSeg ? activeSeg.dataset.val : "reuse");
    const codec = el("optCodec").value;
    const rawQText = el("optQuality").value.trim();
    const qRaw = rawQText === "" ? NaN : Number(rawQText);
    const minQ = codec === "h264_nvenc" ? 1 : 0;
    const fallbackQ = codec === "h264_nvenc" ? Number(base.nvenc_cq ?? 20) : Number(base.crf ?? 18);
    const qVal = Math.max(minQ, Math.min(51, Number.isFinite(qRaw) ? Math.round(qRaw) : fallbackQ));
    const presetVal = el("optPreset").value;
    const workflowMode = strategy === "off" || el("optSkipReview").checked ? "direct_3stage" : "two_stage";

    const selectedModel = el("optModel").value;
    const selectedNoise = modelSupportsNoise(selectedModel)
      ? Number(el("optNoise").value)
      : Number(base.noise ?? state.config?.noise ?? -1);

    return {
      model: selectedModel,
      noise: selectedNoise,
      scale_mode: el("optScale").value,
      strategy,
      strictness: Math.max(0, Math.min(100, Math.round(Number(el("optStrictness").value)))),
      slow_ratio: normalizeSlowRatio(el("optSlowRatio").value),
      workflow_mode: workflowMode,
      output_format: normalizeOutputFormat(el("optFormat").value),
      encoder_codec: codec,
      nvenc_cq: codec === "h264_nvenc" ? qVal : Number(base.nvenc_cq ?? state.config?.nvenc_cq ?? 20),
      crf: codec === "libx264" ? qVal : Number(base.crf ?? state.config?.crf ?? 18),
      preset: presetVal,
    };
  }

  function applyPresetToForm(cfg) {
    syncModelControls(cfg.model, cfg.scale_mode, cfg.noise);
    document.querySelectorAll("#strategyGroup .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.val === cfg.strategy);
    });
    el("optStrictness").value = String(cfg.strictness ?? DEFAULT_STRICTNESS);
    el("optSlowRatio").value = String(normalizeSlowRatio(cfg.slow_ratio ?? DEFAULT_SLOW_RATIO));
    el("optSkipReview").checked = cfg.workflow_mode === "direct_3stage";
    el("optFormat").value = normalizeOutputFormat(cfg.output_format);
    syncCustomSelect(el("optFormat"));
    el("optCodec").value = cfg.encoder_codec;
    syncEncoderPresets(cfg.encoder_codec, cfg.preset);
    el("optQuality").value = String(cfg.encoder_codec === "h264_nvenc" ? cfg.nvenc_cq : cfg.crf);
    updateSliderPreview();
  }

  function formatCustomPresetDiff(custom, shared, { imageOnly = false } = {}) {
    if (!custom || !shared) return "";
    const parts = [];
    const customHasNoise = modelSupportsNoise(custom.model);
    const sharedHasNoise = modelSupportsNoise(shared.model);
    if (custom.model !== shared.model) {
      parts.push(customHasNoise ? custom.model : modelLabel(custom.model));
    }
    if (custom.scale_mode !== shared.scale_mode) parts.push(`×${custom.scale_mode}`);
    if (customHasNoise && sharedHasNoise && Number(custom.noise) !== Number(shared.noise)) {
      const n = Number(custom.noise);
      parts.push(
        n < 0
          ? t("summary.denoise_off")
          : n === 0
          ? t("summary.denoise_zero")
          : t("summary.denoise_n", { n })
      );
    }
    if (imageOnly) return parts.join(" · ");
    if (custom.strategy !== shared.strategy) {
      parts.push(custom.strategy === "off" ? t("summary.reuse_off") : t("summary.reuse_on"));
    }
    if (custom.strategy !== "off") {
      if (Number(custom.strictness) !== Number(shared.strictness)) {
        parts.push(t("summary.tolerance_val", { s: custom.strictness }));
      }
      if (Math.abs(normalizeSlowRatio(custom.slow_ratio) - normalizeSlowRatio(shared.slow_ratio)) > 1e-6) {
        parts.push(t("summary.factor_val", { k: custom.slow_ratio.toFixed(2) }));
      }
      if (custom.workflow_mode !== shared.workflow_mode) {
        parts.push(custom.workflow_mode === "direct_3stage" ? t("summary.skip_review") : t("summary.need_review"));
      }
    }
    if (normalizeOutputFormat(custom.output_format) !== normalizeOutputFormat(shared.output_format)) {
      parts.push(normalizeOutputFormat(custom.output_format).toUpperCase());
    }
    if (custom.encoder_codec !== shared.encoder_codec) {
      parts.push(custom.encoder_codec === "h264_nvenc" ? "NVENC" : "x264");
    }
    if (custom.encoder_codec === "h264_nvenc" && Number(custom.nvenc_cq) !== Number(shared.nvenc_cq)) {
      parts.push(`CQ${custom.nvenc_cq}`);
    } else if (custom.encoder_codec === "libx264" && Number(custom.crf) !== Number(shared.crf)) {
      parts.push(`CRF${custom.crf}`);
    }
    if (custom.preset !== shared.preset) parts.push(custom.preset);
    return parts.join(" · ");
  }

  function updatePresetScopeUI() {
    const multi = isMultiPresetMode();
    const hint = el("presetFilesHint");
    const scopeBar = el("presetEditScopeBar");
    const scopeName = el("presetEditScopeName");
    const resetBtn = el("btnResetVideoPreset");
    const footerNote = document.querySelector("#presetModal .modal-footer-note");

    if (hint) {
      hint.classList.toggle("hidden", !multi);
    }

    const idx = state.presetModal.selectedIndex;
    const activeItem = multi && idx != null ? state.presetModal.items[idx] : null;
    const allImages = isPresetSelectionAllImages();
    const currentImageOnly = isCurrentPresetFormImageOnly();
    updatePresetFormVisibility();
    if (hint) {
      hint.textContent = allImages ? t("preset.files_hint_images") : t("preset.files_hint_files");
    }
    if (scopeBar && activeItem) {
      scopeBar.classList.remove("hidden");
      if (scopeName) {
        const displayName = activeItem.name || basename(activeItem.path || "");
        scopeName.textContent = displayName;
        scopeName.title = activeItem.path || displayName;
      }
      if (resetBtn) resetBtn.classList.toggle("hidden", !activeItem.customPreset);
      if (footerNote) {
        footerNote.textContent = currentImageOnly
          ? t("preset.footer_note_single_img")
          : t("preset.footer_note_single_vid");
      }
    } else {
      if (scopeBar) scopeBar.classList.add("hidden");
      if (footerNote) {
        if (allImages) {
          footerNote.textContent = multi
            ? t("preset.footer_note_all_img_multi")
            : t("preset.footer_note_all_img_single");
        } else {
          footerNote.textContent = multi
            ? t("preset.footer_note_multi")
            : t("preset.footer_note_default");
        }
      }
    }
  }

  function commitCurrentFormToPreset() {
    if (state.presetModal.mode !== "add") return;
    const idx = state.presetModal.selectedIndex;
    const shared = state.presetModal.sharedPreset || getDefaultPreset();
    if (isMultiPresetMode() && idx != null && state.presetModal.items[idx]) {
      const item = state.presetModal.items[idx];
      const itemIsImg = isImagePresetItem(item);
      const next = readPresetFromForm(item.customPreset || shared);
      item.customPreset = presetsEqual(next, shared, { imageOnly: itemIsImg }) ? null : next;
    } else if (isPresetSelectionAllImages()) {
      const nextModel = el("optModel").value;
      const nextScale = el("optScale").value;
      const nextNoise = modelSupportsNoise(nextModel)
        ? Number(el("optNoise").value)
        : Number(shared.noise ?? state.config?.noise ?? -1);
      state.presetModal.sharedPreset = {
        ...shared,
        model: nextModel,
        scale_mode: nextScale,
        noise: nextNoise,
      };
    } else {
      state.presetModal.sharedPreset = readPresetFromForm(shared);
    }
    updatePresetScopeUI();
  }

  function selectPresetVideoCard(index) {
    if (!isMultiPresetMode()) return;
    const items = state.presetModal.items || [];
    if (!Number.isInteger(index) || index < 0 || index >= items.length) return;
    if (state.presetModal.selectedIndex === index) {
      state.presetModal.selectedIndex = null;
      applyPresetToForm(state.presetModal.sharedPreset || getDefaultPreset());
    } else {
      state.presetModal.selectedIndex = index;
      applyPresetToForm(effectivePresetForItem(items[index]));
    }
    renderPresetVideoCards();
    updatePresetScopeUI();
  }

  function renderPresetVideoCards() {
    const chips = el("presetFileChips");
    if (!chips) return;
    const items = state.presetModal.items || [];
    const multi = isMultiPresetMode();
    const selectedIdx = multi ? state.presetModal.selectedIndex : null;
    const shared = state.presetModal.sharedPreset || getDefaultPreset();
    const fallbackScaleMode = el("optScale")?.value || "2";

    chips.innerHTML = items
      .map((item, idx) => {
        const displayName = item.name || basename(item.path || "");
        const titleAttr = escapeHtml(item.path || displayName);
        const effPreset = multi ? effectivePresetForItem(item) : null;
        const scaleMode = effPreset ? effPreset.scale_mode || "2" : fallbackScaleMode;
        const isAutoScale = scaleMode === "auto";
        const isSelected = multi && selectedIdx === idx;
        const isCustom = multi && Boolean(item.customPreset);
        const isImg = isImagePresetItem(item);
        let pillsHtml = "";

        if (item.status === "loading") {
          pillsHtml = `<span class="preset-pill preset-pill-loading">${escapeHtml(t("common.loading"))}</span>`;
        } else if (item.is_dir) {
          pillsHtml = `<span class="preset-pill">${escapeHtml(t("preset.pill_folder"))}</span>`;
        } else if (item.status === "error") {
          const errTitle = item.error ? ` title="${escapeHtml(item.error)}"` : "";
          if (isImg) {
            pillsHtml = `<span class="preset-pill preset-pill-error"${errTitle}>${escapeHtml(t("preset.pill_resolution"))} <span class="preset-pill-val">—</span></span>`;
          } else {
            pillsHtml =
              `<span class="preset-pill preset-pill-error"${errTitle}>${escapeHtml(t("preset.pill_duration"))} <span class="preset-pill-val">${escapeHtml(t("common.unknown"))}</span></span>` +
              `<span class="preset-pill preset-pill-error"${errTitle}>${escapeHtml(t("preset.pill_fps"))} <span class="preset-pill-val">${escapeHtml(t("common.unknown"))}</span></span>` +
              `<span class="preset-pill preset-pill-error"${errTitle}>${escapeHtml(t("preset.pill_resolution"))} <span class="preset-pill-val">—</span></span>`;
          }
        } else {
          const w = Number(item.width);
          const h = Number(item.height);
          const hasRes = Number.isFinite(w) && w > 0 && Number.isFinite(h) && h > 0;
          let resPill = `<span class="preset-pill">${escapeHtml(t("preset.pill_resolution"))} <span class="preset-pill-val">—</span></span>`;
          if (hasRes) {
            const scale = resolveScale(h, scaleMode);
            const outW = w * scale;
            const outH = h * scale;
            const scaleTag = isAutoScale ? `<span class="preset-pill-scale-tag">×${scale}</span>` : "";
            resPill =
              `<span class="preset-pill preset-pill-res">` +
              `${w}×${h}<span class="preset-pill-arrow">→</span>` +
              `<strong class="preset-pill-target">${outW}×${outH}</strong>${scaleTag}` +
              `</span>`;
          }
          if (isImg) {
            pillsHtml = resPill;
          } else {
            const durText = formatDuration(item.duration);
            const fpsNum = formatFpsDisplay(item.fps);
            const fpsText = fpsNum === "—" ? "—" : `${fpsNum} fps`;
            pillsHtml =
              `<span class="preset-pill">${escapeHtml(t("preset.pill_duration"))} <span class="preset-pill-val">${escapeHtml(durText)}</span></span>` +
              `<span class="preset-pill">${escapeHtml(t("preset.pill_fps"))} <span class="preset-pill-val">${escapeHtml(fpsText)}</span></span>` +
              resPill;
          }
        }

        if (isCustom) {
          const diff = formatCustomPresetDiff(item.customPreset, shared, { imageOnly: isImg });
          if (diff) {
            pillsHtml += `<span class="preset-pill preset-pill-custom" title="${escapeHtml(diff)}">${escapeHtml(diff)}</span>`;
          }
        }

        const cls = ["preset-video-card"];
        if (multi) cls.push("is-selectable");
        if (isCustom) cls.push("is-custom");
        if (isSelected) cls.push("is-selected");
        const interactiveAttrs = multi
          ? ` role="button" tabindex="0" aria-pressed="${isSelected ? "true" : "false"}" data-preset-idx="${idx}"`
          : "";
        const badgeHtml = isCustom
          ? `<span class="preset-video-badge preset-video-badge-custom">${escapeHtml(t("preset.badge_custom"))}</span>`
          : "";

        return (
          `<div class="${cls.join(" ")}"${interactiveAttrs}>` +
          `<div class="preset-video-head">` +
          `<div class="preset-video-name" title="${titleAttr}">${escapeHtml(displayName)}</div>` +
          badgeHtml +
          `</div>` +
          `<div class="preset-video-pills tabular">${pillsHtml}</div>` +
          `</div>`
        );
      })
      .join("");
  }

  function startPresetProbe(paths, seq) {
    if (!paths.length || typeof api.probeVideos !== "function") return;
    api
      .probeVideos(paths)
      .then((res) => {
        if (state.presetModal.probeSeq !== seq || state.presetModal.mode !== "add") return;
        const returned = Array.isArray(res?.items) ? res.items : [];
        const byPath = new Map();
        for (const r of returned) {
          if (r && r.path != null) byPath.set(r.path, r);
        }
        state.presetModal.items = state.presetModal.items.map((item, idx) => {
          const info = byPath.get(item.path) || returned[idx];
          if (!info) {
            return { ...item, status: "error", error: t("common.cannot_read_file_info") };
          }
          if (info.is_dir) {
            return { ...item, name: info.name || item.name, is_dir: true, status: "ok" };
          }
          if (!info.ok) {
            return {
              ...item,
              name: info.name || item.name,
              status: "error",
              error: info.error || t("common.read_failed"),
            };
          }
          return {
            ...item,
            name: info.name || item.name,
            media_type: info.media_type || item.media_type || (isImagePath(item.path) ? "image" : "video"),
            status: "ok",
            is_dir: false,
            duration: info.duration ?? null,
            fps: info.fps ?? null,
            width: info.width ?? null,
            height: info.height ?? null,
            default_scale: info.default_scale ?? null,
            error: null,
          };
        });
        renderPresetVideoCards();
        updatePresetScopeUI();
      })
      .catch((err) => {
        if (state.presetModal.probeSeq !== seq || state.presetModal.mode !== "add") return;
        const msg = err?.message || t("common.read_failed");
        state.presetModal.items = state.presetModal.items.map((item) =>
          item.status === "loading" ? { ...item, status: "error", error: msg } : item
        );
        renderPresetVideoCards();
      });
  }

  function openPresetModal({ mode, paths = [], editId = null, meta = {} }) {
    presetProbeSeq += 1;
    const seq = presetProbeSeq;
    const title = el("presetModalTitle");
    const notice = el("presetNotice");
    const filesWrap = el("presetFilesWrap");
    const saveBtn = el("btnSavePreset");

    let cfg = getDefaultPreset();
    let modalItems = [];
    notice.classList.add("hidden");
    filesWrap.classList.add("hidden");

    if (mode === "add") {
      const summary = formatAddSelectionSummary(paths, meta);
      title.textContent = summary.title;
      saveBtn.textContent = t("preset.btn_add_to_queue");
      filesWrap.classList.remove("hidden");
      el("presetFilesCount").textContent = summary.label;
      modalItems = paths.map((p) => ({
        path: p,
        name: basename(p),
        media_type: isImagePath(p) ? "image" : "video",
        status: "loading",
        is_dir: false,
        duration: null,
        fps: null,
        width: null,
        height: null,
        default_scale: null,
        error: null,
        customPreset: null,
      }));

      const noticeParts = [];
      if (Array.isArray(meta.ignored) && meta.ignored.length > 0) {
        noticeParts.push(formatIgnoredSummary(meta.ignored));
      }
      if (meta.skippedExistingCount > 0) {
        noticeParts.push(tPlural("preset.notice_skipped_existing", meta.skippedExistingCount));
      }
      if (noticeParts.length > 0) {
        notice.textContent = noticeParts.join(t("common.semicolon_sep"));
        notice.classList.remove("hidden");
      }
    } else {
      const v = state.videos.find((x) => x.video_id === editId);
      if (!v) return;
      const vIsImg = isImageItem(v);
      const vc = v.config || {};
      const nvencUnavailable = state.systemCheck?.encoders?.h264_nvenc?.available === false;
      const effEditCodec =
        nvencUnavailable && vc.encoder_codec === "h264_nvenc" ? "libx264" : vc.encoder_codec || cfg.encoder_codec;
      cfg = vIsImg
        ? {
            ...cfg,
            model: vc.model || cfg.model,
            noise: vc.noise ?? cfg.noise,
            scale_mode: normalizeScaleMode(vc.scale_mode || cfg.scale_mode),
            output_format: normalizeImageOutputFormat(vc.output_format || DEFAULT_IMAGE_OUTPUT_FORMAT),
            strategy: "off",
            workflow_mode: "direct_3stage",
          }
        : {
            model: vc.model || cfg.model,
            noise: vc.noise ?? cfg.noise,
            scale_mode: normalizeScaleMode(vc.scale_mode || cfg.scale_mode),
            strategy: normalizeStrategy(vc.strategy || cfg.strategy),
            strictness: vc.strictness ?? cfg.strictness,
            slow_ratio: normalizeSlowRatio(vc.slow_ratio ?? cfg.slow_ratio),
            workflow_mode: vc.workflow_mode || cfg.workflow_mode,
            output_format: normalizeOutputFormat(vc.output_format || cfg.output_format),
            encoder_codec: effEditCodec,
            nvenc_cq: vc.nvenc_cq ?? cfg.nvenc_cq,
            crf: vc.crf ?? cfg.crf,
            preset:
              effEditCodec !== vc.encoder_codec
                ? state.config?.x264_preset || "slow"
                : vc.preset ||
                  (effEditCodec === "h264_nvenc"
                    ? state.config?.nvenc_preset || "p7"
                    : state.config?.x264_preset || "slow"),
          };
      title.textContent =
        v.status === "completed"
          ? t("preset.title_rerun", { name: v.name })
          : t("preset.title_edit", { name: v.name });
      saveBtn.textContent = v.status === "completed" ? t("preset.btn_save_rerun") : t("preset.btn_save_changes");
      filesWrap.classList.remove("hidden");
      el("presetFilesCount").textContent = vIsImg ? t("preset.current_image") : t("preset.current_video");
      const hasMeta = Number(v.width) > 0 && Number(v.height) > 0;
      modalItems = [
        {
          path: v.path || v.name,
          name: v.name || basename(v.path || ""),
          media_type: vIsImg ? "image" : "video",
          status: hasMeta ? "ok" : "error",
          is_dir: false,
          duration: vIsImg ? null : v.duration_s ?? null,
          fps: vIsImg ? null : v.fps ?? null,
          width: v.width ?? null,
          height: v.height ?? null,
          default_scale: v.default_scale ?? null,
          error: hasMeta ? null : vIsImg ? t("preset.no_image_info") : t("preset.no_video_info"),
        },
      ];

      if (v.status === "confirmed") {
        notice.textContent = t("preset.notice_unconfirm");
        notice.classList.remove("hidden");
      } else if ((v.status === "paused" || v.status === "paused_analyze") && v.resumable) {
        notice.textContent = t("preset.notice_invalidate_saved");
        notice.classList.remove("hidden");
      } else if (v.status === "completed") {
        notice.textContent = vIsImg ? t("preset.notice_rerun_img") : t("preset.notice_rerun_vid");
        notice.classList.remove("hidden");
      }
    }

    state.presetModal = {
      mode,
      paths,
      editId,
      meta,
      items: modalItems,
      probeSeq: seq,
      sharedPreset: clonePreset(cfg),
      selectedIndex: null,
    };

    applyPresetToForm(cfg);
    renderPresetVideoCards();
    updatePresetScopeUI();
    openModal("presetModal");

    if (mode === "add") {
      startPresetProbe(paths, seq);
    }
  }

  el("presetFileChips")?.addEventListener("click", (e) => {
    const card = e.target.closest?.(".preset-video-card[data-preset-idx]");
    if (!card) return;
    selectPresetVideoCard(Number(card.dataset.presetIdx));
  });
  el("presetFileChips")?.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const card = e.target.closest?.(".preset-video-card[data-preset-idx]");
    if (!card) return;
    e.preventDefault();
    selectPresetVideoCard(Number(card.dataset.presetIdx));
  });
  el("btnResetVideoPreset")?.addEventListener("click", () => {
    const idx = state.presetModal.selectedIndex;
    if (!isMultiPresetMode() || idx == null || !state.presetModal.items[idx]) return;
    state.presetModal.items[idx].customPreset = null;
    applyPresetToForm(state.presetModal.sharedPreset || getDefaultPreset());
    renderPresetVideoCards();
    updatePresetScopeUI();
  });
  el("btnBackToSharedPreset")?.addEventListener("click", () => {
    if (!isMultiPresetMode()) return;
    state.presetModal.selectedIndex = null;
    applyPresetToForm(state.presetModal.sharedPreset || getDefaultPreset());
    renderPresetVideoCards();
    updatePresetScopeUI();
  });

  el("btnThresholdHelp")?.addEventListener("click", () => {
    openModal("thresholdHelpModal");
  });
  el("rvBtnThresholdHelp")?.addEventListener("click", () => {
    openModal("thresholdHelpModal");
  });
  el("btnTempDirHelp")?.addEventListener("click", () => {
    openModal("tempDirHelpModal");
  });
  el("btnSkipReviewHelp")?.addEventListener("click", () => {
    openModal("skipReviewHelpModal");
  });

  el("optModel").addEventListener("change", () => {
    syncModelControls(el("optModel").value, el("optScale").value, el("optNoise").value);
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optScale").addEventListener("change", () => {
    syncModelControls(el("optModel").value, el("optScale").value, el("optNoise").value);
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optNoise").addEventListener("change", () => {
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  document.querySelectorAll("#strategyGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#strategyGroup .seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      updateSliderPreview();
      commitCurrentFormToPreset();
      renderPresetVideoCards();
    });
  });
  el("optStrictness").addEventListener("input", () => {
    updateSliderPreview();
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optSlowRatio").addEventListener("input", () => {
    updateSliderPreview();
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optSkipReview").addEventListener("change", () => {
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("btnResetPresetThresholds")?.addEventListener("click", () => {
    el("optStrictness").value = String(DEFAULT_STRICTNESS);
    el("optSlowRatio").value = String(DEFAULT_SLOW_RATIO);
    updateSliderPreview();
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optFormat").addEventListener("change", () => {
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optCodec").addEventListener("change", () => {
    const codec = el("optCodec").value;
    const defaultPreset = codec === "h264_nvenc" ? state.config?.nvenc_preset || "p7" : state.config?.x264_preset || "slow";
    syncEncoderPresets(codec, defaultPreset);
    el("optQuality").value = String(codec === "h264_nvenc" ? state.config?.nvenc_cq ?? 20 : state.config?.crf ?? 18);
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optQuality").addEventListener("input", () => {
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });
  el("optPreset").addEventListener("change", () => {
    commitCurrentFormToPreset();
    renderPresetVideoCards();
  });

  el("btnSavePreset").addEventListener("click", async () => {
    if (state.presetModal.mode === "add") {
      commitCurrentFormToPreset();
    }
    const allImages = isPresetSelectionAllImages();
    const rawPreset =
      state.presetModal.mode === "add"
        ? clonePreset(state.presetModal.sharedPreset || readPresetFromForm())
        : readPresetFromForm();
    const overrides = allImages
      ? {
          model: el("optModel").value,
          noise: modelSupportsNoise(el("optModel").value)
            ? Number(el("optNoise").value)
            : Number(state.config?.noise ?? -1),
          scale_mode: el("optScale").value,
          output_format: DEFAULT_IMAGE_OUTPUT_FORMAT,
          strategy: "off",
          workflow_mode: "direct_3stage",
        }
      : rawPreset;

    const configPatch = allImages
      ? {
          model: overrides.model,
          noise: overrides.noise,
          scale_mode: overrides.scale_mode,
        }
      : {
          model: overrides.model,
          noise: overrides.noise,
          scale_mode: overrides.scale_mode,
          strategy: overrides.strategy,
          strictness: overrides.strictness,
          slow_ratio: overrides.slow_ratio,
          workflow_mode: overrides.workflow_mode,
          output_format: overrides.output_format,
          encoder_codec: overrides.encoder_codec,
          nvenc_cq: overrides.nvenc_cq,
          crf: overrides.crf,
        };
    if (!allImages) {
      if (overrides.encoder_codec === "h264_nvenc") configPatch.nvenc_preset = overrides.preset;
      else configPatch.x264_preset = overrides.preset;
    }

    const btn = el("btnSavePreset");
    btn.disabled = true;
    try {
      // 持久化为默认预设（纯图片模式仅保存模型/倍率/降噪，不覆盖视频编码设置）
      const savedCfg = await api.patchConfig(configPatch);
      state.config = savedCfg;
      if (state.systemCheck) state.systemCheck.config_exists = true;

      if (state.presetModal.mode === "add") {
        const paths = [...state.presetModal.paths];
        const perPathOverrides = {};
        if (isMultiPresetMode()) {
          for (const item of state.presetModal.items || []) {
            if (item && item.customPreset) {
              if (isImagePresetItem(item)) {
                perPathOverrides[item.path] = {
                  model: item.customPreset.model,
                  noise: Number(item.customPreset.noise),
                  scale_mode: item.customPreset.scale_mode,
                  output_format: DEFAULT_IMAGE_OUTPUT_FORMAT,
                  strategy: "off",
                  workflow_mode: "direct_3stage",
                };
              } else {
                perPathOverrides[item.path] = clonePreset(item.customPreset);
              }
            }
          }
        }
        closeModal("presetModal");

        const tempIds = paths.map((p, idx) => {
          const tempId = `__probe_${Date.now()}_${idx}`;
          state.probingPlaceholders.push({ tempId, name: basename(p), path: p });
          return tempId;
        });
        renderQueue();

        try {
          const res = await api.addVideos(paths, {
            recursive: false,
            overrides,
            perPathOverrides: Object.keys(perPathOverrides).length > 0 ? perPathOverrides : null,
          });
          state.probingPlaceholders = state.probingPlaceholders.filter((x) => !tempIds.includes(x.tempId));
          for (const item of res.added || []) {
            upsertVideo(item);
          }
          if (res.skipped && res.skipped.length) {
            showSkipBanner(res.skipped);
          }
          if (res.added && res.added.length) {
            const addedIds = new Set(res.added.map((x) => x.video_id));
            const startPaused = isQueueAllPaused(addedIds);
            let startedExec = 0;
            let startedAnalyze = 0;
            let firstStartErr = null;
            for (const item of res.added) {
              try {
                if (startPaused) {
                  const ok = await pauseNewVideo(item);
                  if (ok) await refreshSingleVideo(item.video_id);
                } else {
                  const kind = await autoStartVideo(item);
                  if (kind === "exec") startedExec += 1;
                  else if (kind === "analyze") startedAnalyze += 1;
                  if (kind) await refreshSingleVideo(item.video_id);
                }
              } catch (err) {
                if (!firstStartErr) firstStartErr = { name: item.name, message: err.message };
              }
            }
            const addedImgs = res.added.filter((x) => isImageItem(x)).length;
            const addedVids = res.added.length - addedImgs;
            const unitKey =
              addedImgs === res.added.length
                ? "units.images"
                : addedVids === res.added.length
                ? "units.videos"
                : "units.files";
            if (startedExec > 0 && startedAnalyze === 0) {
              toast(t("toast.added_started_exec", { items: tPlural(unitKey, startedExec) }));
            } else if (startedAnalyze > 0 && startedExec === 0) {
              toast(t("toast.added_started_check", { items: tPlural(unitKey, startedAnalyze) }));
            } else if (startedExec > 0 && startedAnalyze > 0) {
              toast(
                t("toast.added_mixed_start", {
                  total: tPlural("units.files", res.added.length),
                  exec: tPlural("units.items", startedExec),
                  check: tPlural("units.items", startedAnalyze),
                })
              );
            } else {
              toast(t("toast.added_only", { items: tPlural(unitKey, res.added.length) }));
            }
            if (firstStartErr) {
              toast(
                t("toast.auto_start_failed", { name: firstStartErr.name, error: firstStartErr.message }),
                "error"
              );
            }
          } else if (res.skipped && res.skipped.length) {
            toast(tPlural("toast.none_added_skipped", res.skipped.length), "error");
          }
        } catch (err) {
          state.probingPlaceholders = state.probingPlaceholders.filter((x) => !tempIds.includes(x.tempId));
          toast(t("toast.add_failed", { error: err.message }), "error");
        }
        renderQueue();
      } else {
        const editId = state.presetModal.editId;
        const prevVideo = state.videos.find((x) => x.video_id === editId);
        const wasCompleted = prevVideo?.status === "completed";
        const updated = await api.patchVideoConfig(editId, overrides);
        const synced = applyVideoConfigPatch(updated, overrides);
        upsertVideo(synced);
        if (state.reviewVideoId === editId && workbench) workbench.syncVideoMeta(synced);
        closeModal("presetModal");
        if (wasCompleted || synced.status === "queued") {
          try {
            if (isQueueAllPaused(new Set([editId]))) {
              const ok = await pauseNewVideo(synced);
              if (ok) await refreshSingleVideo(editId);
              toast(t("toast.updated_preset", { name: updated.name }));
            } else {
              const kind = await autoStartVideo(synced);
              if (kind) await refreshSingleVideo(editId);
              if (kind === "analyze") {
                toast(t("toast.updated_started_check", { name: updated.name }));
              } else if (kind === "exec") {
                toast(t("toast.updated_started_rerun", { name: updated.name }));
              } else {
                toast(t("toast.updated_preset", { name: updated.name }));
              }
            }
          } catch (err) {
            toast(
              t("toast.updated_autostart_failed", { name: updated.name, error: err.message }),
              "error"
            );
          }
        } else {
          toast(t("toast.updated_preset", { name: updated.name }));
        }
        renderQueue();
      }
    } catch (err) {
      toast(t("toast.save_failed", { error: err.message }), "error");
    } finally {
      btn.disabled = false;
    }
  });

  // --- Auto-start orchestration ---
  function isQueueAllPaused(excludeIds = null) {
    const existing = excludeIds
      ? state.videos.filter((v) => !excludeIds.has(v.video_id))
      : state.videos;
    const hasActive = existing.some(
      (v) =>
        v.status === "running" ||
        v.status === "queued_exec" ||
        v.status === "analyzing" ||
        v.status === "queued_analyze"
    );
    const hasPaused = existing.some(
      (v) => v.status === "paused" || v.status === "paused_analyze"
    );
    return !hasActive && hasPaused;
  }

  async function pauseNewVideo(video) {
    if (!video || !video.video_id || video.status !== "queued") return false;
    const vid = video.video_id;
    if (video.workflow_mode !== "direct_3stage" && video.strategy === "off") {
      await api.confirmVideo(vid);
    }
    await api.pauseVideo(vid);
    return true;
  }

  async function autoStartVideo(video) {
    if (!video || !video.video_id || video.status !== "queued") return null;
    const vid = video.video_id;
    if (video.workflow_mode === "direct_3stage") {
      await api.startVideo(vid);
      return "exec";
    }
    if (video.strategy === "off") {
      await api.confirmVideo(vid);
      await api.startVideo(vid);
      return "exec";
    }
    await api.analyzeVideo(vid, true);
    return "analyze";
  }

  // --- Video state management ---
  function isItemYielding(v) {
    return Boolean(v && (v.yielding || v.progress?.yielding));
  }

  function upsertVideo(item) {
    if (!item || !item.video_id) return;
    if (
      item.status &&
      item.status !== "running" &&
      item.status !== "queued_exec" &&
      item.status !== "analyzing" &&
      item.status !== "queued_analyze"
    ) {
      state.pausingIds.delete(item.video_id);
    }
    if (item.path) {
      const normPath = normalizePathForCompare(item.path);
      if (normPath) {
        state.probingPlaceholders = state.probingPlaceholders.filter(
          (p) => normalizePathForCompare(p.path) !== normPath
        );
      }
    }
    const idx = state.videos.findIndex((v) => v.video_id === item.video_id);
    if (idx >= 0) {
      state.videos[idx] = { ...state.videos[idx], ...item };
    } else {
      state.videos.push(item);
    }
  }

  function mergeLiveProgress(video, data, fallbackStage) {
    const incoming = { ...(data || {}) };
    delete incoming.video_id;
    delete incoming.revision;

    const next = { ...(video.progress || {}), ...incoming };
    const incomingStage = incoming.stage && incoming.stage !== "probing" ? incoming.stage : null;
    const incomingPhase = incoming.phase && incoming.phase !== "probing" ? incoming.phase : null;
    const stage = incomingStage || fallbackStage;
    const phase = incomingPhase || stage;
    if (stage) next.stage = stage;
    else delete next.stage;
    if (phase) next.phase = phase;
    else delete next.phase;
    return next;
  }

  async function refreshSingleVideo(videoId) {
    try {
      const item = await api.getVideo(videoId);
      upsertVideo(item);
      if (drag.active || drag.landing) {
        drag.pendingFullRender = true;
      } else if (!updateVideoRow(item)) {
        renderQueue();
      }
      if (state.reviewVideoId === videoId && workbench) workbench.syncVideoMeta(item);
    } catch (err) {
      if (err.status === 404) {
        state.videos = state.videos.filter((v) => v.video_id !== videoId);
        if (drag.active || drag.landing) {
          drag.pendingFullRender = true;
        } else {
          renderQueue();
        }
      }
    }
  }

  async function refreshAll() {
    try {
      const [cfg, videos] = await Promise.all([api.getConfig(), api.listVideos()]);
      state.config = cfg;
      state.videos = videos;
      const targetLang = normalizeLanguage(cfg?.language);
      if (!i18nInitialized) {
        await initI18n(targetLang);
        i18nInitialized = true;
        applyTheme(getCurrentTheme(), { persist: false, notifyDesktop: false });
        applyWindowMaximizedUI(document.body.classList.contains("is-maximized"));
        syncDesktopWindowLanguage(targetLang);
      } else if (getLanguage() !== targetLang) {
        await setLanguage(targetLang, { notify: true });
        applyTheme(getCurrentTheme(), { persist: false, notifyDesktop: false });
        applyWindowMaximizedUI(document.body.classList.contains("is-maximized"));
      }
      syncSettingsUI();
      renderQueue();
    } catch (err) {
      toast(t("toast.load_queue_failed", { error: err.message }), "error");
    }
  }

  // --- Queue rendering ---
  function renderQueue() {
    updateTempDirControls();
    const list = el("queueList");
    const head = el("queueTableHead");
    const existingPaths = new Set(
      state.videos.map((v) => (v.path ? normalizePathForCompare(v.path) : "")).filter(Boolean)
    );
    const visiblePlaceholders = state.probingPlaceholders.filter((p) => {
      const norm = p.path ? normalizePathForCompare(p.path) : "";
      return !norm || !existingPaths.has(norm);
    });
    const totalCount = state.videos.length + visiblePlaceholders.length;
    const hasImages =
      state.videos.some((v) => isImageItem(v)) ||
      visiblePlaceholders.some((p) => isImagePath(p.path || p.name || ""));
    el("queueCount").textContent = hasImages
      ? tPlural("queue.count_items", totalCount)
      : tPlural("queue.count_videos", totalCount);

    if (totalCount === 0) {
      head.classList.add("hidden");
      list.innerHTML = `
        <div class="empty-state">
          <svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" style="color:var(--text-muted)">
            <path d="M12 16V4m0 0l-4 4m4-4l4 4"/><path d="M4 17v1a2 2 0 002 2h12a2 2 0 002-2v-1"/>
          </svg>
          <div class="empty-title">${escapeHtml(t("queue.empty_title"))}</div>
          <div class="empty-desc">${escapeHtml(t("queue.empty_desc"))}</div>
          <div class="empty-actions">
            <button class="btn btn-primary" data-empty-action="pick-videos">${escapeHtml(t("queue.empty_pick_files"))}</button>
            <button class="btn" data-empty-action="pick-folder">${escapeHtml(t("queue.empty_pick_folder"))}</button>
          </div>
        </div>
      `;
      renderBottomBar();
      return;
    }

    head.classList.remove("hidden");
    const probingHtml = visiblePlaceholders
      .map(
        (p) => `
      <div class="video-row probing-row is-locked">
        <div class="video-row-main">
          <div class="drag-handle" aria-hidden="true"></div>
          <div class="col-file">
            <img class="thumb" src="${FALLBACK_THUMB_DATA_URL}" alt="" />
            <div class="file-meta">
              <div class="file-name" title="${escapeHtml(p.path)}">${escapeHtml(p.name)}</div>
              <div class="file-summary">${escapeHtml(t("common.reading_file_info"))}</div>
            </div>
          </div>
          <div class="col-spec tabular"><div class="spec-res">—</div><div class="spec-frames">—</div></div>
          <div class="col-reuse"><span class="reuse-muted">—</span></div>
          <div class="col-status"><span class="badge badge-probing"><span class="spinner"></span>${escapeHtml(t("common.loading_short"))}</span></div>
          <div class="col-actions"></div>
        </div>
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill indeterminate"></div></div>
          <div class="prog-meta"><span>${escapeHtml(t("common.reading_file_info"))}</span></div>
        </div>
      </div>`
      )
      .join("");

    const rowsHtml = state.videos.map(renderVideoRow).join("");
    const prevScrollTop = list.scrollTop;
    list.innerHTML = probingHtml + rowsHtml;
    list.scrollTop = prevScrollTop;
    renderBottomBar();
  }

  function patchProgressSlot(row, video) {
    const current = row.querySelector(":scope > .row-progress");
    const html = renderProgressSlot(video).trim();
    if (!html) {
      if (current) current.remove();
      return;
    }

    const template = document.createElement("template");
    template.innerHTML = html;
    const next = template.content.firstElementChild;
    if (!next) return;
    if (!current) {
      row.appendChild(next);
      return;
    }

    const currentFill = current.querySelector(".prog-fill");
    const nextFill = next.querySelector(".prog-fill");
    const currentMeta = current.querySelector(".prog-meta");
    const nextMeta = next.querySelector(".prog-meta");
    if (
      currentFill &&
      nextFill &&
      currentFill.className === nextFill.className &&
      currentMeta &&
      nextMeta
    ) {
      currentFill.style.width = nextFill.style.width;
      currentMeta.replaceChildren(...Array.from(nextMeta.childNodes));
      return;
    }
    current.replaceWith(next);
  }

  function updateVideoRow(video) {
    const list = el("queueList");
    const row = Array.from(list.querySelectorAll(".video-row[data-id]")).find(
      (item) => item.dataset.id === video.video_id
    );
    if (!row) return false;

    const template = document.createElement("template");
    template.innerHTML = renderVideoRow(video).trim();
    const desired = template.content.firstElementChild;
    if (!desired) return false;

    const currentMain = row.querySelector(":scope > .video-row-main");
    const desiredMain = desired.querySelector(":scope > .video-row-main");
    const isLocked = desired.classList.contains("is-locked");
    row.classList.toggle("is-locked", isLocked);
    row.classList.toggle("is-draggable", !isLocked);
    row.classList.toggle("is-yielding", desired.classList.contains("is-yielding"));
    if (currentMain && desiredMain) {
      const currentParts = Array.from(currentMain.children);
      const desiredParts = Array.from(desiredMain.children);
      desiredParts.forEach((part, index) => {
        const currentPart = currentParts[index];
        if (!currentPart) currentMain.appendChild(part);
        else if (currentPart.outerHTML !== part.outerHTML) currentPart.replaceWith(part);
      });
      currentParts.slice(desiredParts.length).forEach((part) => part.remove());
    }
    patchProgressSlot(row, video);
    renderBottomBar();
    return true;
  }

  function isVideoReviewing(videoId) {
    if (!videoId) return false;
    return state.reviewingVideoIds.has(videoId) || state.reviewVideoId === videoId;
  }

  function applyReviewingVideoIds(ids) {
    const nextSet = new Set(Array.isArray(ids) ? ids.map((id) => String(id)) : []);
    const prev = state.reviewingVideoIds;
    let changed = nextSet.size !== prev.size;
    if (!changed) {
      for (const id of nextSet) {
        if (!prev.has(id)) {
          changed = true;
          break;
        }
      }
    }
    state.reviewingVideoIds = nextSet;
    if (changed) {
      if (splitMenuVideoId && nextSet.has(splitMenuVideoId)) {
        closeSplitMenu();
      }
      renderQueue();
    }
  }

  async function syncInitialReviewingState() {
    if (!isDesktopMode || !hasNativeBridge()) return;
    try {
      const ids = await desktopBridge.getOpenReviewVideoIds();
      applyReviewingVideoIds(ids);
    } catch (_) {}
  }

  function renderVideoRow(v) {
    const isImg = isImageItem(v);
    const isLocked = v.status === "completed";
    const isYielding = isItemYielding(v) && (v.status === "running" || v.status === "analyzing");
    const scale = resolveScale(v.height, v.config?.scale_mode || "2");
    const outW = v.width * scale;
    const outH = v.height * scale;
    const fpsDisp = formatFpsDisplay(v.fps);
    const prog = v.progress || {};
    const stage = prog.stage || "";

    // 帧复用率列
    let reuseHtml = "";
    if (isImg) {
      reuseHtml = `<div class="col-reuse"><span class="reuse-muted">—</span></div>`;
    } else if (v.strategy === "off") {
      reuseHtml = `<div class="col-reuse reuse-disabled"><div class="reuse-bar-track"></div><span class="reuse-val">${escapeHtml(t("queue.reuse_disabled"))}</span></div>`;
    } else if (v.status === "analyzing") {
      reuseHtml = `<div class="col-reuse"><span class="reuse-muted">${escapeHtml(t("queue.reuse_calculating"))}</span></div>`;
    } else if (v.reuse_rate == null) {
      reuseHtml = `<div class="col-reuse"><span class="reuse-muted">—</span></div>`;
    } else {
      const pct = Math.max(0, Math.min(100, Number(v.reuse_rate) * 100));
      reuseHtml = `
        <div class="col-reuse">
          <div class="reuse-bar-track"><div class="reuse-bar-fill" style="width:${pct.toFixed(1)}%;"></div></div>
          <span class="reuse-val tabular">${pct.toFixed(1)}%</span>
        </div>`;
    }

    // 状态列
    const isReviewing = isVideoReviewing(v.video_id);
    let badgeHtml = "";
    let subHtml = "";
    if (isReviewing) {
      badgeHtml = `<span class="badge badge-reviewing">${escapeHtml(t("status.reviewing"))}</span>`;
    } else switch (v.status) {
      case "queued":
        badgeHtml = `<span class="badge badge-queued">${escapeHtml(t("status.queued"))}</span>`;
        break;
      case "queued_analyze": {
        const saved = v.analysis_committed_frames ?? prog.analysis_committed_frames ?? 0;
        badgeHtml = `<span class="badge badge-waiting">${escapeHtml(t("status.waiting"))}</span>`;
        if (v.analysis_resumable && saved > 0) {
          subHtml = `<span class="status-sub resumable tabular">${escapeHtml(tPlural("status.wait_check_saved", saved))}</span>`;
        }
        break;
      }
      case "queued_exec": {
        const saved = v.committed_frames ?? prog.committed_frames ?? 0;
        badgeHtml = `<span class="badge badge-waiting">${escapeHtml(t("status.waiting"))}</span>`;
        if (v.resumable && saved > 0) {
          subHtml = `<span class="status-sub resumable tabular">${escapeHtml(tPlural("status.wait_upscale_saved", saved))}</span>`;
        }
        break;
      }
      case "confirmed":
        badgeHtml = `<span class="badge badge-waiting">${escapeHtml(t("status.waiting"))}</span>`;
        subHtml = `<span class="status-sub">${escapeHtml(t("status.confirmed_wait"))}</span>`;
        break;
      case "analyzing":
        if (isYielding) {
          badgeHtml = `<span class="badge badge-yielding">${escapeHtml(t("status.saving_progress"))}</span>`;
          subHtml = `<span class="status-sub resumable">${escapeHtml(t("status.yielding_sub"))}</span>`;
        } else if (stage === "converting_cfr") {
          badgeHtml = `<span class="badge badge-probing"><span class="spinner"></span>${escapeHtml(t("status.converting_cfr"))}</span>`;
        } else if (stage === "probing") {
          badgeHtml = `<span class="badge badge-probing"><span class="spinner"></span>${escapeHtml(t("status.checking"))}</span>`;
        } else {
          badgeHtml = `<span class="badge badge-analyzing">${escapeHtml(t("status.analyzing"))}</span>`;
        }
        break;
      case "analyzed":
        badgeHtml = `<span class="badge badge-review">${escapeHtml(t("status.needs_review"))}</span>`;
        break;
      case "running":
        if (isYielding) {
          badgeHtml = `<span class="badge badge-yielding">${escapeHtml(t("status.saving_progress"))}</span>`;
          subHtml = `<span class="status-sub resumable">${escapeHtml(t("status.yielding_sub"))}</span>`;
        } else if (isImg) {
          badgeHtml =
            stage === "validating" || stage === "publishing"
              ? `<span class="badge badge-running">${escapeHtml(t("status.validating_output"))}</span>`
              : `<span class="badge badge-running">${escapeHtml(t("status.running"))}</span>`;
        } else if (stage === "converting_cfr") {
          badgeHtml = `<span class="badge badge-probing"><span class="spinner"></span>${escapeHtml(t("status.converting_cfr"))}</span>`;
        } else if (stage === "probing") {
          badgeHtml = `<span class="badge badge-probing"><span class="spinner"></span>${escapeHtml(t("status.checking"))}</span>`;
        } else if (stage === "muxing" || stage === "validating" || stage === "publishing") {
          badgeHtml = `<span class="badge badge-running">${escapeHtml(t("status.finalizing"))}</span>`;
        } else {
          badgeHtml = `<span class="badge badge-running">${escapeHtml(t("status.running"))}</span>`;
        }
        break;
      case "paused_analyze": {
        const saved = v.analysis_committed_frames ?? prog.analysis_committed_frames ?? prog.done ?? 0;
        badgeHtml = `<span class="badge badge-paused">${escapeHtml(t("status.paused"))}</span>`;
        subHtml = `<span class="status-sub resumable tabular">${escapeHtml(tPlural("status.paused_check_sub", saved))}</span>`;
        break;
      }
      case "paused": {
        const saved = v.committed_frames ?? prog.committed_frames ?? 0;
        badgeHtml = `<span class="badge badge-paused">${escapeHtml(t("status.paused"))}</span>`;
        subHtml = `<span class="status-sub resumable tabular">${escapeHtml(tPlural("status.paused_upscale_sub", saved))}</span>`;
        break;
      }
      case "completed":
        badgeHtml = `<span class="badge badge-completed">${escapeHtml(t("status.completed"))}</span>`;
        break;
      case "cancelled":
        badgeHtml = `<span class="badge badge-cancelled">${escapeHtml(t("status.cancelled"))}</span>`;
        if (v.resumable) subHtml = `<span class="status-sub resumable">${escapeHtml(t("status.resumable"))}</span>`;
        break;
      case "failed":
        badgeHtml = `<button type="button" class="badge badge-failed" data-action="error" data-id="${escapeHtml(v.video_id)}">${escapeHtml(t("status.failed"))}</button>`;
        subHtml = `<span class="status-sub clickable" data-action="error" data-id="${escapeHtml(v.video_id)}">${escapeHtml(t("status.view_reason"))}</span>`;
        break;
      default:
        badgeHtml = `<span class="badge badge-queued">${escapeHtml(v.status)}</span>`;
    }

    // 操作列
    const isActive =
      v.status === "running" ||
      v.status === "queued_exec" ||
      v.status === "analyzing" ||
      v.status === "queued_analyze";
    const canEdit = !isActive && !isReviewing;
    const editLabel = escapeHtml(v.status === "completed" ? t("actions.rerun") : t("actions.edit"));
    const editTip = isReviewing
      ? t("actions.reviewing_locked_tip")
      : isActive
      ? t("actions.edit_disabled_tip")
      : "";

    const canReview =
      !isReviewing &&
      v.strategy !== "off" &&
      v.workflow_mode === "two_stage" &&
      (v.status === "analyzed" || v.status === "confirmed");
    let reviewTip = "";
    if (isReviewing) reviewTip = t("actions.reviewing_locked_tip");
    else if (v.strategy === "off") reviewTip = t("actions.review_tip_off");
    else if (v.workflow_mode === "direct_3stage") reviewTip = t("actions.review_tip_skip");
    else if (!canReview) reviewTip = t("actions.review_tip_wait");

    let actionsHtml = "";
    if (v.status === "completed") {
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}">${escapeHtml(t("actions.rerun"))}</button>
        <button class="btn btn-sm btn-icon" data-action="open-dir" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.open_output_title"))}">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 012-2h5l2 2h7a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z"/></svg>
        </button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.remove_completed_title"))}">×</button>
      `;
    } else if (isActive) {
      const isPausing = state.pausingIds.has(v.video_id);
      const pauseLabel = escapeHtml(
        isYielding ? t("actions.yielding") : isPausing ? t("actions.pausing") : t("actions.pause")
      );
      const pauseTip = isYielding
        ? t("actions.pause_tip_yielding")
        : v.status === "running"
        ? t("actions.pause_tip_running")
        : v.status === "analyzing"
        ? t("actions.pause_tip_analyzing")
        : v.status === "queued_exec"
        ? t("actions.pause_tip_queued_exec")
        : t("actions.pause_tip_queued_analyze");
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" disabled title="${escapeHtml(editTip)}">${editLabel}</button>
        <button class="btn btn-sm btn-amber" data-action="pause-one" data-id="${escapeHtml(v.video_id)}" ${isPausing || isYielding ? "disabled" : ""} title="${escapeHtml(pauseTip)}">${pauseLabel}</button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.remove_active_title"))}">×</button>
      `;
    } else if (v.status === "paused" || v.status === "paused_analyze") {
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" ${canEdit ? "" : "disabled"} title="${escapeHtml(editTip)}">${editLabel}</button>
        <button class="btn btn-sm btn-start-upscale" data-action="resume-one" data-id="${escapeHtml(v.video_id)}">${escapeHtml(t("actions.resume"))}</button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.remove_active_title"))}">×</button>
      `;
    } else if (v.status === "analyzed" && (canReview || isReviewing)) {
      const lockAttr = isReviewing ? `disabled title="${escapeHtml(t("actions.reviewing_locked_tip"))}"` : "";
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" ${canEdit ? "" : "disabled"} title="${escapeHtml(editTip)}">${editLabel}</button>
        <div class="split-btn${isReviewing ? " is-disabled" : ""}">
          <button class="btn btn-sm split-btn-main" data-action="review" data-id="${escapeHtml(v.video_id)}" ${lockAttr}>${escapeHtml(t("actions.review"))}</button>
          <button class="btn btn-sm split-btn-toggle" data-action="split-menu" data-id="${escapeHtml(v.video_id)}" ${isReviewing ? lockAttr : `title="${escapeHtml(t("actions.more_actions"))}" aria-label="${escapeHtml(t("actions.more_actions"))}"`}>▼</button>
        </div>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.remove_active_title"))}">×</button>
      `;
    } else if (v.status === "confirmed" && (canReview || isReviewing)) {
      const lockAttr = isReviewing ? `disabled title="${escapeHtml(t("actions.reviewing_locked_tip"))}"` : "";
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" ${canEdit ? "" : "disabled"} title="${escapeHtml(editTip)}">${editLabel}</button>
        <button class="btn btn-sm btn-start-upscale" data-action="start-one" data-id="${escapeHtml(v.video_id)}" ${lockAttr}>${escapeHtml(t("actions.start_upscale"))}</button>
        <button class="btn btn-sm btn-review-done" data-action="review" data-id="${escapeHtml(v.video_id)}" ${isReviewing ? lockAttr : `title="${escapeHtml(t("actions.reviewed_title"))}"`}><span class="label-default">${escapeHtml(t("actions.reviewed"))}</span><span class="label-hover">${escapeHtml(t("actions.reviewed_hover"))}</span></button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.remove_active_title"))}">×</button>
      `;
    } else if (v.status === "confirmed" && v.strategy === "off") {
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" ${canEdit ? "" : "disabled"} title="${escapeHtml(editTip)}">${editLabel}</button>
        <button class="btn btn-sm btn-start-upscale" data-action="start-one" data-id="${escapeHtml(v.video_id)}">${escapeHtml(t("actions.start_upscale"))}</button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(t("actions.remove_active_title"))}">×</button>
      `;
    } else if (isImg) {
      const rmTitle = v.status === "queued" ? t("actions.remove_queued_img_title") : t("actions.remove_active_img_title");
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" ${canEdit ? "" : "disabled"} title="${escapeHtml(editTip)}">${editLabel}</button>
        <button class="btn btn-sm btn-start-upscale" data-action="start-one" data-id="${escapeHtml(v.video_id)}">${escapeHtml(t("actions.start_upscale"))}</button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(rmTitle)}">×</button>
      `;
    } else {
      const rmTitle = v.status === "queued" ? t("actions.remove_completed_title") : t("actions.remove_active_title");
      actionsHtml = `
        <button class="btn btn-sm" data-action="edit" data-id="${escapeHtml(v.video_id)}" ${canEdit ? "" : "disabled"} title="${escapeHtml(editTip)}">${editLabel}</button>
        <button class="btn btn-sm ${canReview ? "btn-review" : ""}" data-action="review" data-id="${escapeHtml(v.video_id)}" ${canReview ? "" : "disabled"} title="${escapeHtml(reviewTip)}">${escapeHtml(t("actions.review_arrow"))}</button>
        <button class="btn btn-sm btn-icon btn-ghost" data-action="remove" data-id="${escapeHtml(v.video_id)}" title="${escapeHtml(rmTitle)}">×</button>
      `;
    }

    const progHtml = renderProgressSlot(v);

    const thumbSrc = v.thumb_ready === false ? FALLBACK_THUMB_DATA_URL : v.thumbnail_url;
    const framePart =
      v.probed === false && v.frames > 0
        ? tPlural("queue.spec_frames_approx", v.frames)
        : tPlural("queue.spec_frames", v.frames);
    const specLine2 = isImg
      ? normalizeImageOutputFormat(v.config?.output_format || DEFAULT_IMAGE_OUTPUT_FORMAT).toUpperCase()
      : `${escapeHtml(framePart)} · ${escapeHtml(fpsDisp)} fps`;

    const rowClasses = ["video-row", isLocked ? "is-locked" : "is-draggable"];
    if (isYielding) rowClasses.push("is-yielding");
    if (lastDroppedId === v.video_id) rowClasses.push("just-dropped");
    if (lastPreemptedId === v.video_id) rowClasses.push("just-preempted");
    const handleSvg = isLocked
      ? `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`
      : `<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor"><circle cx="5.5" cy="3.5" r="1.2"/><circle cx="10.5" cy="3.5" r="1.2"/><circle cx="5.5" cy="8" r="1.2"/><circle cx="10.5" cy="8" r="1.2"/><circle cx="5.5" cy="12.5" r="1.2"/><circle cx="10.5" cy="12.5" r="1.2"/></svg>`;

    return `
      <div class="${rowClasses.join(" ")}" data-id="${escapeHtml(v.video_id)}">
        <div class="video-row-main">
          <div class="drag-handle" title="${escapeHtml(isLocked ? t("queue.drag_locked_title") : t("queue.drag_hint_title"))}">${handleSvg}</div>
          <div class="col-file">
            <img class="thumb" src="${escapeHtml(thumbSrc)}" alt="" loading="lazy" onerror="this.onerror=null;this.src='${FALLBACK_THUMB_DATA_URL}'" />
            <div class="file-meta">
              <div class="file-name-line">
                <div class="file-name" title="${escapeHtml(v.path)}">${escapeHtml(v.name)}</div>
                <span class="preempt-corner-badge">${escapeHtml(t("queue.preempt_corner_badge"))}</span>
              </div>
              <div class="file-summary tabular" title="${escapeHtml(buildParamSummary(v))}">${escapeHtml(buildParamSummary(v))}</div>
            </div>
          </div>
          <div class="col-spec tabular">
            <div class="spec-res">${v.width}×${v.height} → ${outW}×${outH}</div>
            <div class="spec-frames">${specLine2}</div>
          </div>
          ${reuseHtml}
          <div class="col-status">${badgeHtml}${subHtml}</div>
          <div class="col-actions">${actionsHtml}</div>
        </div>
        ${progHtml}
      </div>`;
  }

  function renderProgressSlot(v) {
    const p = v.progress || {};
    const total = Number(p.total_frames ?? p.encode_total ?? p.total ?? v.frames) || v.frames || 1;
    const isYielding = isItemYielding(v) && (v.status === "running" || v.status === "analyzing");
    if (isYielding) {
      const done =
        v.status === "analyzing"
          ? Math.min(total, Number(p.done ?? v.analysis_committed_frames ?? 0))
          : Math.min(total, Number(p.encode_done ?? p.committed_frames ?? v.committed_frames ?? 0));
      const pct = (done / total) * 100;
      const tip =
        v.status === "analyzing"
          ? t("progress.yielding_check", { done, total })
          : t("progress.yielding_upscale", { done, total });
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill yielding" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span class="prog-yielding-tip">${escapeHtml(tip)}</span>
            <span>${escapeHtml(t("progress.yielding_tag"))}</span>
          </div>
        </div>`;
    }
    if (isImageItem(v) && v.status === "running") {
      const label =
        p.stage === "validating"
          ? t("progress.img_validating")
          : p.stage === "publishing"
          ? t("progress.img_publishing")
          : t("progress.img_upscaling");
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill indeterminate"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(label)}</span>
            <span class="eta-muted">${normalizeImageOutputFormat(v.config?.output_format || DEFAULT_IMAGE_OUTPUT_FORMAT).toUpperCase()}</span>
          </div>
        </div>`;
    }

    if ((v.status === "analyzing" || v.status === "running") && p.stage === "converting_cfr") {
      const done = Math.max(0, Number(p.cfr_done ?? p.done ?? 0));
      const cfrTotal = Math.max(1, Number(p.cfr_total ?? p.total ?? total));
      const pct = Math.min(99.9, p.cfr_percent != null ? Number(p.cfr_percent) : (done / cfrTotal) * 100);
      const speedVal = p.speed ? String(p.speed).trim() : "";
      const line = speedVal
        ? t("progress.converting_cfr_speed", { done, total: cfrTotal, speed: speedVal })
        : t("progress.converting_cfr", { done, total: cfrTotal });
      const etaText =
        p.eta_s != null ? t("progress.eta_remaining", { eta: formatEta(p.eta_s) }) : t("progress.converting_cfr_tag");
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill mae" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(line)}</span>
            <span class="${p.eta_s != null ? "eta" : "eta-muted"}">${escapeHtml(etaText)}</span>
          </div>
        </div>`;
    }

    if ((v.status === "analyzing" || v.status === "running") && p.stage === "probing") {
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill indeterminate"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(t("progress.probing_video"))}</span>
            <span class="eta-muted">${escapeHtml(t("progress.probing_tag"))}</span>
          </div>
        </div>`;
    }

    if (v.status === "analyzing") {
      const done = Math.min(total, Number(p.done || 0));
      const pct = (done / total) * 100;
      const rawFps = p.decode_fps ?? p.mae_fps;
      const fps = smoother.get(v.video_id, "mae_fps") ?? rawFps;
      const eta = fps && fps > 0 ? (total - done) / fps : p.eta_s;
      const line = t("progress.check_line", { done, total, fps: formatRate(fps) });
      const etaText = eta != null ? t("progress.eta_remaining", { eta: formatEta(eta) }) : t("common.estimating");
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill mae" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(line)}</span>
            <span class="${eta != null ? "eta" : "eta-muted"}">${escapeHtml(etaText)}</span>
          </div>
        </div>`;
    }

    if (v.status === "running") {
      if (p.stage === "muxing" || p.stage === "validating" || p.stage === "publishing") {
        const label =
          p.stage === "muxing"
            ? t("progress.stage_muxing")
            : p.stage === "validating"
            ? t("progress.stage_validating")
            : t("progress.stage_publishing");
        const line = t("progress.encode_done_line", { total, stage: label });
        return `
          <div class="row-progress">
            <div class="prog-track"><div class="prog-fill muxing" style="width:100%;"></div></div>
            <div class="prog-meta tabular">
              <span>${escapeHtml(line)}</span>
              <span class="eta">${escapeHtml(t("progress.muxing_tag"))}</span>
            </div>
          </div>`;
      }

      const encDone = Math.min(total, Number(p.encode_done ?? p.committed_frames ?? 0));
      const pct = (encDone / total) * 100;
      if (v.workflow_mode === "direct_3stage") {
        const decFps = smoother.get(v.video_id, "detect_fps") ?? p.detect_fps ?? p.decode_fps;
        const infFps = smoother.get(v.video_id, "infer_fps") ?? p.infer_fps;
        const encFps = smoother.get(v.video_id, "encode_fps") ?? p.encode_fps;
        const detectDone = Number(p.detect_done ?? 0);
        const detectTotal = Number(p.detect_total ?? total);
        const detectCompleted = detectTotal > 0 && detectDone >= detectTotal;
        const waitingInferQueue = Boolean(
          p.waiting_infer_queue || p.detect_waiting || p.detect_state === "waiting_infer_queue"
        );
        const infLocked = p.infer_total_provisional === false && p.infer_total != null;
        const infTotal = infLocked ? Number(p.infer_total) : null;
        const infDone = infTotal != null ? Math.min(infTotal, Number(p.infer_done ?? 0)) : Number(p.infer_done ?? 0);
        const etaVal =
          infLocked && infTotal != null
            ? infTotal <= infDone
              ? 0
              : infFps && infFps > 0
              ? (infTotal - infDone) / infFps
              : p.eta_s
            : p.eta_s;
        const decodePart = detectCompleted
          ? t("progress.direct_decode_done")
          : waitingInferQueue
          ? t("progress.direct_decode_wait", { fps: formatRate(decFps) })
          : t("progress.direct_decode", { fps: formatRate(decFps) });
        const infPart = infLocked
          ? t("progress.direct_upscale_locked", { done: infDone, total: infTotal, fps: formatRate(infFps) })
          : t("progress.direct_upscale", { fps: formatRate(infFps) });
        const etaLabel =
          etaVal != null
            ? infLocked
              ? t("progress.eta_remaining", { eta: formatEta(etaVal) })
              : t("progress.eta_approx", { eta: formatEta(etaVal) })
            : t("common.estimating");
        const line = t("progress.direct_line", {
          encDone,
          total,
          decodePart,
          infPart,
          encFps: formatRate(encFps),
        });
        return `
          <div class="row-progress">
            <div class="prog-track"><div class="prog-fill encode" style="width:${pct.toFixed(1)}%;"></div></div>
            <div class="prog-meta tabular">
              <span>${escapeHtml(line)}</span>
              <span class="${etaVal != null ? "eta" : "eta-muted"}">${escapeHtml(etaLabel)}</span>
            </div>
          </div>`;
      }

      const infTotal = Number(p.infer_total ?? v.infer_frames ?? 0);
      const infDone = Math.min(infTotal, Number(p.infer_done ?? 0));
      const infFps = smoother.get(v.video_id, "infer_fps") ?? p.infer_fps;
      const encFps = smoother.get(v.video_id, "encode_fps") ?? p.encode_fps;
      const eta =
        infFps && infFps > 0 && infTotal > infDone
          ? (infTotal - infDone) / infFps
          : p.eta_s;
      const line = t("progress.two_stage_line", {
        encDone,
        total,
        infDone,
        infTotal,
        infFps: formatRate(infFps),
        encFps: formatRate(encFps),
      });
      const etaText = eta != null ? t("progress.eta_remaining", { eta: formatEta(eta) }) : t("common.estimating");
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill encode" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(line)}</span>
            <span class="${eta != null ? "eta" : "eta-muted"}">${escapeHtml(etaText)}</span>
          </div>
        </div>`;
    }

    if (v.status === "paused_analyze") {
      const saved = Math.min(total, Number(v.analysis_committed_frames ?? p.analysis_committed_frames ?? p.done ?? 0));
      const pct = (saved / total) * 100;
      const bytes = v.analysis_checkpoint_bytes ?? p.analysis_checkpoint_bytes ?? 0;
      const line = t("progress.paused_check_line", { saved, total, size: formatBytesMB(bytes) });
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill paused" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(line)}</span>
            <span class="eta-muted">${escapeHtml(t("progress.paused_tag"))}</span>
          </div>
        </div>`;
    }

    if (v.status === "paused") {
      const saved = Math.min(total, Number(v.committed_frames ?? p.committed_frames ?? 0));
      const pct = (saved / total) * 100;
      const bytes = v.checkpoint_bytes ?? p.checkpoint_bytes ?? 0;
      const line = t("progress.paused_upscale_line", { saved, total, size: formatBytesMB(bytes) });
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill paused" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(line)}</span>
            <span class="eta-muted">${escapeHtml(t("progress.paused_tag"))}</span>
          </div>
        </div>`;
    }

    if (v.status === "cancelled" && v.resumable) {
      const saved = Math.min(
        total,
        Number(
          v.analysis_resumable
            ? v.analysis_committed_frames ?? 0
            : v.committed_frames ?? 0
        )
      );
      const pct = (saved / total) * 100;
      const line = t("progress.cancelled_resumable_line", { saved, total });
      return `
        <div class="row-progress">
          <div class="prog-track"><div class="prog-fill cancelled" style="width:${pct.toFixed(1)}%;"></div></div>
          <div class="prog-meta tabular">
            <span>${escapeHtml(line)}</span>
            <span class="eta-muted">${escapeHtml(t("progress.interrupted_tag"))}</span>
          </div>
        </div>`;
    }

    return "";
  }

  function renderBottomBar() {
    const total = state.videos.length;
    const completed = state.videos.filter((v) => v.status === "completed").length;
    const analyzing = state.videos.filter((v) => v.status === "analyzing" || v.status === "queued_analyze").length;
    const running = state.videos.filter((v) => v.status === "running" || v.status === "queued_exec").length;
    const review = state.videos.filter((v) => v.status === "analyzed").length;
    const paused = state.videos.filter((v) => v.status === "paused" || v.status === "paused_analyze").length;
    const failed = state.videos.filter((v) => v.status === "failed").length;

    const hasImages = state.videos.some((v) => isImageItem(v));
    el("batchLabel").textContent = hasImages
      ? t("bottombar.done_items", { done: completed, total })
      : t("bottombar.done_videos", { done: completed, total });
    const pct = total === 0 ? 0 : (completed / total) * 100;
    el("batchFill").style.width = `${pct.toFixed(1)}%`;

    const parts = [];
    if (running) parts.push(t("bottombar.count_running", { count: running }));
    if (analyzing) parts.push(t("bottombar.count_checking", { count: analyzing }));
    if (review) parts.push(t("bottombar.count_review", { count: review }));
    if (paused) parts.push(t("bottombar.count_paused", { count: paused }));
    if (failed) parts.push(t("bottombar.count_failed", { count: failed }));
    el("batchCounts").textContent = parts.join(" · ");

    const pauseBtn = el("btnGlobalPause");
    const resumeBtn = el("btnGlobalResume");
    const cancelBtn = el("btnGlobalCancel");
    const hasActive = running > 0 || analyzing > 0;

    pauseBtn.classList.toggle("hidden", !hasActive);
    if (resumeBtn) {
      resumeBtn.classList.toggle("hidden", paused === 0);
      resumeBtn.disabled = paused === 0;
    }

    const cancellable = state.videos.filter((v) => v.status !== "completed" && v.status !== "cancelled").length;
    cancelBtn.disabled = cancellable === 0;
    el("btnClearCompleted").disabled = completed === 0;
  }

  // --- Review workbench navigation ---
  async function openReviewView(videoId) {
    const v = state.videos.find((x) => x.video_id === videoId);
    if (!v) return;
    if (
      !isStandaloneReviewWindow &&
      isDesktopMode &&
      hasNativeBridge() &&
      typeof window.pywebview.api.open_review_window === "function"
    ) {
      const ok = await desktopBridge.openReviewWindow(videoId, v.name || "");
      if (ok) {
        state.reviewingVideoIds.add(videoId);
        renderQueue();
        return;
      }
    }
    state.reviewVideoId = videoId;
    const wb = await ensureWorkbench();
    await wb.open(v);
  }

  // --- Cancel modal ---
  function openCancelModal(scope, videoId = null) {
    state.cancelModal = { scope, videoId };
    if (scope === "single") {
      const v = state.videos.find((x) => x.video_id === videoId);
      if (!v) return;
      el("cancelModalTitle").textContent = t("cancel.title_single", { name: v.name });
      el("cancelModalDesc").textContent = isVideoReviewing(videoId)
        ? t("cancel.desc_single_reviewing")
        : t("cancel.desc_single");
    } else {
      const unfinished = state.videos.filter((v) => v.status !== "completed").length;
      const done = state.videos.filter((v) => v.status === "completed").length;
      el("cancelModalTitle").textContent = t("cancel.title_all");
      el("cancelModalDesc").textContent = t("cancel.desc_all", { unfinished, done });
    }
    openModal("cancelModal");
  }

  el("btnConfirmCancel").addEventListener("click", async () => {
    const { scope, videoId } = state.cancelModal;
    closeModal("cancelModal");
    try {
      if (scope === "single" && videoId) {
        const v = state.videos.find((x) => x.video_id === videoId);
        const wasReviewing = isVideoReviewing(videoId);
        await api.cancelVideo(videoId);
        if (wasReviewing) {
          await desktopBridge.closeReviewWindow(videoId);
          state.reviewingVideoIds.delete(videoId);
          if (state.reviewVideoId === videoId) state.reviewVideoId = null;
        }
        state.videos = state.videos.filter((x) => x.video_id !== videoId);
        smoother.clear(videoId);
        renderQueue();
        toast(t("toast.cancelled_single", { name: v?.name || videoId }));
      } else {
        const removedIds = state.videos
          .filter((x) => x.status !== "completed")
          .map((x) => x.video_id);
        state.videos = state.videos.filter((x) => x.status === "completed");
        state.probingPlaceholders = [];
        for (const id of removedIds) {
          if (isVideoReviewing(id)) {
            desktopBridge.closeReviewWindow(id).catch(() => {});
            state.reviewingVideoIds.delete(id);
            if (state.reviewVideoId === id) state.reviewVideoId = null;
          }
          state.pausingIds.delete(id);
          smoother.clear(id);
        }
        renderQueue();
        try {
          const res = await api.cancelQueue();
          const skippedIds = Array.isArray(res?.skipped_completed_ids) ? res.skipped_completed_ids : [];
          const presentIds = new Set(state.videos.map((x) => x.video_id));
          if (skippedIds.some((id) => !presentIds.has(id))) {
            await refreshAll();
          }
          toast(t("toast.cancelled_all"));
        } catch (err) {
          await refreshAll();
          toast(t("toast.cancel_failed", { error: err.message }), "error");
        }
      }
    } catch (err) {
      toast(t("toast.cancel_failed", { error: err.message }), "error");
    }
  });

  // --- Silent hardware/model metadata loader ---
  async function loadSystemCapabilities() {
    try {
      state.systemCheck = await api.systemCheck(false);
      if (state.systemCheck?.app_version) {
        state.update.currentVersion = state.systemCheck.app_version;
        syncAppVersionUI();
      }
    setModelCatalog(state.systemCheck?.models);
      syncSettingsUI();
    } catch {
      // 静默回退到内置模型与编码器默认值
    }
  }

  // --- Activity Log Drawer ---
  function formatLogTime(isoStr) {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return String(isoStr || "").slice(11, 19) || "--:--:--";
    const pad = (n) => (n < 10 ? `0${n}` : String(n));
    const now = new Date();
    const sameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    if (sameDay) return hm;
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
  }

  async function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_) {}
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {}
    ta.remove();
    return ok;
  }

  function syncLogVideoFilterOptions() {
    const sel = el("logVideoFilter");
    const prev = state.logVideoFilter;
    const map = new Map();
    for (const item of state.logs) {
      if (item.video_id && !map.has(item.video_id)) {
        map.set(item.video_id, item.video_name || item.video_id);
      }
    }
    if (prev && !map.has(prev)) {
      const v = state.videos.find((x) => x.video_id === prev);
      map.set(prev, v?.name || prev);
    }
    const opts = [`<option value="">${escapeHtml(t("logs.video_all"))}</option>`];
    for (const [vid, name] of map.entries()) {
      const selected = vid === prev ? " selected" : "";
      opts.push(`<option value="${escapeHtml(vid)}"${selected}>${escapeHtml(name)}</option>`);
    }
    sel.innerHTML = opts.join("");
    sel.value = prev;
    syncCustomSelect(sel);
  }

  function getFilteredLogs() {
    return state.logs.filter((item) => {
      if (state.logLevelFilter === "warn_error" && item.level !== "warn" && item.level !== "error") {
        return false;
      }
      if (state.logVideoFilter && item.video_id !== state.logVideoFilter) {
        return false;
      }
      return true;
    });
  }

  function translateKeyWithFallback(key, params, fallback) {
    if (typeof key === "string" && key.length > 0) {
      const translated = t(key, params && typeof params === "object" ? params : null);
      if (translated !== key) return translated;
    }
    return fallback || "";
  }

  function resolveLogStage(item) {
    return translateKeyWithFallback(item?.stage_key, null, item?.stage || "");
  }

  function resolveLogMessage(item) {
    return translateKeyWithFallback(item?.message_key, item?.message_params, item?.message || "");
  }

  function resolveLogReason(item) {
    return translateKeyWithFallback(item?.reason_key, item?.reason_params, item?.reason || "");
  }

  function resolveVideoErrorStage(v) {
    return translateKeyWithFallback(v?.error_stage_key, null, v?.error_stage || "");
  }

  function resolveVideoErrorReason(v) {
    const resolved = translateKeyWithFallback(v?.error_reason_key, v?.error_reason_params, v?.error_reason || "");
    return resolved || v?.error || t("common.unknown_error");
  }

  function renderActivityLogs() {
    syncLogVideoFilterOptions();
    const list = el("activityLogList");
    const filtered = getFilteredLogs();
    el("logCountLabel").textContent = tPlural("logs.count", filtered.length);

    if (filtered.length === 0) {
      list.innerHTML = `<div class="drawer-empty">${escapeHtml(t("logs.empty"))}</div>`;
      return;
    }

    const visible = filtered.slice(0, MAX_RENDERED_LOGS);
    list.innerHTML = visible
      .map((item) => {
        const tsText = formatLogTime(item.ts);
        const stageText = resolveLogStage(item);
        const messageText = resolveLogMessage(item);
        const reasonResolved = resolveLogReason(item);
        const videoChip = item.video_id
          ? `<button type="button" class="log-video-chip" data-filter-video="${escapeHtml(item.video_id)}" title="${escapeHtml(t("logs.filter_video_title", { name: item.video_name || item.video_id }))}">${escapeHtml(item.video_name || item.video_id)}</button>`
          : item.video_name
          ? `<span class="log-video-chip" style="cursor:default" title="${escapeHtml(item.video_name)}">${escapeHtml(item.video_name)}</span>`
          : "";

        if (item.level === "error") {
          const stageHtml = stageText
            ? `<span class="log-stage-badge">${escapeHtml(stageText)}</span>`
            : `<span class="log-stage-badge">${escapeHtml(t("logs.failed_badge"))}</span>`;
          const reasonText = reasonResolved || messageText || t("status.failed");
          const detailBlock = item.detail
            ? `<details class="log-detail-box">
                 <summary>${escapeHtml(t("errorModal.detail_summary"))}</summary>
                 <pre class="log-detail-pre">${escapeHtml(item.detail)}</pre>
               </details>`
            : `<span></span>`;
          return `
            <article class="log-error-card" data-log-id="${escapeHtml(item.id)}">
              <div class="log-error-head">
                <div class="log-error-head-left">
                  <span class="log-ts tabular">${escapeHtml(tsText)}</span>
                  ${stageHtml}
                  ${videoChip}
                </div>
              </div>
              <div class="log-error-reason">${escapeHtml(reasonText)}</div>
              <div class="log-error-actions">
                ${detailBlock}
                <button type="button" class="btn btn-ghost log-copy-btn" data-copy-log="${escapeHtml(item.id)}">${escapeHtml(t("logs.copy_detail"))}</button>
              </div>
            </article>`;
        }

        const dotKind = item.level === "warn" ? "warn" : item.kind === "success" ? "success" : "info";
        const warnReason =
          item.level === "warn" && reasonResolved
            ? `<div class="log-warn-reason">${escapeHtml(reasonResolved)}</div>`
            : "";
        return `
          <div class="log-row ${item.level === "warn" ? "is-warn" : ""}" data-log-id="${escapeHtml(item.id)}">
            <div class="log-row-main">
              <span class="log-ts tabular">${escapeHtml(tsText)}</span>
              <span class="log-dot ${dotKind}"></span>
              <div class="log-content">${videoChip}${escapeHtml(messageText)}</div>
            </div>
            ${warnReason}
          </div>`;
      })
      .join("");
  }

  async function refreshActivityLogs() {
    try {
      const res = await api.getLogs({ limit: MAX_STORED_LOGS });
      state.logs = Array.isArray(res.items) ? res.items : [];
      if (res.log_dir) state.logDir = res.log_dir;
      renderActivityLogs();
    } catch (err) {
      toast(t("toast.load_logs_failed", { error: err.message }), "error");
    }
  }

  function clearDrawerSwitchTimer() {
    if (drawerSwitchTimer !== null) {
      clearTimeout(drawerSwitchTimer);
      drawerSwitchTimer = null;
    }
  }

  function updateDrawerBackdropAndButtons() {
    const anyOpen = state.logsOpen || state.settingsOpen;
    el("activityDrawerBackdrop")?.classList.toggle("open", anyOpen);
    el("btnActivityLogs")?.classList.toggle("active", state.logsOpen);
    el("btnSettings")?.classList.toggle("active", state.settingsOpen);
  }

  function showActivityDrawerImmediate({ videoId = null } = {}) {
    if (videoId !== null) {
      state.logVideoFilter = videoId;
    }
    state.logsOpen = true;
    el("logClearConfirm").classList.add("hidden");
    el("activityDrawer").classList.add("open");
    el("activityDrawer").setAttribute("aria-hidden", "false");
    updateDrawerBackdropAndButtons();
    renderActivityLogs();
    refreshActivityLogs();
  }

  function openActivityDrawer({ videoId = null } = {}) {
    clearDrawerSwitchTimer();
    if (state.settingsOpen) {
      hideSettingsDrawer({ keepBackdrop: true });
      drawerSwitchTimer = setTimeout(() => {
        drawerSwitchTimer = null;
        showActivityDrawerImmediate({ videoId });
      }, DRAWER_SWITCH_MS);
      return;
    }
    showActivityDrawerImmediate({ videoId });
  }

  function closeActivityDrawer({ keepBackdrop = false } = {}) {
    clearDrawerSwitchTimer();
    closeAllCustomSelects();
    if (!state.logsOpen) {
      if (!keepBackdrop) updateDrawerBackdropAndButtons();
      return;
    }
    state.logsOpen = false;
    el("logClearConfirm").classList.add("hidden");
    el("activityDrawer").classList.remove("open");
    el("activityDrawer").setAttribute("aria-hidden", "true");
    if (keepBackdrop) {
      el("btnActivityLogs")?.classList.remove("active");
    } else {
      updateDrawerBackdropAndButtons();
    }
  }

  function renderLanguageOptions() {
    const sel = el("settingLanguage");
    if (!sel) return;
    sel.innerHTML = SUPPORTED_LANGUAGES.map(
      (lang) => `<option value="${escapeHtml(lang.code)}">${escapeHtml(lang.label)}</option>`
    ).join("");
    syncCustomSelect(sel);
  }

  function updateAfterCompleteHint(action) {
    const hint = el("settingAfterCompleteHint");
    if (!hint) return;
    hint.classList.toggle("hidden", action !== "sleep" && action !== "shutdown");
  }

  function vulkanDeviceTypeLabel(dev) {
    if (!dev) return "Vulkan";
    if (dev.is_discrete) return t("settings.device_discrete");
    if (dev.is_integrated) return t("settings.device_integrated");
    return dev.type || "Vulkan";
  }

  function renderDeviceSettingsUI() {
    const sel = el("settingDevice");
    const statusEl = el("settingDeviceStatus");
    const hintEl = el("settingDeviceHint");
    const cfg = state.config || {};
    const sys = state.systemCheck;
    const devs = Array.isArray(sys?.vulkan_devices) ? sys.vulkan_devices : [];
    const cfgDevice = cfg.device === null || cfg.device === undefined || cfg.device === "auto" ? null : Number(cfg.device);

    if (sel) {
      const options = [`<option value="auto">${escapeHtml(t("settings.device_auto"))}</option>`];
      for (const d of devs) {
        const label = `[${d.index}] ${d.name} (${vulkanDeviceTypeLabel(d)})`;
        options.push(`<option value="${escapeHtml(d.index)}">${escapeHtml(label)}</option>`);
      }
      if (
        cfgDevice !== null &&
        Number.isInteger(cfgDevice) &&
        !devs.some((d) => Number(d.index) === cfgDevice)
      ) {
        const staleLabel = sys?.device_warning
          ? t("settings.device_stale_unavailable", { index: cfgDevice })
          : t("settings.device_stale_saved", { index: cfgDevice });
        options.push(`<option value="${escapeHtml(cfgDevice)}">${escapeHtml(staleLabel)}</option>`);
      }
      sel.innerHTML = options.join("");
      sel.value = cfgDevice !== null && Number.isInteger(cfgDevice) ? String(cfgDevice) : "auto";
      syncCustomSelect(sel);
    }

    const effective =
      (cfgDevice !== null && devs.find((d) => Number(d.index) === cfgDevice)) ||
      sys?.selected_device ||
      devs.find((d) => d.selected) ||
      null;

    if (statusEl) {
      const parts = [];
      if (effective) {
        parts.push(
          t("settings.device_active", {
            index: effective.index,
            name: effective.name,
            type: vulkanDeviceTypeLabel(effective),
          })
        );
      } else if (Array.isArray(sys?.gpus) && sys.gpus.length > 0 && sys.gpus[0]?.name) {
        parts.push(t("settings.device_current_gpu", { name: sys.gpus[0].name }));
      } else if (sys?.video2x?.available === false && sys.video2x.error) {
        parts.push(String(sys.video2x.error));
      }
      if (sys && sys.encoders?.h264_nvenc?.available === false) {
        parts.push(t("settings.device_no_nvenc"));
      }
      if (parts.length > 0) {
        statusEl.textContent = parts.join(" · ");
        statusEl.classList.remove("hidden");
      } else {
        statusEl.textContent = "";
        statusEl.classList.add("hidden");
      }
    }

    if (hintEl) {
      if (sys?.device_warning) {
        hintEl.textContent = String(sys.device_warning);
        hintEl.classList.remove("hidden");
      } else if (effective?.is_integrated) {
        hintEl.textContent = t("settings.device_integrated_warn");
        hintEl.classList.remove("hidden");
      } else {
        hintEl.textContent = "";
        hintEl.classList.add("hidden");
      }
    }
  }

  function syncSettingsUI() {
    const cfg = state.config || {};
    const preventEl = el("settingPreventSleep");
    const afterEl = el("settingAfterComplete");
    const langEl = el("settingLanguage");
    if (langEl && langEl.options.length !== SUPPORTED_LANGUAGES.length) {
      renderLanguageOptions();
    }
    if (preventEl) preventEl.checked = Boolean(cfg.prevent_sleep);
    renderDeviceSettingsUI();
    const action = AFTER_COMPLETE_KEYS[cfg.after_complete_action] ? cfg.after_complete_action : "none";
    if (afterEl) afterEl.value = action;
    updateAfterCompleteHint(action);
    const langCode = normalizeLanguage(cfg.language);
    if (langEl) langEl.value = langCode;
    if (afterEl) syncCustomSelect(afterEl);
    if (langEl) syncCustomSelect(langEl);
    updateTempDirControls();
  }

  function hasTempDirBlockingTasks() {
    return state.videos.some((v) =>
      ["running", "queued_exec", "analyzing", "queued_analyze", "recalculating"].includes(v.status)
    );
  }

  function updateTempDirControls() {
    const cfg = state.config || {};
    const pathEl = el("settingTempDirPath");
    const pickBtn = el("btnPickTempDir");
    const resetBtn = el("btnResetTempDir");
    const hintEl = el("settingTempDirHint");
    const customDir = cfg.temp_dir ? String(cfg.temp_dir) : "";
    const defaultDir = cfg.default_temp_dir ? String(cfg.default_temp_dir) : "";
    const displayDir = customDir || defaultDir || "—";
    if (pathEl) {
      pathEl.textContent = customDir ? displayDir : `${displayDir} (${t("settings.temp_dir_default_tag")})`;
      pathEl.title = displayDir;
    }
    const blocked = hasTempDirBlockingTasks();
    if (pickBtn) pickBtn.disabled = blocked;
    if (resetBtn) resetBtn.disabled = blocked || !customDir;
    if (hintEl) hintEl.classList.toggle("hidden", !blocked);
  }

  function showSettingsDrawerImmediate() {
    syncSettingsUI();
    state.settingsOpen = true;
    el("settingsDrawer").classList.add("open");
    el("settingsDrawer").setAttribute("aria-hidden", "false");
    updateDrawerBackdropAndButtons();
  }

  function openSettingsDrawer() {
    clearDrawerSwitchTimer();
    if (state.logsOpen) {
      closeActivityDrawer({ keepBackdrop: true });
      drawerSwitchTimer = setTimeout(() => {
        drawerSwitchTimer = null;
        showSettingsDrawerImmediate();
      }, DRAWER_SWITCH_MS);
      return;
    }
    showSettingsDrawerImmediate();
  }

  function hideSettingsDrawer({ keepBackdrop = false } = {}) {
    closeAllCustomSelects();
    if (!state.settingsOpen) {
      if (!keepBackdrop) updateDrawerBackdropAndButtons();
      return;
    }
    state.settingsOpen = false;
    el("settingsDrawer").classList.remove("open");
    el("settingsDrawer").setAttribute("aria-hidden", "true");
    if (keepBackdrop) {
      el("btnSettings")?.classList.remove("active");
    } else {
      updateDrawerBackdropAndButtons();
    }
  }

  function closeSettingsDrawer() {
    clearDrawerSwitchTimer();
    hideSettingsDrawer({ keepBackdrop: false });
    setTimeout(() => maybeShowPendingUpdateModal(), 80);
  }

  function closeAllDrawers() {
    clearDrawerSwitchTimer();
    closeActivityDrawer({ keepBackdrop: false });
    hideSettingsDrawer({ keepBackdrop: false });
    setTimeout(() => maybeShowPendingUpdateModal(), 80);
  }

  async function saveSettingPatch(patch) {
    try {
      const saved = await api.patchConfig(patch);
      state.config = saved;
      syncSettingsUI();
      return saved;
    } catch (err) {
      syncSettingsUI();
      toast(t("toast.save_settings_failed", { error: err.message }), "error");
      return null;
    }
  }

  renderLanguageOptions();
  el("settingPreventSleep")?.addEventListener("change", (e) => {
    saveSettingPatch({ prevent_sleep: Boolean(e.target.checked) });
  });
  el("settingDevice")?.addEventListener("change", async (e) => {
    const raw = String(e.target.value || "auto");
    const device = raw === "auto" ? "auto" : Number(raw);
    await saveSettingPatch({ device });
    await loadSystemCapabilities();
  });
  el("settingAfterComplete")?.addEventListener("change", (e) => {
    const val = String(e.target.value || "none");
    updateAfterCompleteHint(val);
    saveSettingPatch({ after_complete_action: val });
  });
  el("settingLanguage")?.addEventListener("change", async (e) => {
    const nextLang = normalizeLanguage(e.target.value || DEFAULT_LANGUAGE);
    await applyAppLanguage(nextLang, { persistStorage: true, notifyDesktop: true });
    await saveSettingPatch({ language: nextLang });
  });
  el("btnPickTempDir")?.addEventListener("click", async () => {
    if (hasTempDirBlockingTasks()) return;
    if (!hasNativeBridge()) {
      toast(t("toast.temp_dir_desktop_only"), "info");
      return;
    }
    const picked = await desktopBridge.pickTempDir();
    if (!picked) return;
    const saved = await saveSettingPatch({ temp_dir: String(picked) });
    if (saved) toast(t("toast.temp_dir_saved"), "success");
  });
  el("btnResetTempDir")?.addEventListener("click", async () => {
    if (hasTempDirBlockingTasks()) return;
    const saved = await saveSettingPatch({ temp_dir: null });
    if (saved) toast(t("toast.temp_dir_reset"), "success");
  });

  el("btnActivityLogs").addEventListener("click", () => {
    if (state.logsOpen) closeActivityDrawer();
    else openActivityDrawer();
  });
  el("btnSettings")?.addEventListener("click", () => {
    if (state.settingsOpen) closeSettingsDrawer();
    else openSettingsDrawer();
  });
  el("btnCloseDrawer").addEventListener("click", () => closeActivityDrawer());
  el("btnCloseSettingsDrawer")?.addEventListener("click", closeSettingsDrawer);
  el("activityDrawerBackdrop").addEventListener("click", closeAllDrawers);

  // --- After-complete 60s countdown modal ---
  function stopAfterCompleteCountdown({ close = true } = {}) {
    if (state.afterComplete.timer !== null) {
      clearInterval(state.afterComplete.timer);
      state.afterComplete.timer = null;
    }
    state.afterComplete.open = false;
    state.afterComplete.action = null;
    state.afterComplete.token = null;
    state.afterComplete.remaining = 0;
    if (close) closeModal("afterCompleteModal");
  }

  async function executeAfterCompleteNow(action, token) {
    try {
      const res = hasNativeBridge()
        ? await desktopBridge.executeAfterCompleteAction(action, token)
        : await api.executeAfterComplete(action, token);
      if (res && res.ok === false && !res.cancelled) {
        toast(
          t("toast.after_complete_failed", {
            action: getAfterCompleteLabel(action),
            error: res.error || t("common.unknown_error"),
          }),
          "error"
        );
      }
    } catch (err) {
      toast(
        t("toast.after_complete_failed", {
          action: getAfterCompleteLabel(action),
          error: err.message,
        }),
        "error"
      );
    }
  }

  function startAfterCompleteCountdown({ action, countdown_s = 60, token = null } = {}) {
    if (!["exit", "sleep", "shutdown"].includes(action)) return;
    stopAfterCompleteCountdown({ close: false });
    const seconds = Math.max(1, Math.round(Number(countdown_s) || 60));
    state.afterComplete.open = true;
    state.afterComplete.action = action;
    state.afterComplete.token = token;
    state.afterComplete.remaining = seconds;
    const secEl = el("afterCompleteSeconds");
    const labelEl = el("afterCompleteActionLabel");
    if (secEl) secEl.textContent = String(seconds);
    if (labelEl) labelEl.textContent = getAfterCompleteLabel(action);
    openModal("afterCompleteModal");
    state.afterComplete.timer = setInterval(() => {
      if (!state.afterComplete.open) {
        stopAfterCompleteCountdown({ close: false });
        return;
      }
      state.afterComplete.remaining -= 1;
      if (secEl) secEl.textContent = String(Math.max(0, state.afterComplete.remaining));
      if (state.afterComplete.remaining <= 0) {
        const execAction = state.afterComplete.action;
        const execToken = state.afterComplete.token;
        stopAfterCompleteCountdown({ close: true });
        executeAfterCompleteNow(execAction, execToken);
      }
    }, 1000);
  }

  async function cancelAfterCompleteCountdown() {
    if (!state.afterComplete.open) return;
    stopAfterCompleteCountdown({ close: true });
    try {
      await api.cancelAfterComplete();
    } catch (_) {}
  }

  el("btnCancelAfterComplete")?.addEventListener("click", cancelAfterCompleteCountdown);
  el("btnCloseAfterComplete")?.addEventListener("click", cancelAfterCompleteCountdown);

  // --- In-app updater ---
  function parseSemverLoose(raw) {
    if (typeof raw !== "string") return null;
    const m = raw.trim().match(/^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/);
    if (!m) return null;
    return {
      major: Number(m[1]),
      minor: Number(m[2]),
      patch: Number(m[3]),
      pre: m[4] ? m[4].split(".") : [],
    };
  }

  function compareSemver(a, b) {
    const va = parseSemverLoose(a);
    const vb = parseSemverLoose(b);
    if (!va || !vb) return 0;
    for (const k of ["major", "minor", "patch"]) {
      if (va[k] !== vb[k]) return va[k] < vb[k] ? -1 : 1;
    }
    if (!va.pre.length && !vb.pre.length) return 0;
    if (!va.pre.length) return 1;
    if (!vb.pre.length) return -1;
    const len = Math.max(va.pre.length, vb.pre.length);
    for (let i = 0; i < len; i++) {
      if (i >= va.pre.length) return -1;
      if (i >= vb.pre.length) return 1;
      const sa = va.pre[i];
      const sb = vb.pre[i];
      const na = /^\d+$/.test(sa);
      const nb = /^\d+$/.test(sb);
      if (na && nb) {
        const diff = Number(sa) - Number(sb);
        if (diff !== 0) return diff < 0 ? -1 : 1;
      } else if (na !== nb) {
        return na ? -1 : 1;
      } else if (sa !== sb) {
        return sa < sb ? -1 : 1;
      }
    }
    return 0;
  }

  function syncAppVersionUI() {
    const badge = el("settingAppVersion");
    if (!badge) return;
    const ver = state.update.currentVersion || state.systemCheck?.app_version || "";
    if (ver) {
      badge.textContent = ver.startsWith("v") ? ver : `v${ver}`;
    }
  }

  function formatSpeedBytes(bps) {
    const v = Number(bps);
    if (!Number.isFinite(v) || v <= 0) return "";
    if (v >= 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(1)} MB/s`;
    return `${Math.max(1, Math.round(v / 1024))} KB/s`;
  }

  function mapUpdateErrorText(code, fallbackMsg = "") {
    const map = {
      unconfigured: "update.toast_unconfigured",
      dir_not_writable: "update.err_dir_not_writable",
      active_tasks: "update.err_active_tasks",
      verify_failed: "update.err_verify_failed",
      selftest_failed: "update.err_selftest_failed",
      download_failed: "update.err_download_failed",
      network_error: "update.err_network",
      extract_failed: "update.err_extract_failed",
      manifest_invalid: "update.err_manifest_invalid",
      apply_failed: "update.err_apply_failed",
      unsupported_platform: "update.err_unsupported_platform",
    };
    const key = map[code];
    if (key) return t(key);
    return fallbackMsg || t("update.err_generic");
  }

  function canShowAutoUpdatePrompt() {
    if (isStandaloneReviewWindow) return false;
    if (state.reviewVideoId) return false;
    if (state.settingsOpen || state.logsOpen) return false;
    if (document.querySelector(".modal-backdrop.open")) return false;
    return true;
  }

  function maybeShowPendingUpdateModal() {
    if (!state.update.pendingAutoResult) return;
    if (!canShowAutoUpdatePrompt()) return;
    const pending = state.update.pendingAutoResult;
    state.update.pendingAutoResult = null;
    openUpdateConfirmModal(pending);
  }

  let updateDotsTimer = null;
  let updateDotsBase = "";
  let updateDotsStep = 0;

  function stopUpdateStatusDots() {
    if (updateDotsTimer !== null) {
      clearInterval(updateDotsTimer);
      updateDotsTimer = null;
    }
    updateDotsBase = "";
    updateDotsStep = 0;
  }

  function setUpdateStatusAnimated(rawText, animate = true) {
    const statusEl = el("updateStatusText");
    if (!statusEl) return;
    if (!animate) {
      stopUpdateStatusDots();
      statusEl.textContent = rawText;
      return;
    }
    const base = String(rawText || "").replace(/(?:\u2026|\.{1,3})\s*$/, "");
    if (updateDotsTimer !== null && updateDotsBase === base) {
      return;
    }
    stopUpdateStatusDots();
    updateDotsBase = base;
    updateDotsStep = 1;
    statusEl.textContent = `${base}.`;
    updateDotsTimer = setInterval(() => {
      const node = el("updateStatusText");
      if (!node || !el("updateModal")?.classList.contains("open")) {
        stopUpdateStatusDots();
        return;
      }
      updateDotsStep = (updateDotsStep % 3) + 1;
      node.textContent = `${updateDotsBase}${".".repeat(updateDotsStep)}`;
    }, 420);
  }

  function openUpdateConfirmModal(result) {
    if (!result || !result.manifest) return;
    stopUpdateStatusDots();
    state.update.activeResult = result;
    state.update.phase = "available";
    state.update.applying = false;

    const curVer = result.current_version || state.update.currentVersion || "1.0.0";
    const newVer = result.latest_version || result.manifest.version || "";
    el("updateModalTitle").textContent = t("update.title_available");
    el("updateCurrentVer").textContent = `v${curVer}`;
    el("updateTargetVer").textContent = `v${newVer}`;
    el("updatePackageSize").textContent = formatBytesMB(result.manifest.size || 0);

    const notesEl = el("updateNotesBox");
    const notesText = String(result.manifest.notes || "").trim();
    if (notesText) {
      notesEl.textContent = notesText;
      notesEl.classList.remove("hidden");
    } else {
      notesEl.textContent = "";
      notesEl.classList.add("hidden");
    }

    el("btnCloseUpdateModal")?.classList.remove("hidden");
    el("updateConfirmSection").classList.remove("hidden");
    el("updateProgressSection").classList.add("hidden");
    el("updateErrorBox").classList.add("hidden");
    openModal("updateModal");
  }

  function showUpdateProgressView() {
    el("updateModalTitle").textContent = t("update.title_updating");
    el("updateConfirmSection").classList.add("hidden");
    el("updateProgressSection").classList.remove("hidden");
    el("updateErrorBox").classList.add("hidden");
    el("btnUpdateErrorClose").classList.add("hidden");
    el("btnUpdateRetry").classList.add("hidden");
    el("btnUpdateCancel").classList.remove("hidden");
    el("btnUpdateCancel").disabled = false;
    el("btnCloseUpdateModal")?.classList.add("hidden");
    if (!el("updateModal").classList.contains("open")) {
      openModal("updateModal");
    }
  }

  function showUpdateErrorInModal(code, message, detail = "") {
    state.update.phase = "error";
    state.update.applying = false;
    showUpdateProgressView();
    setUpdateStatusAnimated(t("update.stage_failed"), false);
    const fill = el("updateProgressFill");
    fill.classList.remove("is-indeterminate");
    el("updateProgressMeta").textContent = "";
    el("updateErrorMsg").textContent = mapUpdateErrorText(code, message);
    const detailWrap = el("updateErrorDetailWrap");
    const detailPre = el("updateErrorDetail");
    if (detail) {
      detailPre.textContent = String(detail);
      detailWrap.classList.remove("hidden");
    } else {
      detailPre.textContent = "";
      detailWrap.classList.add("hidden");
    }
    el("updateErrorBox").classList.remove("hidden");
    el("btnUpdateCancel").classList.add("hidden");
    el("btnUpdateErrorClose").classList.remove("hidden");
    el("btnUpdateRetry").classList.remove("hidden");
    el("btnCloseUpdateModal")?.classList.remove("hidden");
  }

  async function triggerApplyUpdateAndRestart() {
    if (state.update.applying) return;
    state.update.applying = true;
    setUpdateStatusAnimated(t("update.stage_restarting"), true);
    el("updateProgressMeta").textContent = "";
    el("btnUpdateCancel").classList.add("hidden");
    const fill = el("updateProgressFill");
    fill.classList.add("is-indeterminate");
    try {
      const res = hasNativeBridge()
        ? await desktopBridge.applyUpdateAndRestart()
        : await api.applyUpdate();
      if (res && res.ok === false) {
        showUpdateErrorInModal(res.code || "apply_failed", res.error || "", res.detail || "");
      }
    } catch (err) {
      showUpdateErrorInModal(err.code || "apply_failed", err.message || "", err.detail || "");
    }
  }

  function renderUpdateProgress(snap) {
    if (!snap || !snap.phase) return;
    state.update.phase = snap.phase;
    if (snap.phase === "cancelled") {
      stopUpdateStatusDots();
      if (el("updateModal")?.classList.contains("open")) {
        closeModal("updateModal");
      }
      return;
    }
    if (snap.phase === "error") {
      showUpdateErrorInModal(snap.error_code || "unknown_error", "", snap.error_detail || "");
      return;
    }
    if (!["downloading", "verifying", "staging", "ready_to_restart", "applying"].includes(snap.phase)) {
      return;
    }

    showUpdateProgressView();
    const statusEl = el("updateStatusText");
    const fillEl = el("updateProgressFill");
    const metaEl = el("updateProgressMeta");
    const cancelBtn = el("btnUpdateCancel");

    if (snap.phase === "downloading") {
      setUpdateStatusAnimated(t("update.stage_downloading"), true);
      fillEl.classList.remove("is-indeterminate");
      const pct = Math.max(0, Math.min(100, Number(snap.percent) || 0));
      fillEl.style.width = `${pct.toFixed(1)}%`;
      const parts = [
        `${Math.round(pct)}%`,
        `${formatBytesMB(snap.downloaded_bytes || 0)} / ${formatBytesMB(snap.total_bytes || 0)}`,
      ];
      const spd = formatSpeedBytes(snap.speed_bps);
      if (spd) parts.push(spd);
      if (snap.eta_s != null && Number.isFinite(Number(snap.eta_s)) && Number(snap.eta_s) > 0) {
        parts.push(t("progress.eta_remaining", { eta: formatEta(Number(snap.eta_s)) }));
      }
      metaEl.textContent = parts.join(" · ");
      cancelBtn.classList.remove("hidden");
      return;
    }

    if (snap.phase === "staging") {
      setUpdateStatusAnimated(t("update.stage_selftest"), true);
      const pct = Math.max(0, Math.min(100, Number(snap.percent) || 0));
      fillEl.classList.remove("is-indeterminate");
      fillEl.style.width = `${pct.toFixed(1)}%`;
      const stepMap = {
        extracting: "update.step_extracting",
        unpacking: "update.step_unpacking",
        core_modules: "update.step_core_modules",
        webview_runtime: "update.step_webview_runtime",
        starting_service: "update.step_starting_service",
        done: "update.step_done",
      };
      let stepText = "";
      if (snap.stage_step === "checking_assets" && snap.stage_done != null && snap.stage_total != null) {
        stepText = t("update.step_checking_assets", {
          done: snap.stage_done,
          total: snap.stage_total,
        });
      } else if (snap.stage_step && stepMap[snap.stage_step]) {
        stepText = t(stepMap[snap.stage_step]);
      }
      metaEl.textContent = stepText ? `${Math.round(pct)}% · ${stepText}` : `${Math.round(pct)}%`;
      cancelBtn.classList.remove("hidden");
      return;
    }

    fillEl.classList.add("is-indeterminate");
    metaEl.textContent = "";
    if (snap.phase === "verifying") {
      setUpdateStatusAnimated(t("update.stage_verifying"), true);
      cancelBtn.classList.remove("hidden");
    } else if (snap.phase === "ready_to_restart") {
      setUpdateStatusAnimated(t("update.stage_restarting"), true);
      cancelBtn.classList.add("hidden");
      setTimeout(() => triggerApplyUpdateAndRestart(), 260);
    } else if (snap.phase === "applying") {
      setUpdateStatusAnimated(t("update.stage_restarting"), true);
      cancelBtn.classList.add("hidden");
    }
  }

  async function runUpdateCheck(mode = "manual") {
    if (state.update.checking) return;
    state.update.checking = true;
    const btn = el("btnCheckUpdate");
    if (mode === "manual" && btn) {
      btn.disabled = true;
      btn.textContent = t("settings.checking_update");
    }
    try {
      const res = await api.checkUpdate(mode);
      if (res?.current_version) {
        state.update.currentVersion = res.current_version;
        syncAppVersionUI();
      }
      if (mode === "manual") {
        if (res.status === "unconfigured") {
          toast(t("update.toast_unconfigured"));
        } else if (res.status === "up_to_date") {
          toast(t("update.toast_up_to_date"));
        } else if (res.status === "update_available") {
          closeSettingsDrawer();
          openUpdateConfirmModal(res);
        } else {
          toast(mapUpdateErrorText(res.error_code), "error");
        }
      } else if (res.status === "update_available" && res.should_prompt) {
        state.update.pendingAutoResult = res;
        maybeShowPendingUpdateModal();
      }
    } catch (err) {
      if (mode === "manual") {
        toast(mapUpdateErrorText(err.code, err.message), "error");
      }
    } finally {
      state.update.checking = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = t("settings.check_update");
      }
    }
  }

  async function startUpdateDownloadFlow() {
    const targetVer = state.update.activeResult?.latest_version || state.update.activeResult?.manifest?.version || null;
    const savedSkipped = state.config?.skipped_update_version || null;
    if (targetVer && savedSkipped && compareSemver(savedSkipped, targetVer) <= 0) {
      try {
        const saved = await api.patchConfig({ skipped_update_version: null });
        state.config = saved;
      } catch (_) {}
    }

    showUpdateProgressView();
    setUpdateStatusAnimated(t("update.stage_downloading"), true);
    const fill = el("updateProgressFill");
    fill.classList.remove("is-indeterminate");
    fill.style.width = "0%";
    el("updateProgressMeta").textContent = "";

    try {
      const snap = await api.startUpdate();
      renderUpdateProgress(snap);
    } catch (err) {
      showUpdateErrorInModal(err.code || "download_failed", err.message || "", err.detail || "");
    }
  }

  el("btnCheckUpdate")?.addEventListener("click", () => runUpdateCheck("manual"));
  el("btnCloseUpdateModal")?.addEventListener("click", () => {
    if (["downloading", "verifying", "staging", "applying"].includes(state.update.phase)) return;
    closeModal("updateModal");
  });
  el("btnUpdateLater")?.addEventListener("click", () => closeModal("updateModal"));
  el("btnUpdateSkip")?.addEventListener("click", async () => {
    const targetVer = state.update.activeResult?.latest_version || state.update.activeResult?.manifest?.version;
    closeModal("updateModal");
    if (!targetVer) return;
    try {
      const saved = await api.patchConfig({ skipped_update_version: targetVer });
      state.config = saved;
      toast(t("update.toast_skipped", { version: `v${targetVer}` }));
    } catch (err) {
      toast(t("toast.save_settings_failed", { error: err.message }), "error");
    }
  });
  el("btnUpdateNow")?.addEventListener("click", () => startUpdateDownloadFlow());
  el("btnUpdateRetry")?.addEventListener("click", () => startUpdateDownloadFlow());
  el("btnUpdateErrorClose")?.addEventListener("click", () => closeModal("updateModal"));
  el("btnUpdateCancel")?.addEventListener("click", async () => {
    stopUpdateStatusDots();
    const btn = el("btnUpdateCancel");
    if (btn) btn.disabled = true;
    try {
      await api.cancelUpdate();
    } catch (_) {}
    closeModal("updateModal");
    toast(t("update.toast_cancelled"));
  });

  document.querySelectorAll("#logLevelFilter .drawer-seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#logLevelFilter .drawer-seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.logLevelFilter = btn.dataset.level || "all";
      renderActivityLogs();
    });
  });

  el("logVideoFilter").addEventListener("change", (e) => {
    state.logVideoFilter = e.target.value || "";
    renderActivityLogs();
  });

  el("btnClearLogs").addEventListener("click", () => {
    el("logClearConfirm").classList.toggle("hidden");
  });
  el("btnClearLogsCancel").addEventListener("click", () => {
    el("logClearConfirm").classList.add("hidden");
  });
  el("btnClearLogsConfirm").addEventListener("click", async () => {
    el("logClearConfirm").classList.add("hidden");
    try {
      await api.clearLogs();
      state.logs = [];
      state.logVideoFilter = "";
      renderActivityLogs();
      toast(t("toast.logs_cleared"));
    } catch (err) {
      toast(t("toast.logs_clear_failed", { error: err.message }), "error");
    }
  });

  el("activityLogList").addEventListener("click", async (e) => {
    const chip = e.target.closest("[data-filter-video]");
    if (chip) {
      state.logVideoFilter = chip.dataset.filterVideo || "";
      renderActivityLogs();
      return;
    }
    const copyBtn = e.target.closest("[data-copy-log]");
    if (copyBtn) {
      const targetId = String(copyBtn.dataset.copyLog);
      const item = state.logs.find((x) => String(x.id) === targetId);
      if (!item) return;
      const stageText = resolveLogStage(item);
      const messageText = resolveLogMessage(item);
      const reasonText = resolveLogReason(item);
      const lines = [
        t("logs.copy_time", { ts: item.ts }),
        item.video_name ? t("logs.copy_video", { name: item.video_name }) : "",
        stageText ? t("logs.copy_stage", { stage: stageText }) : "",
        t("logs.copy_summary", { message: messageText }),
        reasonText ? t("logs.copy_reason", { reason: reasonText }) : "",
        item.detail ? `${t("logs.copy_detail_head")}\n${item.detail}` : "",
      ].filter(Boolean);
      const ok = await copyText(lines.join("\n"));
      toast(ok ? t("toast.copied_error") : t("toast.copy_failed"), ok ? "info" : "error");
    }
  });

  el("btnOpenLogsDir").addEventListener("click", async () => {
    if (hasNativeBridge()) {
      const ok = await desktopBridge.openLogsDir();
      if (!ok && state.logDir) {
        const copied = await copyText(state.logDir);
        toast(
          copied
            ? t("toast.open_log_dir_copied", { dir: state.logDir })
            : t("toast.log_dir_path", { dir: state.logDir })
        );
      }
      return;
    }
    const dir = state.logDir;
    if (!dir) {
      await refreshActivityLogs();
    }
    const finalDir = state.logDir || "data/logs";
    const copied = await copyText(finalDir);
    toast(copied ? t("toast.log_dir_copied", { dir: finalDir }) : t("toast.log_dir_path", { dir: finalDir }));
  });

  // 仅在活动日志/设置抽屉或说明/倒计时弹窗打开时捕获 Esc 关闭，避免影响复查页快捷键
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (hasOpenCustomSelect()) {
      e.preventDefault();
      e.stopPropagation();
      closeAllCustomSelects({ returnFocus: true });
      return;
    }
    if (state.afterComplete.open || el("afterCompleteModal")?.classList.contains("open")) {
      e.preventDefault();
      e.stopPropagation();
      cancelAfterCompleteCountdown();
      return;
    }
    if (el("skipReviewHelpModal")?.classList.contains("open")) {
      e.preventDefault();
      e.stopPropagation();
      closeModal("skipReviewHelpModal");
      return;
    }
    if (el("tempDirHelpModal")?.classList.contains("open")) {
      e.preventDefault();
      e.stopPropagation();
      closeModal("tempDirHelpModal");
      return;
    }
    if (el("thresholdHelpModal")?.classList.contains("open")) {
      e.preventDefault();
      e.stopPropagation();
      closeModal("thresholdHelpModal");
      return;
    }
    if (el("updateModal")?.classList.contains("open")) {
      if (!["downloading", "verifying", "staging", "applying"].includes(state.update.phase)) {
        e.preventDefault();
        e.stopPropagation();
        closeModal("updateModal");
      }
      return;
    }
    if (state.logsOpen || state.settingsOpen) {
      e.preventDefault();
      e.stopPropagation();
      closeAllDrawers();
    }
  }, true);

  // --- Add video/folder triggers ---
  async function triggerPickVideos() {
    if (hasNativeBridge()) {
      const paths = await desktopBridge.pickVideos();
      if (paths && paths.length) {
        const imageCount = paths.filter((p) => isImagePath(p)).length;
        const videoCount = paths.length - imageCount;
        openPresetModal({
          mode: "add",
          paths,
          meta: { videoCount, imageCount, folderCount: 0, folderVideoCount: 0 },
        });
      }
    } else {
      state.manualNextAction = "add";
      el("manualPathsInput").value = "";
      openModal("manualPathModal");
    }
  }

  async function triggerPickFolder() {
    if (hasNativeBridge()) {
      const folder = await desktopBridge.pickFolder();
      if (folder) {
        openPresetModal({
          mode: "add",
          paths: [folder],
          meta: { videoCount: 0, folderCount: 1, folderVideoCount: null },
        });
      }
    } else {
      state.manualNextAction = "add";
      el("manualPathsInput").value = "";
      openModal("manualPathModal");
    }
  }

  el("btnAddVideo").addEventListener("click", triggerPickVideos);
  el("btnManualPathsConfirm").addEventListener("click", () => {
    const raw = el("manualPathsInput").value
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    closeModal("manualPathModal");
    if (raw.length) openPresetModal({ mode: "add", paths: raw });
  });

  // --- File drag overlay controller (watchdog-driven, zero Python dragover IPC) ---
  function isFileDrag(e) {
    const types = e?.dataTransfer?.types;
    if (!types) return false;
    return Array.from(types).includes("Files");
  }

  function isOutsideViewport(e) {
    if (!e) return true;
    const x = e.clientX;
    const y = e.clientY;
    if (x <= 0 || y <= 0 || x >= window.innerWidth || y >= window.innerHeight) {
      return true;
    }
    return !e.relatedTarget;
  }

  function isDropOverlayActive() {
    return el("dropOverlay").classList.contains("active");
  }

  function canAcceptFileDrop() {
    if (drag.active || drag.pending || drag.landing) return false;
    if (state.reviewVideoId) return false;
    if (document.body.classList.contains("review-mode")) return false;
    const reviewView = el("reviewView");
    if (reviewView && reviewView.classList.contains("active")) return false;
    if (document.querySelector(".modal-backdrop.open")) return false;
    return true;
  }

  function clearDropOverlay() {
    if (dragWatchdogTimer !== null) {
      clearTimeout(dragWatchdogTimer);
      dragWatchdogTimer = null;
    }
    const overlay = el("dropOverlay");
    if (overlay.classList.contains("active")) {
      overlay.classList.remove("active");
    }
  }

  function touchDropOverlay() {
    const overlay = el("dropOverlay");
    if (!overlay.classList.contains("active")) {
      overlay.classList.add("active");
    }
    if (dragWatchdogTimer !== null) {
      clearTimeout(dragWatchdogTimer);
    }
    dragWatchdogTimer = setTimeout(clearDropOverlay, DRAG_WATCHDOG_MS);
  }

  function normalizePathForCompare(rawPath) {
    let s = String(rawPath ?? "").trim().replace(/\\/g, "/");
    if (s.length > 3 || !/^[a-zA-Z]:\/$/.test(s)) {
      s = s.replace(/\/+$/, "");
    }
    if (/^[a-zA-Z]:\//.test(s) || document.body.classList.contains("is-desktop")) {
      s = s.toLowerCase();
    }
    return s;
  }

  function getFileExtension(pathStr) {
    return fileExtension(pathStr);
  }

  function classifyRawPathsFallback(rawPaths) {
    const paths = [];
    const ignored = [];
    const seen = new Set();
    let videoCount = 0;
    let imageCount = 0;
    let folderCount = 0;

    for (const raw of rawPaths || []) {
      const text = String(raw ?? "").trim();
      if (!text) continue;
      const key = normalizePathForCompare(text);
      if (seen.has(key)) continue;
      seen.add(key);

      const ext = getFileExtension(text);
      if (!ext) {
        // 浏览器兜底无法区分无扩展名文件与文件夹，交由后端校验
        paths.push(text);
        folderCount += 1;
      } else if (SUPPORTED_IMAGE_EXTENSIONS.has(ext)) {
        paths.push(text);
        imageCount += 1;
      } else if (SUPPORTED_VIDEO_EXTENSIONS.has(ext)) {
        paths.push(text);
        videoCount += 1;
      } else if (SUPPORTED_MEDIA_EXTENSIONS.has(ext)) {
        paths.push(text);
        videoCount += 1;
      } else {
        ignored.push({ path: text, name: basename(text), reason: t("drop.unsupported_ext", { ext }) });
      }
    }

    return {
      paths,
      ignored,
      video_count: videoCount,
      image_count: imageCount,
      folder_count: folderCount,
      folder_video_count: null,
    };
  }

  function handleDroppedPayload(rawPayload) {
    clearDropOverlay();
    if (!canAcceptFileDrop()) {
      toast(t("toast.drop_busy"));
      return;
    }

    const payload = Array.isArray(rawPayload)
      ? classifyRawPathsFallback(rawPayload)
      : rawPayload && typeof rawPayload === "object"
      ? rawPayload
      : null;
    if (!payload) return;

    const rawPaths = Array.isArray(payload.paths) ? payload.paths : [];
    const ignored = Array.isArray(payload.ignored) ? payload.ignored : [];
    let videoCount = Number.isInteger(payload.video_count) ? payload.video_count : null;
    let imageCount = Number.isInteger(payload.image_count) ? payload.image_count : null;
    const folderCount = Number.isInteger(payload.folder_count) ? payload.folder_count : null;
    const folderVideoCount = Number.isInteger(payload.folder_video_count) ? payload.folder_video_count : null;

    if (!rawPaths.length) {
      if (ignored.length === 1) {
        const item = ignored[0];
        const name = item?.name || basename(item?.path || "");
        const reason = item?.reason || t("drop.unsupported_file_type");
        toast(t("toast.drop_unsupported_single", { name, reason, exts: SUPPORTED_EXT_LABEL }), "error");
      } else if (ignored.length > 1) {
        toast(tPlural("toast.drop_unsupported_multi", ignored.length, { exts: SUPPORTED_EXT_LABEL }), "error");
      }
      return;
    }

    // 过滤已在当前队列中的文件（文件夹路径不会命中单文件 path，会正常放行）
    const existingKeys = new Set(state.videos.map((v) => normalizePathForCompare(v.path)));
    const freshPaths = [];
    let skippedExistingCount = 0;
    for (const p of rawPaths) {
      if (existingKeys.has(normalizePathForCompare(p))) {
        skippedExistingCount += 1;
        if (isImagePath(p)) {
          if (imageCount !== null && imageCount > 0) imageCount -= 1;
        } else if (videoCount !== null && videoCount > 0) {
          videoCount -= 1;
        }
      } else {
        freshPaths.push(p);
      }
    }

    if (!freshPaths.length) {
      if (ignored.length > 0) {
        toast(tPlural("toast.drop_already_in_queue_with_ignored", ignored.length));
      } else {
        toast(t("toast.drop_already_in_queue"));
      }
      return;
    }

    openPresetModal({
      mode: "add",
      paths: freshPaths,
      meta: {
        videoCount,
        imageCount,
        folderCount,
        folderVideoCount,
        ignored,
        skippedExistingCount,
      },
    });
  }

  // Native drop callback called from desktop.py via DOMEventHandler (pywebviewFullPath)
  window.__handleNativeDrop = (payload) => {
    handleDroppedPayload(payload);
  };
  window.__promptExitWithActiveTasks = () => {
    openModal("exitModal");
  };

  // Visual drag overlay feedback driven solely by frontend dragover heartbeat watchdog
  window.addEventListener("dragenter", (e) => {
    if (!isFileDrag(e)) return;
    e.preventDefault();
    if (!canAcceptFileDrop()) {
      clearDropOverlay();
      return;
    }
    touchDropOverlay();
  });
  window.addEventListener("dragover", (e) => {
    if (!isFileDrag(e)) {
      if (isDropOverlayActive() || dragWatchdogTimer !== null) {
        clearDropOverlay();
      }
      return;
    }
    e.preventDefault();
    if (!canAcceptFileDrop()) {
      if (e.dataTransfer) e.dataTransfer.dropEffect = "none";
      clearDropOverlay();
      return;
    }
    if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    touchDropOverlay();
  });
  window.addEventListener("dragleave", (e) => {
    if (!isFileDrag(e)) {
      clearDropOverlay();
      return;
    }
    if (isOutsideViewport(e)) {
      clearDropOverlay();
    }
  });
  window.addEventListener("dragend", clearDropOverlay);
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    clearDropOverlay();
    // Browser fallback only: native desktop drops are delivered via window.__handleNativeDrop
    if (!hasNativeBridge()) {
      if (!canAcceptFileDrop()) {
        toast(t("toast.drop_busy"));
        return;
      }
      const files = Array.from(e.dataTransfer?.files || []);
      const fullPaths = files.map((f) => f.path).filter(Boolean);
      if (fullPaths.length) {
        handleDroppedPayload(fullPaths);
      } else {
        toast(t("toast.drop_browser_fallback"), "error");
      }
    }
  });

  // Safety nets: guarantee overlay never stays stuck if WebView2 misses dragleave/drop
  window.addEventListener("blur", clearDropOverlay);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) clearDropOverlay();
  });
  window.addEventListener(
    "mousemove",
    () => {
      if (isDropOverlayActive() || dragWatchdogTimer !== null) {
        clearDropOverlay();
      }
    },
    true
  );
  window.addEventListener(
    "pointerenter",
    (e) => {
      if (e.buttons === 0 && (isDropOverlayActive() || dragWatchdogTimer !== null)) {
        clearDropOverlay();
      }
    },
    true
  );
  window.addEventListener(
    "keydown",
    (e) => {
      if (e.key === "Escape" && (isDropOverlayActive() || dragWatchdogTimer !== null)) {
        clearDropOverlay();
      }
    },
    true
  );

  // --- Desktop frameless window controls & focus feedback ---
  const isDesktopMode = document.body.classList.contains("is-desktop");

  function applyWindowMaximizedUI(isMax) {
    const maximized = Boolean(isMax);
    document.body.classList.toggle("is-maximized", maximized);
    const maxBtn = el("btnWinMax");
    if (maxBtn) {
      const label = maximized ? t("window.restore") : t("window.maximize");
      maxBtn.title = label;
      maxBtn.setAttribute("aria-label", label);
    }
  }

  async function syncInitialWindowState() {
    if (!isDesktopMode || !hasNativeBridge()) return;
    try {
      const maximized = await desktopBridge.isMaximized();
      applyWindowMaximizedUI(maximized);
    } catch (_) {}
  }

  window.__setWindowMaximized = (isMax) => {
    applyWindowMaximizedUI(isMax);
  };
  window.__setReviewingVideoIds = (ids) => {
    applyReviewingVideoIds(ids);
  };
  if (isStandaloneReviewWindow) {
    window.__requestReviewClose = () => {
      if (workbench) workbench.requestClose();
      else if (hasNativeBridge()) desktopBridge.forceCloseWindow();
      else window.close();
    };
  }

  if (isDesktopMode) {
    // WinForms show()+on_shown 会调用 WebView2.Focus()，首次展示时避免默认焦点框落在首个按钮上。
    let initialAutoFocusDone = false;
    const stopInitialAutoFocusGuard = () => {
      if (initialAutoFocusDone) return;
      initialAutoFocusDone = true;
      document.removeEventListener("focusin", onInitialFocusIn, true);
      document.removeEventListener("keydown", stopInitialAutoFocusGuard, true);
      document.removeEventListener("pointerdown", stopInitialAutoFocusGuard, true);
    };
    function onInitialFocusIn(e) {
      if (initialAutoFocusDone) return;
      const target = e.target;
      if (target && target.matches?.("button, .win-btn")) {
        stopInitialAutoFocusGuard();
        target.blur();
      }
    }
    if (document.activeElement?.matches?.("button, .win-btn")) {
      initialAutoFocusDone = true;
      document.activeElement.blur();
    } else {
      document.addEventListener("focusin", onInitialFocusIn, true);
      document.addEventListener("keydown", stopInitialAutoFocusGuard, true);
      document.addEventListener("pointerdown", stopInitialAutoFocusGuard, true);
    }

    el("btnWinMin")?.addEventListener("click", () => {
      desktopBridge.minimizeWindow();
    });
    el("btnWinMax")?.addEventListener("click", async () => {
      const next = await desktopBridge.toggleMaximizeWindow();
      if (typeof next === "boolean") applyWindowMaximizedUI(next);
    });
    el("btnWinClose")?.addEventListener("click", () => {
      if (isStandaloneReviewWindow) {
        if (workbench) workbench.requestClose();
        else if (hasNativeBridge()) desktopBridge.forceCloseWindow();
        else window.close();
      } else {
        desktopBridge.closeWindow();
      }
    });
    document.querySelectorAll(".win-resize-handle[data-resize]").forEach((handle) => {
      handle.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        if (document.body.classList.contains("is-maximized")) return;
        const edge = handle.dataset.resize;
        if (!edge) return;
        e.preventDefault();
        desktopBridge.startWindowResize(edge);
      });
    });
    document.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      const dragZone = e.target.closest?.('[data-window-drag="true"]');
      if (!dragZone) return;
      if (e.target.closest?.("button, a, input, select, textarea, .win-controls")) return;
      const startX = e.screenX;
      const startY = e.screenY;
      let started = false;
      const cleanup = () => {
        window.removeEventListener("mousemove", onMove, true);
        window.removeEventListener("mouseup", cleanup, true);
        window.removeEventListener("blur", cleanup);
      };
      const onMove = (mv) => {
        if (started) return;
        if ((mv.buttons & 1) !== 1) {
          cleanup();
          return;
        }
        if (Math.hypot(mv.screenX - startX, mv.screenY - startY) < 4) return;
        started = true;
        cleanup();
        desktopBridge.startWindowDrag();
      };
      window.addEventListener("mousemove", onMove, true);
      window.addEventListener("mouseup", cleanup, true);
      window.addEventListener("blur", cleanup);
    });
    document.addEventListener("dblclick", async (e) => {
      const dragZone = e.target.closest?.('[data-window-drag="true"]');
      if (!dragZone) return;
      if (e.target.closest?.("button, a, input, select, textarea, .win-controls")) return;
      const next = await desktopBridge.toggleMaximizeWindow();
      if (typeof next === "boolean") applyWindowMaximizedUI(next);
    });
    window.addEventListener("pywebviewready", () => {
      syncInitialWindowState();
      syncInitialReviewingState();
    });
    window.addEventListener("focus", () => document.body.classList.remove("window-inactive"));
    window.addEventListener("blur", () => document.body.classList.add("window-inactive"));
    if (!document.hasFocus()) document.body.classList.add("window-inactive");
    syncInitialWindowState();
    syncInitialReviewingState();
  }

  // --- Exit protection modal ---
  el("btnExitPauseTasks").addEventListener("click", async () => {
    closeModal("exitModal");
    if (hasNativeBridge()) await desktopBridge.confirmExit("pause");
  });
  el("btnExitCancelTasks").addEventListener("click", async () => {
    closeModal("exitModal");
    if (hasNativeBridge()) await desktopBridge.confirmExit("cancel");
  });

  // --- Split button floating menu ---
  let splitMenuVideoId = null;
  let splitMenuCloseTimer = null;
  function closeSplitMenu({ immediate = false } = {}) {
    splitMenuVideoId = null;
    const menu = el("rowSplitMenu");
    if (!menu) return;
    if (splitMenuCloseTimer) {
      clearTimeout(splitMenuCloseTimer);
      splitMenuCloseTimer = null;
    }
    if (immediate || menu.classList.contains("hidden")) {
      menu.classList.remove("is-open", "is-open-up");
      menu.classList.add("hidden");
      return;
    }
    menu.classList.remove("is-open");
    splitMenuCloseTimer = setTimeout(() => {
      menu.classList.add("hidden");
      menu.classList.remove("is-open-up");
      splitMenuCloseTimer = null;
    }, 160);
  }
  function openSplitMenu(anchorBtn, videoId) {
    const menu = el("rowSplitMenu");
    if (!menu) return;
    if (splitMenuVideoId === videoId && menu.classList.contains("is-open")) {
      closeSplitMenu();
      return;
    }
    if (splitMenuCloseTimer) {
      clearTimeout(splitMenuCloseTimer);
      splitMenuCloseTimer = null;
    }
    splitMenuVideoId = videoId;
    menu.classList.remove("hidden", "is-open", "is-open-up");
    const rect = anchorBtn.getBoundingClientRect();
    const menuW = menu.offsetWidth || 112;
    const menuH = menu.offsetHeight || 40;
    const openUp = rect.bottom + menuH + 8 > window.innerHeight;
    const left = Math.max(8, Math.min(window.innerWidth - menuW - 8, rect.right - menuW));
    const top = openUp ? rect.top - menuH - 4 : rect.bottom + 4;
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
    menu.classList.toggle("is-open-up", openUp);
    requestAnimationFrame(() => {
      if (splitMenuVideoId === videoId && !menu.classList.contains("hidden")) {
        menu.classList.add("is-open");
      }
    });
  }
  document.addEventListener("click", (e) => {
    const menu = el("rowSplitMenu");
    if (!menu || menu.classList.contains("hidden")) return;
    if (e.target.closest?.("#rowSplitMenu") || e.target.closest?.('[data-action="split-menu"]')) return;
    closeSplitMenu();
  });
  window.addEventListener("scroll", () => closeSplitMenu({ immediate: true }), true);
  window.addEventListener("resize", () => closeSplitMenu({ immediate: true }));
  el("rowSplitMenu")?.addEventListener("click", async (e) => {
    const item = e.target.closest("[data-split-action='start-upscale']");
    if (!item || !splitMenuVideoId) return;
    const id = splitMenuVideoId;
    closeSplitMenu();
    if (isVideoReviewing(id)) return;
    const v = state.videos.find((x) => x.video_id === id);
    if (!v) return;
    try {
      await api.confirmVideo(id);
      await api.startVideo(id);
      await refreshSingleVideo(id);
      toast(t("toast.confirmed_started", { name: v.name }));
    } catch (err) {
      toast(t("toast.start_upscale_failed", { error: err.message }), "error");
    }
  });

  // --- Whole-row drag reorder with pure-layout FLIP & edge auto-scroll ---
  function reorderVideosByIds(targetIds) {
    const current = state.videos;
    if (!current.length) return;
    const completedSlots = new Map();
    const movableMap = new Map();
    current.forEach((v, idx) => {
      if (v.status === "completed") completedSlots.set(idx, v);
      else movableMap.set(v.video_id, v);
    });
    const orderedMovable = [];
    const seen = new Set();
    for (const id of targetIds || []) {
      if (seen.has(id) || !movableMap.has(id)) continue;
      seen.add(id);
      orderedMovable.push(movableMap.get(id));
    }
    for (const [id, v] of movableMap.entries()) {
      if (!seen.has(id)) orderedMovable.push(v);
    }
    const rebuilt = [];
    let mIdx = 0;
    for (let i = 0; i < current.length; i++) {
      if (completedSlots.has(i)) rebuilt.push(completedSlots.get(i));
      else if (mIdx < orderedMovable.length) rebuilt.push(orderedMovable[mIdx++]);
    }
    while (mIdx < orderedMovable.length) rebuilt.push(orderedMovable[mIdx++]);
    state.videos = rebuilt;
  }

  function patchRowProgressInPlace(videoId, video) {
    const listEl = el("queueList");
    const row = Array.from(listEl.querySelectorAll(".video-row[data-id]")).find(
      (item) => item.dataset.id === videoId
    );
    const applyTo = (container) => {
      if (!container) return;
      const current = container.querySelector(":scope > .row-progress");
      if (!current) return;
      const html = renderProgressSlot(video).trim();
      if (!html) return;
      const tpl = document.createElement("template");
      tpl.innerHTML = html;
      const next = tpl.content.firstElementChild;
      if (!next) return;
      const curFill = current.querySelector(".prog-fill");
      const nxtFill = next.querySelector(".prog-fill");
      const curMeta = current.querySelector(".prog-meta");
      const nxtMeta = next.querySelector(".prog-meta");
      if (curFill && nxtFill && curFill.className === nxtFill.className) {
        curFill.style.width = nxtFill.style.width;
      }
      if (curMeta && nxtMeta) {
        curMeta.replaceChildren(...Array.from(nxtMeta.childNodes));
      }
    };
    applyTo(row);
    if (drag.active && drag.videoId === videoId) {
      applyTo(el("dragGhost"));
    }
  }

  function evaluatePreemptionVisuals() {
    if (!drag.active || !drag.placeholderEl || !drag.videoObj) return;
    const listEl = el("queueList");
    const ghostEl = el("dragGhost");

    listEl.querySelectorAll(".video-row.will-preempt").forEach((node) => {
      node.classList.remove("will-preempt");
    });

    const draggedStatus = drag.videoObj.status;
    const children = Array.from(listEl.children);
    const slotIdx = children.indexOf(drag.placeholderEl);
    let preempt = null;

    if (draggedStatus === "queued_exec") {
      const runningIdx = children.findIndex((node) => {
        if (!node.classList.contains("video-row") || node.classList.contains("probing-row")) return false;
        const v = state.videos.find((x) => x.video_id === node.dataset.id);
        return v && v.status === "running";
      });
      if (runningIdx !== -1 && slotIdx < runningIdx) {
        const targetEl = children[runningIdx];
        const targetVideo = state.videos.find((x) => x.video_id === targetEl.dataset.id);
        if (targetVideo) {
          preempt = { id: targetVideo.video_id, name: targetVideo.name, type: "gpu", el: targetEl };
        }
      }
    } else if (draggedStatus === "queued_analyze") {
      const analyzingIdx = children.findIndex((node) => {
        if (!node.classList.contains("video-row") || node.classList.contains("probing-row")) return false;
        const v = state.videos.find((x) => x.video_id === node.dataset.id);
        return v && v.status === "analyzing";
      });
      if (analyzingIdx !== -1 && slotIdx < analyzingIdx) {
        const targetEl = children[analyzingIdx];
        const targetVideo = state.videos.find((x) => x.video_id === targetEl.dataset.id);
        if (targetVideo) {
          preempt = { id: targetVideo.video_id, name: targetVideo.name, type: "cpu", el: targetEl };
        }
      }
    }

    drag.preemptTarget = preempt;

    if (preempt) {
      drag.placeholderEl.classList.add("is-preempt");
      drag.placeholderEl.textContent = t("queue.drop_placeholder_preempt");
      ghostEl.classList.add("is-preempt");
      preempt.el.classList.add("will-preempt");
    } else {
      drag.placeholderEl.classList.remove("is-preempt");
      ghostEl.classList.remove("is-preempt");
      const hasActiveBelow = children.slice(slotIdx + 1).some((node) => {
        if (!node.classList.contains("video-row") || node.classList.contains("probing-row")) return false;
        const v = state.videos.find((x) => x.video_id === node.dataset.id);
        return v && (v.status === "running" || v.status === "analyzing");
      });
      drag.placeholderEl.textContent = hasActiveBelow
        ? t("queue.drop_placeholder_no_interrupt")
        : t("queue.drop_placeholder_default");
    }
  }

  function movePlaceholderWithFLIP(targetNode, insertBeforeTarget) {
    const listEl = el("queueList");
    const rows = Array.from(listEl.querySelectorAll(".video-row"));

    // 1. FIRST：保存所有兄弟行当前视觉顶部坐标（含进行中的 transform）
    const firstTops = new Map();
    for (const row of rows) {
      firstTops.set(row, row.getBoundingClientRect().top);
    }

    // 2. LAST：移动凹陷空槽 DOM 节点
    if (insertBeforeTarget) {
      listEl.insertBefore(drag.placeholderEl, targetNode);
    } else {
      listEl.insertBefore(drag.placeholderEl, targetNode.nextSibling);
    }

    // 清除残留的旧 transition / transform，再读取纯布局目标坐标
    for (const row of rows) {
      row.style.transition = "none";
      row.style.transform = "none";
    }

    // 3. INVERT：施加反向瞬时位移
    const movedRows = [];
    for (const row of rows) {
      const oldTop = firstTops.get(row);
      const newTop = row.getBoundingClientRect().top;
      const deltaY = oldTop - newTop;
      if (Math.abs(deltaY) > 0.5) {
        row.style.transform = `translateY(${deltaY}px)`;
        row.style.willChange = "transform";
        movedRows.push(row);
      }
    }

    if (movedRows.length > 0) {
      // 强制同步重排提交反向初始位置
      void listEl.offsetHeight;
      // 4. PLAY：固定慢放节奏 520ms cubic-bezier(0.22, 1, 0.36, 1)
      for (const row of movedRows) {
        row.style.transition = `transform ${FLIP_DURATION_MS}ms ${FLIP_EASING}`;
        row.style.transform = "translateY(0)";
      }
    }

    evaluatePreemptionVisuals();
  }

  function getDragCenterContentY() {
    const listEl = el("queueList");
    const listRect = listEl.getBoundingClientRect();
    const ghostVisualTop = drag.clientY - drag.offsetY;
    return ghostVisualTop - listRect.top + listEl.scrollTop + drag.rowHeight / 2;
  }

  function checkAndSwapNeighbors() {
    if (!drag.active || !drag.placeholderEl) return;
    const dragCenterY = getDragCenterContentY();
    const phHeight = drag.placeholderEl.offsetHeight;

    // 向上检测（纯布局 offsetTop / offsetHeight，彻底杜绝 transform 反馈抖动）
    for (let guard = 0; guard < 32; guard++) {
      const prevEl = drag.placeholderEl.previousElementSibling;
      if (
        !prevEl ||
        !prevEl.classList.contains("video-row") ||
        prevEl.classList.contains("is-locked") ||
        prevEl.classList.contains("probing-row")
      ) {
        break;
      }
      const triggerY = prevEl.offsetTop + Math.min(prevEl.offsetHeight, phHeight) * HYSTERESIS_RATIO;
      if (dragCenterY < triggerY) {
        movePlaceholderWithFLIP(prevEl, true);
      } else {
        break;
      }
    }

    // 向下检测
    for (let guard = 0; guard < 32; guard++) {
      const nextEl = drag.placeholderEl.nextElementSibling;
      if (
        !nextEl ||
        !nextEl.classList.contains("video-row") ||
        nextEl.classList.contains("is-locked") ||
        nextEl.classList.contains("probing-row")
      ) {
        break;
      }
      const triggerY =
        nextEl.offsetTop + nextEl.offsetHeight - Math.min(nextEl.offsetHeight, phHeight) * HYSTERESIS_RATIO;
      if (dragCenterY > triggerY) {
        movePlaceholderWithFLIP(nextEl, false);
      } else {
        break;
      }
    }
  }

  function autoScrollLoop() {
    if (!drag.active) {
      drag.rafId = null;
      return;
    }
    const listEl = el("queueList");
    const glowTop = el("edgeGlowTop");
    const glowBottom = el("edgeGlowBottom");
    const rect = listEl.getBoundingClientRect();
    const maxScroll = Math.max(0, listEl.scrollHeight - listEl.clientHeight);
    let delta = 0;

    // distFromTop < 0（如拉到表头/顶部工具栏上方）时 ratio 自动钳位为 1，全速滚至队首
    const distFromTop = drag.clientY - rect.top;
    if (distFromTop < EDGE_HOTZONE_PX && listEl.scrollTop > 0) {
      const ratio = Math.min(1, Math.max(0, (EDGE_HOTZONE_PX - distFromTop) / EDGE_HOTZONE_PX));
      delta = -(2.4 + ratio * ratio * (MAX_SCROLL_SPEED - 2.4));
      glowTop?.classList.add("active");
      glowBottom?.classList.remove("active");
    } else {
      glowTop?.classList.remove("active");
    }

    const distFromBottom = rect.bottom - drag.clientY;
    if (delta === 0 && distFromBottom < EDGE_HOTZONE_PX && listEl.scrollTop < maxScroll) {
      const ratio = Math.min(1, Math.max(0, (EDGE_HOTZONE_PX - distFromBottom) / EDGE_HOTZONE_PX));
      delta = 2.4 + ratio * ratio * (MAX_SCROLL_SPEED - 2.4);
      glowBottom?.classList.add("active");
    } else if (delta >= 0) {
      glowBottom?.classList.remove("active");
    }

    if (delta !== 0) {
      listEl.scrollTop = Math.max(0, Math.min(maxScroll, listEl.scrollTop + delta));
      checkAndSwapNeighbors();
    }

    drag.rafId = requestAnimationFrame(autoScrollLoop);
  }

  function updateGhostPosition() {
    const ghostEl = el("dragGhost");
    const dx = (drag.clientX - drag.startX) * 0.06;
    const top = drag.clientY - drag.offsetY;
    ghostEl.style.left = `${drag.rowLeft + dx}px`;
    ghostEl.style.top = `${top}px`;
  }

  function startActualDrag(rowEl) {
    const listEl = el("queueList");
    const ghostEl = el("dragGhost");
    drag.active = true;
    drag.pendingFullRender = false;
    closeSplitMenu();
    clearDropOverlay();
    document.body.classList.add("is-dragging");
    try {
      window.getSelection?.()?.removeAllRanges?.();
    } catch (_) {}

    const rect = rowEl.getBoundingClientRect();
    drag.rowLeft = rect.left;
    drag.rowWidth = rect.width;
    drag.rowHeight = rect.height;
    drag.offsetY = Math.max(12, Math.min(rect.height - 12, drag.startY - rect.top));

    const tpl = document.createElement("template");
    tpl.innerHTML = renderVideoRow(drag.videoObj).trim();
    const clonedRow = tpl.content.firstElementChild;
    ghostEl.innerHTML = clonedRow ? clonedRow.innerHTML : rowEl.innerHTML;
    ghostEl.style.transition = "none";
    ghostEl.style.width = `${rect.width}px`;
    ghostEl.style.transform = "scale(1.018)";
    updateGhostPosition();
    ghostEl.classList.add("visible");

    const ph = document.createElement("div");
    ph.className = "drop-placeholder";
    ph.style.height = `${Math.max(44, rect.height - 8)}px`;
    ph.textContent = t("queue.drop_placeholder_default");
    drag.placeholderEl = ph;

    listEl.insertBefore(ph, rowEl);
    rowEl.remove();

    evaluatePreemptionVisuals();
    drag.rafId = requestAnimationFrame(autoScrollLoop);
  }

  function cleanupDragVisuals() {
    if (drag.rafId !== null) {
      cancelAnimationFrame(drag.rafId);
      drag.rafId = null;
    }
    document.body.classList.remove("is-dragging");
    el("edgeGlowTop")?.classList.remove("active");
    el("edgeGlowBottom")?.classList.remove("active");
  }

  function resetDragState() {
    cleanupDragVisuals();
    if (drag.placeholderEl && drag.placeholderEl.parentNode) {
      drag.placeholderEl.remove();
    }
    const ghostEl = el("dragGhost");
    ghostEl.classList.remove("visible", "is-preempt");
    ghostEl.style.transition = "none";
    ghostEl.innerHTML = "";
    drag.pending = false;
    drag.active = false;
    drag.landing = false;
    drag.videoId = null;
    drag.videoObj = null;
    drag.placeholderEl = null;
    drag.preemptTarget = null;
  }

  function finishDragWithSmoothLanding() {
    if (!drag.active || drag.landing) return;
    drag.landing = true;
    drag.suppressNextClick = true;
    setTimeout(() => {
      drag.suppressNextClick = false;
    }, 120);
    cleanupDragVisuals();

    const listEl = el("queueList");
    const ghostEl = el("dragGhost");
    const draggedId = drag.videoId;
    const draggedVideo = drag.videoObj;
    const prevOrderIds = state.videos.map((v) => v.video_id);
    const preempt = drag.preemptTarget ? { ...drag.preemptTarget } : null;

    const newOrderIds = Array.from(listEl.children)
      .map((node) => {
        if (node === drag.placeholderEl) return draggedId;
        if (node.classList.contains("video-row") && !node.classList.contains("probing-row")) {
          return node.dataset.id || null;
        }
        return null;
      })
      .filter(Boolean);

    const oldIndex = prevOrderIds.indexOf(draggedId);
    const newIndex = newOrderIds.indexOf(draggedId);
    const targetRect = drag.placeholderEl.getBoundingClientRect();

    ghostEl.style.transition = `top ${LANDING_MS}ms ${FLIP_EASING}, left ${LANDING_MS}ms ${FLIP_EASING}, transform ${LANDING_MS}ms ${FLIP_EASING}, box-shadow ${LANDING_MS}ms ease`;
    ghostEl.style.left = `${drag.rowLeft}px`;
    ghostEl.style.top = `${targetRect.top - 4}px`;
    ghostEl.style.transform = "scale(1)";

    setTimeout(async () => {
      const hadPendingRender = drag.pendingFullRender;
      drag.pendingFullRender = false;
      resetDragState();

      if (oldIndex === newIndex || newIndex === -1) {
        renderQueue();
        return;
      }

      // 乐观更新本地顺序并立即重绘，避免松手闪回
      reorderVideosByIds(newOrderIds);
      if (preempt) {
        lastPreemptedId = draggedId;
        const activeLocal = state.videos.find((v) => v.video_id === preempt.id);
        if (activeLocal) {
          activeLocal.yielding = true;
          activeLocal.progress = { ...(activeLocal.progress || {}), yielding: true };
        }
      } else {
        lastDroppedId = draggedId;
      }
      renderQueue();

      try {
        const res = await api.reorderQueue(newOrderIds);
        if (Array.isArray(res?.video_ids) && res.video_ids.length > 0) {
          reorderVideosByIds(res.video_ids);
        }
        const preemptedIds = Array.isArray(res?.preempted_ids) ? res.preempted_ids : [];
        if (preemptedIds.length > 0) {
          const preemptedSet = new Set(preemptedIds);
          let firstPreemptName = "";
          for (const v of state.videos) {
            if (preemptedSet.has(v.video_id)) {
              v.yielding = true;
              v.progress = { ...(v.progress || {}), yielding: true };
              if (!firstPreemptName) firstPreemptName = v.name;
            }
          }
          renderQueue();
          toast(
            t("toast.preempt_triggered", { name: firstPreemptName || t("toast.running_task_fallback") }),
            "amber"
          );
          setTimeout(() => {
            if (lastPreemptedId === draggedId) lastPreemptedId = null;
          }, 950);
        } else {
          if (hadPendingRender || preempt) {
            renderQueue();
          }
          toast(
            t("toast.reordered", { name: draggedVideo?.name || draggedId, pos: newIndex + 1 }),
            "blue"
          );
          setTimeout(() => {
            if (lastDroppedId === draggedId) lastDroppedId = null;
          }, 800);
        }
      } catch (err) {
        lastDroppedId = null;
        lastPreemptedId = null;
        await refreshAll();
        toast(t("toast.reorder_failed", { error: err.message }), "error");
      }
    }, LANDING_MS);
  }

  el("queueList").addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || drag.landing || state.reviewVideoId) return;
    if (e.target.closest("button, a, input, select, textarea, [data-action]")) return;

    const rowEl = e.target.closest(".video-row");
    if (!rowEl || rowEl.classList.contains("is-locked") || rowEl.classList.contains("probing-row")) {
      return;
    }
    const id = rowEl.dataset.id;
    const v = state.videos.find((x) => x.video_id === id);
    if (!v || v.status === "completed" || isItemYielding(v)) return;

    drag.pending = true;
    drag.active = false;
    drag.videoId = id;
    drag.videoObj = v;
    drag.startX = e.clientX;
    drag.startY = e.clientY;
    drag.clientX = e.clientX;
    drag.clientY = e.clientY;
  });

  window.addEventListener("pointermove", (e) => {
    if ((!drag.pending && !drag.active) || drag.landing) return;
    drag.clientX = e.clientX;
    drag.clientY = e.clientY;

    if (drag.pending && !drag.active) {
      const dy = Math.abs(e.clientY - drag.startY);
      const dx = Math.abs(e.clientX - drag.startX);
      if (dy > DRAG_THRESHOLD_PX || dx > DRAG_THRESHOLD_PX) {
        const rowEl = Array.from(el("queueList").querySelectorAll(".video-row[data-id]")).find(
          (node) => node.dataset.id === drag.videoId
        );
        if (!rowEl) {
          resetDragState();
          return;
        }
        startActualDrag(rowEl);
      }
      return;
    }

    if (drag.active) {
      updateGhostPosition();
      checkAndSwapNeighbors();
    }
  });

  window.addEventListener("pointerup", () => {
    if (drag.active && !drag.landing) {
      finishDragWithSmoothLanding();
    } else if (drag.pending) {
      resetDragState();
    }
  });

  window.addEventListener("pointercancel", () => {
    if ((drag.active || drag.pending) && !drag.landing) {
      drag.pendingFullRender = false;
      resetDragState();
      renderQueue();
    }
  });

  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && (drag.active || drag.pending) && !drag.landing) {
      e.preventDefault();
      e.stopPropagation();
      drag.pendingFullRender = false;
      resetDragState();
      renderQueue();
      toast(t("toast.drag_cancelled"));
    }
  });

  // --- Queue row event delegation ---
  el("queueList").addEventListener("click", async (e) => {
    if (drag.suppressNextClick) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    const emptyBtn = e.target.closest("[data-empty-action]");
    if (emptyBtn) {
      const act = emptyBtn.dataset.emptyAction;
      if (act === "pick-videos") triggerPickVideos();
      else if (act === "pick-folder") triggerPickFolder();
      return;
    }

    const target = e.target.closest("[data-action]");
    if (!target || target.disabled) return;
    const action = target.dataset.action;
    const id = target.dataset.id;
    const v = state.videos.find((x) => x.video_id === id);
    if (!v) return;

    if (action === "split-menu") {
      if (isVideoReviewing(id)) return;
      e.stopPropagation();
      openSplitMenu(target, id);
      return;
    }
    closeSplitMenu();

    if (action === "edit") {
      if (isVideoReviewing(id)) return;
      openPresetModal({ mode: "edit", editId: id });
    } else if (action === "review") {
      if (isVideoReviewing(id)) return;
      openReviewView(id);
    } else if (action === "start-one") {
      if (isVideoReviewing(id)) return;
      target.disabled = true;
      try {
        await api.startVideo(id);
        await refreshSingleVideo(id);
        toast(t("toast.queued_for_upscale", { name: v.name }));
      } catch (err) {
        target.disabled = false;
        toast(t("toast.start_upscale_failed", { error: err.message }), "error");
      }
    } else if (action === "pause-one") {
      state.pausingIds.add(id);
      target.disabled = true;
      target.textContent = t("actions.pausing");
      try {
        const wasRunning = v.status === "running" || v.status === "analyzing";
        await api.pauseVideo(id);
        await refreshSingleVideo(id);
        if (wasRunning) {
          toast(t("toast.pausing_running", { name: v.name }));
        } else {
          toast(t("toast.paused_one", { name: v.name }));
        }
      } catch (err) {
        state.pausingIds.delete(id);
        if (!updateVideoRow(v)) renderQueue();
        toast(t("toast.pause_failed", { error: err.message }), "error");
      }
    } else if (action === "resume-one") {
      target.disabled = true;
      try {
        await api.resumeVideo(id);
        await refreshSingleVideo(id);
        toast(t("toast.resumed_one", { name: v.name }));
      } catch (err) {
        target.disabled = false;
        toast(t("toast.resume_failed", { error: err.message }), "error");
      }
    } else if (action === "remove") {
      if ((v.status === "queued" || v.status === "completed") && !isVideoReviewing(id)) {
        try {
          await api.removeVideo(id);
          state.videos = state.videos.filter((x) => x.video_id !== id);
          smoother.clear(id);
          renderQueue();
          toast(t("toast.removed_one", { name: v.name }));
        } catch (err) {
          toast(t("toast.remove_failed", { error: err.message }), "error");
        }
      } else {
        openCancelModal("single", id);
      }
    } else if (action === "open-dir") {
      const targetPath = v.output_path || state.config?.output_dir;
      if (hasNativeBridge() && targetPath) {
        await desktopBridge.openPath(targetPath);
      } else if (targetPath) {
        toast(t("toast.output_path", { path: targetPath }));
      }
    } else if (action === "error") {
      state.errorVideoId = id;
      const stageEl = el("errorModalStage");
      const stageText = resolveVideoErrorStage(v);
      if (stageText) {
        stageEl.textContent = stageText;
        stageEl.classList.remove("hidden");
      } else {
        stageEl.textContent = "";
        stageEl.classList.add("hidden");
      }
      el("errorModalReason").textContent = resolveVideoErrorReason(v);
      const detailWrap = el("errorModalDetailWrap");
      const detailEl = el("errorModalDetail");
      const detailText = v.error_detail || (v.error && v.error !== v.error_reason ? v.error : "");
      if (detailText) {
        detailEl.textContent = detailText;
        detailWrap.open = false;
        detailWrap.classList.remove("hidden");
      } else {
        detailEl.textContent = "";
        detailWrap.classList.add("hidden");
      }
      el("errorModalPath").textContent = v.path;
      openModal("errorModal");
    }
  });

  el("btnErrorViewLogs").addEventListener("click", () => {
    const id = state.errorVideoId;
    closeModal("errorModal");
    openActivityDrawer({ videoId: id || "" });
  });

  el("btnErrorEdit").addEventListener("click", () => {
    closeModal("errorModal");
    if (state.errorVideoId) openPresetModal({ mode: "edit", editId: state.errorVideoId });
  });
  el("btnErrorRetry").addEventListener("click", async () => {
    const id = state.errorVideoId;
    closeModal("errorModal");
    if (!id) return;
    const v = state.videos.find((x) => x.video_id === id);
    if (!v) return;
    try {
      if (v.workflow_mode === "direct_3stage" || v.confirmed) {
        await api.startVideo(id);
      } else if (v.strategy === "off") {
        await api.confirmVideo(id);
        await api.startVideo(id);
      } else {
        await api.analyzeVideo(id, true);
      }
      await refreshSingleVideo(id);
      toast(t("toast.restarted_one", { name: v.name }));
    } catch (err) {
      toast(t("toast.retry_failed", { error: err.message }), "error");
    }
  });

  // --- Global controls ---
  el("btnClearCompleted").addEventListener("click", async () => {
    try {
      const res = await api.clearCompleted();
      if (res.count > 0) {
        const clearedSet = new Set(res.cleared_ids || []);
        state.videos = state.videos.filter((v) => !clearedSet.has(v.video_id));
        renderQueue();
        toast(tPlural("toast.cleared_completed", res.count));
      }
    } catch (err) {
      toast(t("toast.clear_failed", { error: err.message }), "error");
    }
  });

  el("btnGlobalResume")?.addEventListener("click", async () => {
    const pausedVideos = state.videos.filter((v) => v.status === "paused" || v.status === "paused_analyze");
    if (!pausedVideos.length) return;
    let resumed = 0;
    let lastErr = null;
    for (const v of pausedVideos) {
      try {
        await api.resumeVideo(v.video_id);
        resumed += 1;
      } catch (err) {
        lastErr = err;
      }
    }
    await refreshAll();
    if (resumed > 0) {
      toast(tPlural("toast.resumed_paused", resumed));
    } else if (lastErr) {
      toast(t("toast.resume_failed", { error: lastErr.message }), "error");
    }
  });

  el("btnGlobalPause").addEventListener("click", async () => {
    try {
      await api.pauseQueue();
      await refreshAll();
      toast(t("toast.pausing_all"));
    } catch (err) {
      toast(t("toast.pause_failed", { error: err.message }), "error");
    }
  });

  el("btnGlobalCancel").addEventListener("click", () => openCancelModal("all"));

  // --- SSE real-time events ---
  function handleSSE(eventName, data) {
    const vid = data?.video_id;

    if (eventName === "connected") {
      if (startupMetrics.sse_connected_ms === null) {
        startupMetrics.sse_connected_ms = Math.round(performance.now() * 10) / 10;
      }
      if (!initialSseConnectedHandled) {
        initialSseConnectedHandled = true;
        return;
      }
      refreshAll();
      if (state.logsOpen) refreshActivityLogs();
      return;
    }
    if (eventName === "activity_log") {
      if (data && data.id != null) {
        const exists = state.logs.some((x) => String(x.id) === String(data.id));
        if (!exists) {
          state.logs.unshift(data);
          if (state.logs.length > MAX_STORED_LOGS) state.logs.length = MAX_STORED_LOGS;
          if (state.logsOpen) renderActivityLogs();
        }
      }
      return;
    }
    if (eventName === "after_complete_countdown") {
      startAfterCompleteCountdown(data || {});
      return;
    }
    if (eventName === "after_complete_cancelled") {
      stopAfterCompleteCountdown({ close: true });
      return;
    }
    if (eventName === "update_progress") {
      renderUpdateProgress(data);
      return;
    }
    if (eventName === "video_added" || eventName === "video_updated") {
      const prevPhLen = state.probingPlaceholders.length;
      upsertVideo(data);
      if (drag.active || drag.landing) {
        drag.pendingFullRender = true;
      } else if (state.probingPlaceholders.length !== prevPhLen || !updateVideoRow(data)) {
        renderQueue();
      }
      if (state.reviewVideoId === vid && workbench) workbench.syncVideoMeta(state.videos.find((x) => x.video_id === vid));
      return;
    }
    if (eventName === "video_removed" && vid) {
      state.pausingIds.delete(vid);
      state.videos = state.videos.filter((v) => v.video_id !== vid);
      smoother.clear(vid);
      if (drag.active || drag.landing) {
        drag.pendingFullRender = true;
      } else {
        renderQueue();
      }
      return;
    }
    if (eventName === "queue_reordered") {
      const ids = Array.isArray(data?.video_ids) ? data.video_ids : [];
      if (drag.active || drag.landing) {
        drag.pendingFullRender = true;
        return;
      }
      if (ids.length > 0) {
        reorderVideosByIds(ids);
        const preemptedIds = Array.isArray(data?.preempted_ids) ? data.preempted_ids : [];
        if (preemptedIds.length > 0) {
          const preemptedSet = new Set(preemptedIds);
          for (const v of state.videos) {
            if (preemptedSet.has(v.video_id)) {
              v.yielding = true;
              v.progress = { ...(v.progress || {}), yielding: true };
            }
          }
        }
        renderQueue();
      }
      return;
    }
    if (eventName === "queue_cancelled") {
      const ids = Array.isArray(data?.cancelled_ids) ? data.cancelled_ids : [];
      if (ids.length > 0) {
        const removedSet = new Set(ids);
        const removedPaths = new Set(
          state.videos
            .filter((v) => removedSet.has(v.video_id) && v.path)
            .map((v) => normalizePathForCompare(v.path))
        );
        const prevLen = state.videos.length;
        const prevPhLen = state.probingPlaceholders.length;
        state.videos = state.videos.filter((v) => !removedSet.has(v.video_id));
        if (removedPaths.size > 0) {
          state.probingPlaceholders = state.probingPlaceholders.filter(
            (p) => !removedPaths.has(normalizePathForCompare(p.path))
          );
        }
        for (const id of ids) {
          state.pausingIds.delete(id);
          smoother.clear(id);
        }
        if (state.videos.length !== prevLen || state.probingPlaceholders.length !== prevPhLen) {
          if (drag.active || drag.landing) drag.pendingFullRender = true;
          else renderQueue();
        }
      }
      return;
    }
    if (eventName === "analysis_progress" && vid) {
      const v = state.videos.find((x) => x.video_id === vid);
      if (v) {
        v.status = "analyzing";
        v.progress = mergeLiveProgress(v, data, "analyzing");
        if (data.yielding != null) v.yielding = Boolean(data.yielding);
        if (data.decode_fps != null) smoother.push(vid, "mae_fps", data.decode_fps);
        if (data.analysis_committed_frames != null) v.analysis_committed_frames = data.analysis_committed_frames;
        if (data.analysis_checkpoint_bytes != null) v.analysis_checkpoint_bytes = data.analysis_checkpoint_bytes;
        if (data.analysis_resumable != null) v.analysis_resumable = data.analysis_resumable;
        if (drag.active || drag.landing) {
          patchRowProgressInPlace(vid, v);
        } else if (!updateVideoRow(v)) {
          renderQueue();
        }
      }
      return;
    }
    if (eventName === "execution_progress" && vid) {
      const v = state.videos.find((x) => x.video_id === vid);
      if (v) {
        v.status = "running";
        v.progress = mergeLiveProgress(v, data, "running");
        if (data.yielding != null) v.yielding = Boolean(data.yielding);
        if (data.detect_fps != null && !data.waiting_infer_queue) {
          smoother.push(vid, "detect_fps", data.detect_fps);
        }
        if (data.infer_fps != null) smoother.push(vid, "infer_fps", data.infer_fps);
        if (data.encode_fps != null) smoother.push(vid, "encode_fps", data.encode_fps);
        if (data.reuse_rate != null) v.reuse_rate = data.reuse_rate;
        if (data.committed_frames != null) v.committed_frames = data.committed_frames;
        if (data.checkpoint_bytes != null) v.checkpoint_bytes = data.checkpoint_bytes;
        if (data.resumable != null) v.resumable = data.resumable;
        if (drag.active || drag.landing) {
          patchRowProgressInPlace(vid, v);
        } else if (!updateVideoRow(v)) {
          renderQueue();
        }
      }
      return;
    }
    if (
      [
        "video_confirmed",
        "analysis_queued",
        "analysis_started",
        "analysis_completed",
        "analysis_paused",
        "analysis_resumed",
        "analysis_cancelled",
        "execution_started",
        "execution_completed",
        "video_paused",
        "video_resumed",
        "execution_cancelled",
        "error",
      ].includes(eventName) &&
      vid
    ) {
      if (eventName === "execution_completed" || eventName === "analysis_completed") {
        smoother.clear(vid);
      }
      if (eventName === "error" && data.error) {
        const v = state.videos.find((x) => x.video_id === vid);
        toast(t("toast.task_failed", { name: v?.name || vid }), "error");
      }
      refreshSingleVideo(vid);
    }
  }

  // --- Bootstrap ---
  function waitForPaintSettled(capMs = 120) {
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        if (startupMetrics.first_raf_ms === null) {
          startupMetrics.first_raf_ms = Math.round(performance.now() * 10) / 10;
        }
        resolve();
      };
      // 隐藏窗口在部分 Chromium/WebView2 版本下可能节流 rAF；用短超时兜底避免拖慢切屏。
      const timer = setTimeout(finish, capMs);
      if (typeof window.requestAnimationFrame === "function") {
        window.requestAnimationFrame(() => {
          window.requestAnimationFrame(finish);
        });
      } else {
        finish();
      }
    });
  }

  function notifyDesktopUiReadyOnce() {
    if (uiReadyNotified || !isDesktopMode) return;
    const send = () => {
      if (uiReadyNotified) return;
      uiReadyNotified = true;
      desktopBridge.notifyUiReady({ ...startupMetrics }).catch(() => {});
    };
    if (hasNativeBridge() && typeof window.pywebview.api.notify_ui_ready === "function") {
      send();
      return;
    }
    window.addEventListener("pywebviewready", send, { once: true });
    setTimeout(send, 1500);
  }

  async function bootstrap() {
    if (isStandaloneReviewWindow) {
      try {
        const [cfg, v, wb] = await Promise.all([
          api.getConfig().catch(() => null),
          api.getVideo(reviewWindowVideoId),
          ensureWorkbench(),
        ]);
        state.config = cfg;
        await initI18n(normalizeLanguage(cfg?.language));
        i18nInitialized = true;
        applyTheme(getCurrentTheme(), { persist: false, notifyDesktop: false });
        applyWindowMaximizedUI(document.body.classList.contains("is-maximized"));
        state.reviewVideoId = reviewWindowVideoId;
        state.videos = [v];
        await wb.open(v);
        connectSSE({
          onEvent: (eventName, data) => {
            if (eventName === "video_updated" && data?.video_id === reviewWindowVideoId) {
              upsertVideo(data);
              workbench?.syncVideoMeta(data);
            }
          },
          onStateChange: () => {},
        });
      } catch (err) {
        if (!i18nInitialized) {
          await initI18n(DEFAULT_LANGUAGE).catch(() => {});
          i18nInitialized = true;
        }
        toast(t("toast.review_window_load_failed", { error: err.message }), "error");
        setTimeout(() => {
          if (hasNativeBridge()) desktopBridge.forceCloseWindow();
        }, 1200);
      }
      return;
    }
    await refreshAll();
    startupMetrics.queue_rendered_ms = Math.round(performance.now() * 10) / 10;
    await waitForPaintSettled(120);
    notifyDesktopUiReadyOnce();
    connectSSE({
      onEvent: handleSSE,
    });
    setTimeout(() => loadSystemCapabilities(), 0);
    setTimeout(() => {
      api.getUpdateStatus()
        .then((st) => {
          if (st?.current_version) {
            state.update.currentVersion = st.current_version;
            syncAppVersionUI();
          }
        })
        .catch(() => {});
      runUpdateCheck("auto");
    }, 650);
  }

  initThemeController();
  initAllCustomSelects();
  bootstrap();
})();
