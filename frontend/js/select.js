// Unified custom dropdown component replacing native <select> popups across FrameScale.
// Keeps each underlying <select> visually hidden as the form value source of truth.

const CHEVRON_SVG =
  '<svg class="model-picker-caret" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<path d="M3 4.5L6 7.5L9 4.5"/>' +
  "</svg>";

const CHECK_SVG =
  '<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<path d="M2.2 6.2L4.8 8.8L9.8 3.2"/>' +
  "</svg>";

const instances = new Map(); // HTMLSelectElement -> instance
let activeInstance = null;
let globalListenersBound = false;

function nextEnabledIndex(items, startIdx, delta) {
  const count = items.length;
  if (!count) return -1;
  let idx = startIdx;
  for (let step = 0; step < count; step += 1) {
    idx = (idx + delta + count) % count;
    if (!items[idx].disabled) return idx;
  }
  return -1;
}

function firstEnabledIndex(items) {
  return items.findIndex((item) => !item.disabled);
}

function lastEnabledIndex(items) {
  for (let i = items.length - 1; i >= 0; i -= 1) {
    if (!items[i].disabled) return i;
  }
  return -1;
}

function readSelectStructure(selectEl) {
  const entries = [];
  const flatOptions = [];

  const pushOption = (opt, grouped) => {
    const item = {
      value: opt.value,
      label: opt.textContent || "",
      disabled: Boolean(opt.disabled),
      selected: opt.value === selectEl.value,
      title: opt.title || "",
      grouped,
      optionEl: opt,
    };
    flatOptions.push(item);
    return item;
  };

  for (const child of Array.from(selectEl.children)) {
    const tag = child.tagName ? child.tagName.toUpperCase() : "";
    if (tag === "OPTGROUP") {
      const groupItems = [];
      for (const opt of Array.from(child.children)) {
        if (opt.tagName && opt.tagName.toUpperCase() === "OPTION") {
          groupItems.push(pushOption(opt, true));
        }
      }
      if (groupItems.length > 0) {
        entries.push({
          type: "group",
          label: child.label || "",
          disabled: Boolean(child.disabled),
          items: groupItems.map((it) => ({
            ...it,
            disabled: it.disabled || Boolean(child.disabled),
          })),
        });
      }
    } else if (tag === "OPTION") {
      entries.push({
        type: "option",
        item: pushOption(child, false),
      });
    }
  }

  // Keep flatOptions disabled flags synchronized with parent optgroup disabled state.
  let flatIdx = 0;
  for (const entry of entries) {
    if (entry.type === "group") {
      for (const it of entry.items) {
        flatOptions[flatIdx] = it;
        flatIdx += 1;
      }
    } else {
      flatIdx += 1;
    }
  }

  return { entries, flatOptions };
}

function findClippingAncestor(el) {
  let node = el ? el.parentElement : null;
  while (node && node !== document.body && node !== document.documentElement) {
    const style = window.getComputedStyle(node);
    const overflowY = style.overflowY;
    const overflowX = style.overflowX;
    if (
      overflowY === "auto" ||
      overflowY === "scroll" ||
      overflowY === "hidden" ||
      overflowY === "clip" ||
      overflowX === "auto" ||
      overflowX === "scroll" ||
      overflowX === "hidden" ||
      overflowX === "clip"
    ) {
      return node;
    }
    node = node.parentElement;
  }
  return null;
}

function ensureGlobalListeners() {
  if (globalListenersBound) return;
  globalListenersBound = true;

  document.addEventListener(
    "pointerdown",
    (ev) => {
      if (!activeInstance || !activeInstance.menuEl) return;
      const target = ev.target;
      if (activeInstance.menuEl.contains(target) || activeInstance.triggerEl.contains(target)) return;
      closeInstance(activeInstance);
    },
    true
  );

  window.addEventListener("resize", () => {
    if (activeInstance && activeInstance.menuEl) {
      positionInstance(activeInstance);
    }
  });

  window.addEventListener(
    "scroll",
    (ev) => {
      if (!activeInstance || !activeInstance.menuEl) return;
      if (activeInstance.menuEl.contains(ev.target)) return;
      const rect = activeInstance.triggerEl.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0 || rect.bottom < 0 || rect.top > window.innerHeight) {
        closeInstance(activeInstance);
        return;
      }
      const clip = findClippingAncestor(activeInstance.triggerEl);
      if (clip) {
        const clipRect = clip.getBoundingClientRect();
        if (rect.bottom < clipRect.top || rect.top > clipRect.bottom) {
          closeInstance(activeInstance);
          return;
        }
      }
      positionInstance(activeInstance);
    },
    true
  );

  window.addEventListener(
    "blur",
    () => {
      if (activeInstance) closeInstance(activeInstance);
    },
    false
  );
}

function destroyMenuElement(inst) {
  if (inst.closeTimer) {
    clearTimeout(inst.closeTimer);
    inst.closeTimer = null;
  }
  if (inst.menuEl) {
    inst.menuEl.remove();
    inst.menuEl = null;
  }
  inst.optionBtns = [];
  inst.flatOptions = [];
  inst.activeIdx = -1;
}

function closeInstance(inst, { returnFocus = false, immediate = false } = {}) {
  if (!inst) return;
  const wasActive = activeInstance === inst;
  if (wasActive) activeInstance = null;

  inst.triggerEl.setAttribute("aria-expanded", "false");

  const menu = inst.menuEl;
  if (menu) {
    if (immediate) {
      destroyMenuElement(inst);
    } else {
      menu.classList.remove("is-open");
      menu.classList.add("is-closing");
      if (inst.closeTimer) clearTimeout(inst.closeTimer);
      inst.optionBtns = [];
      inst.flatOptions = [];
      inst.activeIdx = -1;
      const cleanup = () => {
        if (inst.closeTimer) {
          clearTimeout(inst.closeTimer);
          inst.closeTimer = null;
        }
        menu.removeEventListener("transitionend", onEnd);
        if (inst.menuEl === menu) {
          menu.remove();
          inst.menuEl = null;
        }
      };
      const onEnd = (ev) => {
        if (ev.target === menu && (ev.propertyName === "transform" || ev.propertyName === "opacity")) {
          cleanup();
        }
      };
      menu.addEventListener("transitionend", onEnd);
      inst.closeTimer = setTimeout(cleanup, 190);
    }
  } else {
    inst.optionBtns = [];
    inst.flatOptions = [];
    inst.activeIdx = -1;
  }

  if (returnFocus && !inst.triggerEl.disabled) {
    inst.triggerEl.focus();
  }
}

function highlightIndex(inst, nextIdx, { scroll = true } = {}) {
  if (!inst || !inst.menuEl || !inst.optionBtns.length) return;
  if (nextIdx < 0 || nextIdx >= inst.optionBtns.length) return;
  if (inst.flatOptions[nextIdx]?.disabled) return;
  inst.activeIdx = nextIdx;
  inst.optionBtns.forEach((btn, idx) => {
    btn.classList.toggle("is-active", idx === nextIdx);
  });
  if (scroll && inst.optionBtns[nextIdx]) {
    inst.optionBtns[nextIdx].scrollIntoView({ block: "nearest" });
  }
}

function selectIndex(inst, idx) {
  if (!inst || idx < 0 || idx >= inst.flatOptions.length) return;
  const item = inst.flatOptions[idx];
  if (!item || item.disabled) return;
  const prevVal = inst.selectEl.value;
  closeInstance(inst, { returnFocus: true });
  if (prevVal !== item.value) {
    inst.selectEl.value = item.value;
    syncInstanceTrigger(inst);
    inst.selectEl.dispatchEvent(new Event("change", { bubbles: true }));
  } else {
    syncInstanceTrigger(inst);
  }
}

function positionInstance(inst) {
  const { triggerEl, menuEl, options } = inst;
  if (!triggerEl || !menuEl) return;
  const rect = triggerEl.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) {
    closeInstance(inst, { immediate: true });
    return;
  }

  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const gap = 5;
  const pad = 10;

  const minW = Number(options.minMenuWidth || 0);
  const extraW = Number(options.menuExtraWidth || 0);
  const desiredW = Math.max(rect.width + extraW, minW);
  const width = Math.min(desiredW, Math.max(120, vw - pad * 2));
  menuEl.style.width = `${Math.round(width)}px`;

  const spaceBelow = vh - rect.bottom - gap - pad;
  const spaceAbove = rect.top - gap - pad;
  const maxAllowed = Number(options.maxMenuHeight || 280);
  const openUp = spaceBelow < 200 && spaceAbove > spaceBelow;
  const maxH = Math.max(108, Math.min(maxAllowed, openUp ? spaceAbove : spaceBelow));
  menuEl.style.maxHeight = `${Math.round(maxH)}px`;
  menuEl.classList.toggle("is-open-up", openUp);

  let left = rect.left;
  if (left + width > vw - pad) left = vw - pad - width;
  if (left < pad) left = pad;
  menuEl.style.left = `${Math.round(left)}px`;

  // Anchor scale origin toward the trigger button center for natural unfolding.
  const triggerCenterX = rect.left + rect.width / 2 - left;
  const originX = Math.max(12, Math.min(width - 12, triggerCenterX));
  menuEl.style.setProperty("--menu-origin-x", `${Math.round(originX)}px`);

  const measuredH = Math.min(menuEl.scrollHeight || maxH, maxH);
  const top = openUp
    ? Math.max(pad, rect.top - gap - measuredH)
    : Math.min(vh - pad - measuredH, rect.bottom + gap);
  menuEl.style.top = `${Math.round(top)}px`;
}

function syncTriggerAria(inst) {
  const { selectEl, triggerEl } = inst;
  const labelledBy = selectEl.getAttribute("aria-labelledby");
  const ariaLabel = selectEl.getAttribute("aria-label");
  if (labelledBy) {
    triggerEl.setAttribute("aria-labelledby", labelledBy);
    triggerEl.removeAttribute("aria-label");
  } else if (ariaLabel) {
    triggerEl.setAttribute("aria-label", ariaLabel);
    triggerEl.removeAttribute("aria-labelledby");
  }
}

function syncInstanceTrigger(inst) {
  const { selectEl, triggerEl, valueEl, options } = inst;
  syncTriggerAria(inst);
  triggerEl.disabled = Boolean(selectEl.disabled);

  const selectedOpt =
    selectEl.selectedOptions && selectEl.selectedOptions[0]
      ? selectEl.selectedOptions[0]
      : Array.from(selectEl.options || []).find((o) => o.value === selectEl.value) || null;

  let displayText = selectedOpt ? selectedOpt.textContent || "" : "";
  let titleText = selectedOpt?.title || displayText;

  if (typeof options.formatTrigger === "function") {
    const custom = options.formatTrigger(selectEl.value, selectedOpt, selectEl);
    if (custom && typeof custom === "object") {
      if (custom.label != null) displayText = String(custom.label);
      if (custom.title != null) titleText = String(custom.title);
    } else if (typeof custom === "string") {
      displayText = custom;
      titleText = custom;
    }
  }

  valueEl.textContent = displayText;
  triggerEl.title = selectEl.title || titleText;
}

function buildOptionElement(inst, item, idx) {
  const isSel = item.selected;
  const btn = document.createElement("button");
  btn.type = "button";
  const classes = ["model-picker-option"];
  if (item.grouped) classes.push("is-grouped");
  if (isSel) classes.push("is-selected");
  if (item.disabled) classes.push("is-disabled");
  btn.className = classes.join(" ");
  btn.setAttribute("role", "option");
  btn.setAttribute("aria-selected", isSel ? "true" : "false");
  btn.disabled = item.disabled;
  btn.dataset.value = item.value;

  let labelText = item.label;
  let tagText = "";
  let titleText = item.title || item.label;

  if (typeof inst.options.formatOption === "function") {
    const formatted = inst.options.formatOption(item, inst.selectEl);
    if (formatted && typeof formatted === "object") {
      if (formatted.label != null) labelText = String(formatted.label);
      if (formatted.tag) tagText = String(formatted.tag);
      if (formatted.title != null) titleText = String(formatted.title);
    }
  }

  btn.title = titleText;

  const labelSpan = document.createElement("span");
  labelSpan.className = "model-picker-option-label";
  labelSpan.textContent = labelText;
  btn.appendChild(labelSpan);

  const metaSpan = document.createElement("span");
  metaSpan.className = "model-picker-option-meta";
  if (tagText) {
    const tagSpan = document.createElement("span");
    tagSpan.className = "model-picker-option-tag";
    tagSpan.textContent = tagText;
    metaSpan.appendChild(tagSpan);
  }
  const checkSpan = document.createElement("span");
  checkSpan.className = "model-picker-check";
  checkSpan.setAttribute("aria-hidden", "true");
  if (isSel) {
    checkSpan.innerHTML = CHECK_SVG;
  }
  metaSpan.appendChild(checkSpan);
  btn.appendChild(metaSpan);

  btn.addEventListener("mouseenter", () => {
    if (!item.disabled) highlightIndex(inst, idx, { scroll: false });
  });
  btn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    selectIndex(inst, idx);
  });

  return btn;
}

function openInstance(inst) {
  if (!inst || inst.triggerEl.disabled) return;
  if (activeInstance === inst && inst.menuEl && inst.menuEl.classList.contains("is-open")) {
    closeInstance(inst);
    return;
  }
  if (activeInstance && activeInstance !== inst) {
    closeInstance(activeInstance, { immediate: true });
  }
  destroyMenuElement(inst);

  const { entries, flatOptions } = readSelectStructure(inst.selectEl);
  if (!flatOptions.length) return;

  const menu = document.createElement("div");
  menu.id = inst.menuId;
  menu.className = "model-picker-menu";
  if (inst.options.menuClass) menu.classList.add(inst.options.menuClass);
  menu.setAttribute("role", "listbox");

  const labelledBy = inst.selectEl.getAttribute("aria-labelledby");
  const ariaLabel = inst.selectEl.getAttribute("aria-label");
  if (labelledBy) {
    menu.setAttribute("aria-labelledby", labelledBy);
  } else if (ariaLabel) {
    menu.setAttribute("aria-label", ariaLabel);
  }

  const btns = [];
  let flatIdx = 0;
  entries.forEach((entry, eIdx) => {
    if (entry.type === "group") {
      const grpEl = document.createElement("div");
      grpEl.className = eIdx > 0 ? "model-picker-group model-picker-group-sep" : "model-picker-group";
      grpEl.setAttribute("role", "presentation");
      grpEl.textContent = entry.label;
      menu.appendChild(grpEl);
      for (const item of entry.items) {
        const btn = buildOptionElement(inst, item, flatIdx);
        menu.appendChild(btn);
        btns.push(btn);
        flatIdx += 1;
      }
    } else {
      const btn = buildOptionElement(inst, entry.item, flatIdx);
      menu.appendChild(btn);
      btns.push(btn);
      flatIdx += 1;
    }
  });

  document.body.appendChild(menu);
  inst.menuEl = menu;
  inst.optionBtns = btns;
  inst.flatOptions = flatOptions;
  activeInstance = inst;
  inst.triggerEl.setAttribute("aria-expanded", "true");

  positionInstance(inst);

  const selIdx = flatOptions.findIndex((it) => it.selected && !it.disabled);
  const initialIdx = selIdx >= 0 ? selIdx : firstEnabledIndex(flatOptions);
  if (initialIdx >= 0) {
    highlightIndex(inst, initialIdx, { scroll: true });
  }

  // Trigger fade + slide-in transition on next paint frame.
  requestAnimationFrame(() => {
    if (inst.menuEl === menu && activeInstance === inst) {
      menu.classList.add("is-open");
    }
  });
}

function wrapSelectIfNeeded(selectEl, options) {
  let wrapper = options.wrapperEl || selectEl.closest(".model-picker");
  let triggerEl = options.triggerEl || null;
  let valueEl = options.valueEl || null;

  if (!wrapper) {
    wrapper = document.createElement("div");
    wrapper.className = "model-picker";
    if (selectEl.classList.contains("drawer-select")) {
      wrapper.classList.add("model-picker-drawer");
    } else if (selectEl.classList.contains("settings-select")) {
      wrapper.classList.add("model-picker-settings");
    }
    if (selectEl.id) {
      wrapper.dataset.selectFor = selectEl.id;
    }
    selectEl.parentNode.insertBefore(wrapper, selectEl);
    wrapper.appendChild(selectEl);
  }

  selectEl.classList.add("model-picker-native");
  selectEl.setAttribute("tabindex", "-1");
  selectEl.setAttribute("aria-hidden", "true");

  if (!triggerEl) {
    triggerEl = wrapper.querySelector(".model-picker-trigger");
  }
  if (!triggerEl) {
    triggerEl = document.createElement("button");
    triggerEl.type = "button";
    triggerEl.className = "select model-picker-trigger";
    if (selectEl.classList.contains("drawer-select")) {
      triggerEl.classList.add("drawer-select");
    }
    if (selectEl.classList.contains("settings-select")) {
      triggerEl.classList.add("settings-select");
    }
    if (selectEl.id) {
      triggerEl.id = `${selectEl.id}Trigger`;
    }
    triggerEl.setAttribute("aria-haspopup", "listbox");
    triggerEl.setAttribute("aria-expanded", "false");
    triggerEl.setAttribute("aria-controls", `${selectEl.id || "customSelect"}Menu`);

    valueEl = document.createElement("span");
    valueEl.className = "model-picker-value";
    if (selectEl.id) {
      valueEl.id = `${selectEl.id}Value`;
    }
    triggerEl.appendChild(valueEl);
    triggerEl.insertAdjacentHTML("beforeend", CHEVRON_SVG);
    wrapper.appendChild(triggerEl);
  } else if (!valueEl) {
    valueEl = triggerEl.querySelector(".model-picker-value");
  }

  return { wrapper, triggerEl, valueEl };
}

export function initCustomSelect(selectEl, options = {}) {
  if (!selectEl) return null;
  if (instances.has(selectEl)) {
    const existing = instances.get(selectEl);
    Object.assign(existing.options, options);
    syncInstanceTrigger(existing);
    return existing;
  }

  ensureGlobalListeners();

  const { wrapper, triggerEl, valueEl } = wrapSelectIfNeeded(selectEl, options);
  const menuId = triggerEl.getAttribute("aria-controls") || `${selectEl.id || "customSelect"}Menu`;

  const inst = {
    selectEl,
    wrapperEl: wrapper,
    triggerEl,
    valueEl,
    menuId,
    options: { ...options },
    menuEl: null,
    optionBtns: [],
    flatOptions: [],
    activeIdx: -1,
    closeTimer: null,
    observer: null,
  };

  triggerEl.addEventListener("click", (ev) => {
    ev.stopPropagation();
    openInstance(inst);
  });

  triggerEl.addEventListener("keydown", (ev) => {
    const isOpen = activeInstance === inst && Boolean(inst.menuEl);
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      if (!isOpen) {
        openInstance(inst);
        return;
      }
      const delta = ev.key === "ArrowDown" ? 1 : -1;
      const start = inst.activeIdx >= 0 ? inst.activeIdx : delta > 0 ? -1 : 0;
      const next = nextEnabledIndex(inst.flatOptions, start, delta);
      if (next >= 0) highlightIndex(inst, next, { scroll: true });
      return;
    }
    if (ev.key === "Home" && isOpen) {
      ev.preventDefault();
      const idx = firstEnabledIndex(inst.flatOptions);
      if (idx >= 0) highlightIndex(inst, idx, { scroll: true });
      return;
    }
    if (ev.key === "End" && isOpen) {
      ev.preventDefault();
      const idx = lastEnabledIndex(inst.flatOptions);
      if (idx >= 0) highlightIndex(inst, idx, { scroll: true });
      return;
    }
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      if (!isOpen) {
        openInstance(inst);
      } else if (inst.activeIdx >= 0) {
        selectIndex(inst, inst.activeIdx);
      }
      return;
    }
    if (ev.key === "Escape" && isOpen) {
      ev.preventDefault();
      ev.stopPropagation();
      closeInstance(inst, { returnFocus: true });
      return;
    }
    if (ev.key === "Tab" && isOpen) {
      closeInstance(inst);
    }
  });

  selectEl.addEventListener("change", () => {
    syncInstanceTrigger(inst);
  });

  if (typeof MutationObserver === "function") {
    const observer = new MutationObserver(() => {
      syncInstanceTrigger(inst);
      if (activeInstance === inst && inst.menuEl) {
        // Refresh open menu if options changed underneath.
        const openNow = inst.menuEl.classList.contains("is-open");
        if (openNow && !inst.triggerEl.disabled) {
          closeInstance(inst, { immediate: true });
          openInstance(inst);
        } else {
          closeInstance(inst, { immediate: true });
        }
      }
    });
    observer.observe(selectEl, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ["disabled", "selected", "title", "aria-label", "aria-labelledby"],
    });
    inst.observer = observer;
  }

  instances.set(selectEl, inst);
  syncInstanceTrigger(inst);
  return inst;
}

export function syncCustomSelect(selectEl) {
  const inst = instances.get(selectEl);
  if (inst) syncInstanceTrigger(inst);
}

export function syncAllCustomSelects() {
  for (const inst of instances.values()) {
    syncInstanceTrigger(inst);
  }
}

export function closeAllCustomSelects({ returnFocus = false, immediate = false } = {}) {
  if (activeInstance) {
    closeInstance(activeInstance, { returnFocus, immediate });
  }
}

export function hasOpenCustomSelect() {
  return Boolean(activeInstance && activeInstance.menuEl);
}
