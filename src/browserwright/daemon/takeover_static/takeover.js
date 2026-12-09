(function () {
  const root = document.getElementById("handoff-app");
  if (!root) return;
  const handoffId = root.dataset.handoffId;
  if (!handoffId) return;

  const geom = window.bwTakeoverGeom;

  const badgeEl = document.getElementById("state-badge");
  const domainEl = document.getElementById("current-domain");
  const urlEl = document.getElementById("current-url");
  const timerEl = document.getElementById("time-left");
  const actionsEl = document.getElementById("action-buttons");
  const noteEl = document.getElementById("status-note");
  const stageEl = document.getElementById("live-stage");
  const viewportEl = document.getElementById("live-viewport");
  const frameImg = document.getElementById("live-frame");
  const zoomResetBtn = document.getElementById("zoom-reset");
  const fullscreenBtn = document.getElementById("fullscreen-btn");
  const passkeyBannerEl = document.getElementById("passkey-banner");
  const passkeyDismissBtn = document.getElementById("passkey-banner-dismiss");
  const noFramesHintEl = document.getElementById("no-frames-hint");
  const loadingEl = document.getElementById("stage-loading");
  const tabBarEl = document.getElementById("tab-bar");
  const addressForm = document.getElementById("address-form");
  const addressInput = document.getElementById("address-input");
  const addressGoBtn = document.getElementById("address-go");

  const dialogBackdrop = document.getElementById("js-dialog-backdrop");
  const dialogTypeEl = document.getElementById("js-dialog-type");
  const dialogDomainEl = document.getElementById("js-dialog-domain");
  const dialogTitleEl = document.getElementById("js-dialog-title");
  const dialogMsgEl = document.getElementById("js-dialog-message");
  const dialogInputEl = document.getElementById("js-dialog-input");
  const dialogCancelBtn = document.getElementById("js-dialog-cancel");
  const dialogOkBtn = document.getElementById("js-dialog-ok");
  const proxyInput = document.getElementById("proxy-input");
  const proxyFocusRing = document.getElementById("proxy-focus-ring");
  const keyboardBtn = document.getElementById("keyboard-btn");
  const vaultBtn = document.getElementById("vault-btn");
  const vaultBackdrop = document.getElementById("vault-backdrop");
  const vaultDomain = document.getElementById("vault-domain");
  const vaultQuery = document.getElementById("vault-query");
  const vaultResults = document.getElementById("vault-results");
  const vaultStatus = document.getElementById("vault-status");
  const vaultRetry = document.getElementById("vault-retry");
  const vaultConfirm = document.getElementById("vault-confirm");
  let vaultBinding = null;
  let vaultSelection = null;
  let vaultWaiting = false;

  let expiresAt = Number(root.dataset.expiresAt || "0");
  let currentState = root.dataset.state || "pending";
  let ws = null;

  // Live view & interactive state
  let frameCount = 0;
  let lastFrameAt = 0;
  let lastFrameTargetId = "";
  let lastFrameFocusGen = 0;
  let lastFrameMeta = null;
  let pendingFrameMeta = null;
  let gapEpoch = 0;
  let currentTab = { targetId: "", focusGen: 0, url: "", title: "" };
  let sessionTabs = [];
  let activeDialog = null;
  let zoomState = { scale: 1, tx: 0, ty: 0 };
  let isFullscreen = false;
  let dismissedPasskeyUrl = "";
  let currentBlobUrl = null;
  let previousBlobUrl = null;
  let noFramesTimer = null;
  const NO_FRAMES_TIMEOUT_MS = 5000;
  // Phone keyboard input (#155): remote editable rects and the proxy state.
  let editables = [];
  let editablesTargetId = "";
  let editablesFocusGen = 0;
  let proxyBinding = null;
  let compositionBinding = null;
  let focusRequestCounter = 0;
  let pendingAction = null;
  let localUndelivered = false;
  let inputFailureNotice = false;
  let proxyFieldRect = null;
  let proxyFieldScroll = { x: 0, y: 0 };
  const STALE_INPUT_MESSAGE = "Focus moved; tap the field again";
  let composing = false;
  let lastCompositionText = "";
  let compositionEchoTimer = null;
  let suppressNextDelete = false;

  function applyZoomState(next) {
    zoomState = {
      scale: Number(next.scale) || 1,
      tx: Number(next.tx) || 0,
      ty: Number(next.ty) || 0,
    };
    if (viewportEl) {
      viewportEl.style.transform =
        "translate(" +
        zoomState.tx +
        "px, " +
        zoomState.ty +
        "px) scale(" +
        zoomState.scale +
        ")";
    }
    if (zoomResetBtn) {
      if (zoomState.scale > 1.05) {
        zoomResetBtn.textContent = zoomState.scale.toFixed(1) + "× Reset";
        zoomResetBtn.hidden = false;
      } else {
        zoomResetBtn.hidden = true;
      }
    }
    refreshProxyFocusRing();
    return Object.assign({}, zoomState);
  }

  function resetZoom() {
    return applyZoomState({ scale: 1, tx: 0, ty: 0 });
  }

  function setZoom(scale, tx, ty) {
    const rect = stageEl ? stageEl.getBoundingClientRect() : { width: 0, height: 0 };
    if (geom) {
      return applyZoomState(geom.clampPan(scale, tx || 0, ty || 0, rect.width, rect.height));
    }
    return applyZoomState({ scale: scale, tx: tx || 0, ty: ty || 0 });
  }

  // E2E inspection and zoom helper hook (in-memory only; never persisted).
  Object.defineProperty(window, "__bwTakeover", {
    configurable: false,
    enumerable: true,
    value: Object.freeze({
      get frames() {
        return frameCount;
      },
      get lastFrameAt() {
        return lastFrameAt;
      },
      get lastFrameTargetId() { return lastFrameTargetId; },
      get lastFrameFocusGen() { return lastFrameFocusGen; },
      get lastFrameMeta() {
        return lastFrameMeta ? Object.assign({}, lastFrameMeta) : null;
      },
      get tab() {
        return Object.assign({}, currentTab);
      },
      get tabs() {
        return sessionTabs.map(function (t) {
          return Object.assign({}, t);
        });
      },
      get dialog() {
        return activeDialog ? Object.assign({}, activeDialog) : null;
      },
      get zoom() {
        return Object.assign({}, zoomState);
      },
      get editables() {
        return editables.map(function (r) {
          return Object.assign({}, r);
        });
      },
      get proxy() {
        if (!proxyInput) return null;
        const r = proxyInput.getBoundingClientRect();
        return {
          active: document.activeElement === proxyInput,
          type: proxyInput.type,
          autocomplete: proxyInput.getAttribute("autocomplete"),
          inputmode: proxyInput.getAttribute("inputmode"),
          enterkeyhint: proxyInput.getAttribute("enterkeyhint"),
          rect: { left: r.left, top: r.top, width: r.width, height: r.height },
        };
      },
      get wsState() {
        return ws ? ws.readyState : WebSocket.CLOSED;
      },
      get state() {
        return currentState;
      },
      setZoom: setZoom,
    }),
  });

  function domainFromUrl(url) {
    if (!url) return "";
    try {
      const parsed = new URL(url);
      if (parsed.hostname) {
        return parsed.port ? parsed.hostname + ":" + parsed.port : parsed.hostname;
      }
    } catch (_err) {
      // fall back to raw string
    }
    return url;
  }

  function clearNoFramesTimer() {
    if (noFramesTimer !== null) {
      clearTimeout(noFramesTimer);
      noFramesTimer = null;
    }
  }

  function showNoFramesHintNow() {
    clearNoFramesTimer();
    if (loadingEl) loadingEl.hidden = true;
    if (noFramesHintEl) noFramesHintEl.hidden = false;
  }

  function scheduleNoFramesHint() {
    clearNoFramesTimer();
    if (currentState !== "pending") return;
    noFramesTimer = setTimeout(function () {
      noFramesTimer = null;
      if (currentState !== "pending") return;
      showNoFramesHintNow();
    }, NO_FRAMES_TIMEOUT_MS);
  }

  function hideNoFramesHint() {
    clearNoFramesTimer();
    if (noFramesHintEl) noFramesHintEl.hidden = true;
    if (loadingEl) loadingEl.hidden = true;
  }

  function formatRemaining(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return m > 0 ? m + "m " + String(r).padStart(2, "0") + "s" : r + "s";
  }

  function updateTimer() {
    if (!timerEl) return;
    if (currentState !== "pending") {
      timerEl.textContent = "ended";
      return;
    }
    const left = expiresAt - Date.now() / 1000;
    timerEl.textContent = formatRemaining(left) + " left";
  }

  function isPasskeyChallengeUrl(url) {
    if (!url || typeof url !== "string") return false;
    try {
      const parsed = new URL(url);
      const path = (parsed.pathname || "").toLowerCase();
      return (
        path.indexOf("/challenge/pk") !== -1 ||
        path.indexOf("/webauthn") !== -1 ||
        path.indexOf("/passkey") !== -1
      );
    } catch (_e) {
      const lower = url.toLowerCase();
      return (
        lower.indexOf("/challenge/pk") !== -1 ||
        lower.indexOf("/webauthn") !== -1 ||
        lower.indexOf("/passkey") !== -1
      );
    }
  }

  function updatePasskeyBanner(url) {
    if (!passkeyBannerEl) return;
    if (currentState !== "pending" || !isPasskeyChallengeUrl(url)) {
      passkeyBannerEl.hidden = true;
      if (!isPasskeyChallengeUrl(url)) {
        dismissedPasskeyUrl = "";
      }
      return;
    }
    passkeyBannerEl.hidden = dismissedPasskeyUrl === url;
  }

  function setFullscreen(active) {
    if (!stageEl) return;
    isFullscreen = Boolean(active);
    stageEl.classList.toggle("is-fullscreen", isFullscreen);
    document.body.classList.toggle("stage-fullscreen", isFullscreen);
    if (fullscreenBtn) {
      fullscreenBtn.textContent = isFullscreen ? "Exit fullscreen" : "Fullscreen";
      fullscreenBtn.setAttribute("aria-pressed", isFullscreen ? "true" : "false");
    }
    if (zoomState.scale > 1.001 && geom) {
      const rect = stageEl.getBoundingClientRect();
      applyZoomState(geom.clampPan(zoomState.scale, zoomState.tx, zoomState.ty, rect.width, rect.height));
    }
    refreshProxyFocusRing();
  }

  if (fullscreenBtn) {
    fullscreenBtn.addEventListener("pointerdown", function (ev) {
      ev.stopPropagation();
    });
    fullscreenBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      setFullscreen(!isFullscreen);
    });
  }

  if (passkeyDismissBtn) {
    passkeyDismissBtn.addEventListener("click", function () {
      dismissedPasskeyUrl = currentTab.url || (urlEl ? urlEl.textContent : "") || "__dismissed__";
      if (passkeyBannerEl) passkeyBannerEl.hidden = true;
    });
  }

  window.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && isFullscreen) {
      if ((dialogBackdrop && !dialogBackdrop.hidden) || (vaultBackdrop && !vaultBackdrop.hidden)) {
        return;
      }
      setFullscreen(false);
    }
  });

  window.addEventListener("resize", function () {
    if (stageEl && zoomState.scale > 1.001 && geom) {
      const rect = stageEl.getBoundingClientRect();
      applyZoomState(geom.clampPan(zoomState.scale, zoomState.tx, zoomState.ty, rect.width, rect.height));
    }
    refreshProxyFocusRing();
  });

  function updateDomainAndUrlDisplay(url) {
    const dom = domainFromUrl(url);
    if (vaultDomain) vaultDomain.textContent = dom;
    if (domainEl && dom) {
      domainEl.textContent = dom;
      document.title = "Handoff — " + dom;
    }
    if (urlEl) {
      urlEl.textContent = url || "";
    }
    if (addressInput && document.activeElement !== addressInput && url) {
      addressInput.value = url;
    }
    updatePasskeyBanner(url);
  }

  if (urlEl && urlEl.textContent) {
    updatePasskeyBanner(urlEl.textContent);
  }

  // The daemon says when the picture stopped without a new tab taking over
  // (a failed or abandoned switch, a failed stream restart). A static page
  // legitimately sends no frames, so only this signal (or waiting for a
  // first frame) starts the no-frames countdown; the next frame clears it.
  function applyStreamUpdate(msg) {
    if (msg.active) return;
    gapEpoch += 1;
    if (msg.reason === "hidden") {
      showNoFramesHintNow();
      return;
    }
    // One countdown per gap: repeated notices while the stream stays down
    // (a restart failing on every poll) must not keep pushing the hint out.
    const hintShown = noFramesHintEl && !noFramesHintEl.hidden;
    if (noFramesTimer === null && !hintShown) scheduleNoFramesHint();
  }

  function applyTabUpdate(msg) {
    if (msg.gone) {
      gapEpoch += 1;
      currentTab = { targetId: "", focusGen: 0, url: "", title: "" };
      invalidateProxy(true);
      cancelPendingTap();
      lastFrameTargetId = "";
      clearEditables();
      resetZoom();
      if (frameImg) frameImg.hidden = true;
      showNoFramesHintNow();
      return;
    }
    const prevTargetId = currentTab.targetId;
    const nextTargetId = typeof msg.targetId === "string" ? msg.targetId : currentTab.targetId;
    const nextFocusGen = Number.isInteger(msg.focusGen) ? msg.focusGen : currentTab.focusGen;
    const changedGeneration = currentTab.focusGen > 0 && nextFocusGen !== currentTab.focusGen;
    const nextUrl = typeof msg.url === "string" ? msg.url : currentTab.url;
    const nextTitle = typeof msg.title === "string" ? msg.title : currentTab.title;
    // Compare against currentTab.targetId (not lastFrameTargetId) so switching
    // to a tab that has not produced a frame yet is always detected accurately.
    const switchedTarget = geom
      ? geom.isTabSwitch(prevTargetId, nextTargetId)
      : Boolean(nextTargetId) && Boolean(prevTargetId) && nextTargetId !== prevTargetId;

    currentTab = {
      targetId: nextTargetId,
      focusGen: nextFocusGen,
      url: nextUrl,
      title: nextTitle,
    };

    if (switchedTarget || changedGeneration) {
      invalidateProxy(true);
      clearEditables();
      cancelPendingTap();
    }
    updateDomainAndUrlDisplay(nextUrl);

    if (switchedTarget) {
      resetZoom();
      clearEditables();
      // Wait for a frame from the newly focused tab; show E4 hint if none arrives.
      scheduleNoFramesHint();
    }
  }

  function renderTabs(tabs) {
    sessionTabs = Array.isArray(tabs) ? tabs : [];
    if (!tabBarEl) return;
    if (sessionTabs.length === 0) {
      tabBarEl.innerHTML = "";
      tabBarEl.hidden = true;
      return;
    }
    tabBarEl.hidden = false;
    tabBarEl.innerHTML = "";
    sessionTabs.forEach(function (tab, idx) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab-pill" + (tab.shown ? " active" : "");
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", tab.shown ? "true" : "false");
      btn.dataset.targetId = tab.targetId || "";
      btn.disabled = currentState !== "pending";
      const label =
        (tab.title && tab.title.trim()) ||
        domainFromUrl(tab.url || "") ||
        "Tab " + (idx + 1);
      btn.textContent = label;
      btn.title = tab.url || label;
      tabBarEl.appendChild(btn);
    });

    const shownTab = sessionTabs.find(function (t) {
      return t.shown;
    });
    if (shownTab && shownTab.url && shownTab.targetId === currentTab.targetId) {
      if (shownTab.url !== currentTab.url || shownTab.title !== currentTab.title) {
        currentTab = {
          targetId: shownTab.targetId,
          focusGen: currentTab.focusGen,
          url: shownTab.url,
          title: shownTab.title || "",
        };
        updateDomainAndUrlDisplay(shownTab.url);
      }
    }
  }

  function showDialogModal(msg) {
    // The same dialog can be announced again (tab switch, viewer replay).
    // Re-rendering would reset the prompt text the user is typing.
    if (
      activeDialog &&
      msg.dialogId &&
      activeDialog.dialogId === msg.dialogId &&
      dialogBackdrop &&
      !dialogBackdrop.hidden
    ) {
      return;
    }
    activeDialog = {
      dialogType: msg.dialogType || "alert",
      message: msg.message || "",
      defaultPrompt: msg.defaultPrompt || "",
      targetId: msg.targetId || currentTab.targetId || "",
      dialogId: msg.dialogId || "",
    };
    if (!dialogBackdrop) return;
    const dtype = activeDialog.dialogType;
    if (dialogTypeEl) dialogTypeEl.textContent = dtype;
    if (dialogDomainEl) dialogDomainEl.textContent = domainFromUrl(currentTab.url) || "";
    if (dialogTitleEl) {
      dialogTitleEl.textContent =
        dtype === "prompt"
          ? "Page prompt"
          : dtype === "confirm"
          ? "Confirm action"
          : "Page alert";
    }
    if (dialogMsgEl) dialogMsgEl.textContent = activeDialog.message;
    if (dialogInputEl) {
      const isPrompt = dtype === "prompt";
      dialogInputEl.hidden = !isPrompt;
      dialogInputEl.value = isPrompt ? activeDialog.defaultPrompt : "";
    }
    if (dialogCancelBtn) {
      dialogCancelBtn.hidden = dtype === "alert";
      dialogCancelBtn.disabled = false;
    }
    if (dialogOkBtn) {
      dialogOkBtn.disabled = false;
    }
    dialogBackdrop.hidden = false;
    if (dialogInputEl && !dialogInputEl.hidden) {
      try {
        dialogInputEl.focus();
      } catch (_err) {
        // ignore focus errors on mobile
      }
    }
  }

  function hideDialogModal() {
    activeDialog = null;
    if (dialogBackdrop) {
      dialogBackdrop.hidden = true;
    }
  }

  function handleBinaryFrame(data) {
    if (!frameImg) return;
    const blob =
      data instanceof Blob
        ? data.type
          ? data
          : new Blob([data], { type: "image/jpeg" })
        : new Blob([data], { type: "image/jpeg" });

    const nextUrl = URL.createObjectURL(blob);
    if (previousBlobUrl) {
      URL.revokeObjectURL(previousBlobUrl);
    }
    previousBlobUrl = currentBlobUrl;
    currentBlobUrl = nextUrl;

    const header = pendingFrameMeta;
    const receivedGapEpoch = gapEpoch;
    pendingFrameMeta = null;
    frameImg.onload = function () {
      if (frameImg.src !== nextUrl || !header || receivedGapEpoch !== gapEpoch ||
          header.gapEpoch !== gapEpoch) return;
      // Commit routing metadata only with the JPEG that actually loaded, not
      // with newer tab/editable state or a still-decoding replacement frame.
      frameImg.hidden = false;
      frameCount += 1;
      lastFrameAt = Date.now();
      lastFrameTargetId = typeof header.targetId === "string" ? header.targetId : "";
      lastFrameFocusGen = Number.isInteger(header.focusGen) ? header.focusGen : 0;
      lastFrameMeta = header.metadata || {};
      hideNoFramesHint();
      refreshProxyFocusRing();
    };
    frameImg.src = nextUrl;
  }

  function renderState(msg) {
    currentState = msg.state || currentState;
    if (typeof msg.expires_at === "number") {
      expiresAt = msg.expires_at;
    }
    if (domainEl && msg.domain) {
      domainEl.textContent = msg.domain;
    }
    if (!currentTab.url && typeof msg.url === "string" && msg.url) {
      currentTab = {
        targetId: currentTab.targetId,
        focusGen: currentTab.focusGen,
        url: msg.url,
        title: typeof msg.title === "string" ? msg.title : currentTab.title,
      };
      updateDomainAndUrlDisplay(msg.url);
    }
    if (badgeEl) {
      badgeEl.textContent = currentState;
      badgeEl.className = "badge " + (currentState === "pending" ? "pending" : "ended");
    }
    if (currentState !== "pending") {
      if (isFullscreen) setFullscreen(false);
      if (passkeyBannerEl) passkeyBannerEl.hidden = true;
      hideNoFramesHint();
      hideDialogModal();
      if (addressInput) addressInput.disabled = true;
      if (addressGoBtn) addressGoBtn.disabled = true;
      if (keyboardBtn) keyboardBtn.disabled = true;
      if (vaultBtn) vaultBtn.disabled = true;
      if (vaultBackdrop) vaultBackdrop.hidden = true;
      vaultBinding = null;
      vaultSelection = null;
      if (proxyInput) {
        proxyInput.value = "";
        proxyInput.blur();
        proxyInput.disabled = true;
      }
      clearEditables();
      if (tabBarEl) {
        tabBarEl.querySelectorAll("button").forEach(function (b) {
          b.disabled = true;
        });
      }
      if (actionsEl) {
        actionsEl.innerHTML = "";
        actionsEl.style.display = "none";
      }
      if (noteEl) {
        let text = "This handoff has ended (" + currentState + ").";
        if (msg.final && msg.final.url) {
          text += " Final page: " + msg.final.url;
        }
        noteEl.textContent = text;
      }
    }
    updateTimer();
  }

  function sendJson(payload) {
    if (!ws || ws.readyState !== WebSocket.OPEN || currentState !== "pending") return false;
    ws.send(JSON.stringify(payload));
    return true;
  }

  function enableActionButtons() {
    if (actionsEl && currentState === "pending") {
      actionsEl.querySelectorAll("button").forEach(function (button) { button.disabled = false; });
    }
  }

  function finishLocalInputFlush() {
    if (!pendingAction) return;
    if (proxyBinding && proxyBinding.bindingId === null && proxyBinding.pending.length) return;
    const action = pendingAction;
    pendingAction = null;
    if (action === "handback" && localUndelivered) {
      localUndelivered = false;
      if (noteEl) noteEl.textContent = "Some input didn't reach the page — check it, then hand back again";
      enableActionButtons();
      return;
    }
    sendJson({type: action});
  }

  function sendAction(type) {
    if (!ws || ws.readyState !== WebSocket.OPEN || pendingAction) return;
    flushPendingTap();
    if (actionsEl) actionsEl.querySelectorAll("button").forEach(function (button) { button.disabled = true; });
    pendingAction = type;
    finishLocalInputFlush();
  }

  // ---- Action buttons, tab bar, address bar, JS dialog modal --------------

  if (actionsEl) {
    actionsEl.addEventListener("click", function (ev) {
      const btn = ev.target.closest("button[data-action]");
      if (!btn) return;
      sendAction(btn.dataset.action);
    });
  }

  if (tabBarEl) {
    tabBarEl.addEventListener("click", function (ev) {
      const btn = ev.target.closest("button.tab-pill");
      if (!btn || btn.disabled) return;
      const tid = btn.dataset.targetId;
      if (!tid || tid === currentTab.targetId) return;
      if (noteEl) noteEl.textContent = "";
      sendJson({ type: "switch", targetId: tid });
    });
  }

  if (addressForm && addressInput) {
    addressForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (currentState !== "pending") return;
      const val = addressInput.value.trim();
      if (!val) return;
      if (noteEl) noteEl.textContent = "";
      sendJson({ type: "navigate", url: val });
      try {
        addressInput.blur();
      } catch (_err) {
        // ignore
      }
    });
  }

  if (zoomResetBtn) {
    zoomResetBtn.addEventListener("pointerdown", function (ev) {
      ev.stopPropagation();
    });
    zoomResetBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      resetZoom();
    });
  }

  function sendDialogAnswer(accept) {
    if (!activeDialog) return;
    const payload = {
      type: "dialog-answer",
      accept: Boolean(accept),
      targetId: activeDialog.targetId,
      dialogId: activeDialog.dialogId,
    };
    if (activeDialog.dialogType === "prompt" && dialogInputEl) {
      payload.promptText = dialogInputEl.value;
    }
    if (dialogOkBtn) dialogOkBtn.disabled = true;
    if (dialogCancelBtn) dialogCancelBtn.disabled = true;
    sendJson(payload);
  }

  if (dialogOkBtn) {
    dialogOkBtn.addEventListener("click", function () {
      sendDialogAnswer(true);
    });
  }
  if (dialogCancelBtn) {
    dialogCancelBtn.addEventListener("click", function () {
      sendDialogAnswer(false);
    });
  }
  if (dialogInputEl) {
    dialogInputEl.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        sendDialogAnswer(true);
      }
    });
  }

  // ---- Phone keyboard input (#155): editables, proxy input, IME pipeline --

  function normalizeEditableRect(raw) {
    if (!raw || typeof raw !== "object") return null;
    const x = Number(raw.x);
    const y = Number(raw.y);
    const w = Number(raw.w);
    const h = Number(raw.h);
    if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) return null;
    function attr(name) {
      return typeof raw[name] === "string" ? raw[name] : "";
    }
    return {
      x: x,
      y: y,
      w: w,
      h: h,
      type: attr("type") || "text",
      autocomplete: attr("autocomplete"),
      inputmode: attr("inputmode"),
      enterkeyhint: attr("enterkeyhint"),
      disabled: raw.disabled === true,
      readonly: raw.readonly === true,
    };
  }

  function applyEditables(msg) {
    if (!msg || !Array.isArray(msg.rects)) return;
    if (msg.targetId !== currentTab.targetId || msg.focusGen !== currentTab.focusGen) return;
    const cleaned = [];
    for (let i = 0; i < msg.rects.length; i++) {
      const r = normalizeEditableRect(msg.rects[i]);
      if (r) cleaned.push(r);
    }
    editables = cleaned;
    editablesTargetId = typeof msg.targetId === "string" ? msg.targetId : "";
    editablesFocusGen = msg.focusGen;
  }

  function clearEditables() {
    editables = [];
    editablesTargetId = "";
    editablesFocusGen = 0;
  }

  function discardLocalBinding(binding) {
    if (!binding) return;
    if (binding.pending.length) localUndelivered = true;
    binding.pending.length = 0;
    binding.invalid = true;
  }

  function clearProxyBinding() {
    discardLocalBinding(proxyBinding);
    proxyBinding = null;
    proxyFieldRect = null;
    if (proxyFocusRing) proxyFocusRing.hidden = true;
    if (proxyInput) {
      delete proxyInput.dataset.targetId;
      delete proxyInput.dataset.focusGen;
      delete proxyInput.dataset.bindingId;
    }
    finishLocalInputFlush();
  }

  function invalidateProxy(notify) {
    const wasBound = Boolean(proxyBinding);
    clearProxyBinding();
    if (proxyInput) {
      proxyInput.value = "";
      proxyInput.blur();
    }
    if (notify && wasBound && noteEl) noteEl.textContent = STALE_INPUT_MESSAGE;
  }

  function editableAtRemotePoint(x, y) {
    // Later DOM nodes win; the daemon returns document order.
    for (let i = editables.length - 1; i >= 0; i--) {
      const r = editables[i];
      if (x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h) return r;
    }
    return null;
  }

  function proxyTypeFor(editable) {
    if (!editable) return "text";
    if (editable.type === "password") return "password";
    if (editable.type === "email") return "email";
    if (editable.type === "tel") return "tel";
    if (editable.type === "url") return "url";
    // number/search/textarea/contenteditable -> plain text proxy; inputmode is
    // mirrored (number without one gets numeric below).
    return "text";
  }

  function setOrRemoveAttr(el, name, value) {
    if (typeof value === "string" && value) el.setAttribute(name, value);
    else el.removeAttribute(name);
  }

  function remoteRectToClient(rect, imgRect, meta, natW, natH) {
    if (!geom || !rect) return null;
    const fitted = geom.fittedImageRect(imgRect, natW, natH);
    if (!fitted || fitted.width <= 0 || fitted.height <= 0) return null;
    const dw = Number(meta.deviceWidth) || Number(natW) || 0;
    if (dw <= 0) return null;
    // Match tap geometry: JPEG row zero is remote y=0. offsetTop is only
    // DevTools display chrome, and both axes use the width-derived DIP scale.
    const scale = fitted.width / dw;
    return {
      left: fitted.left + rect.x * scale,
      top: fitted.top + rect.y * scale,
      width: rect.w * scale,
      height: rect.h * scale,
    };
  }

  function positionProxyInput(clientRect) {
    if (!proxyInput) return;
    const stage = stageEl ? stageEl.getBoundingClientRect() : {left: 0, top: 0, width: 0, height: 0};
    const rect = clientRect || {
      left: stage.left + stage.width / 2, top: stage.top + stage.height / 2,
      width: 1, height: 1,
    };
    // Keep the transparent, >=16px-font input inside the visual viewport so
    // raising the iOS keyboard does not scroll the takeover page.
    const left = Math.max(0, Math.min(window.innerWidth - 1, rect.left));
    const top = Math.max(0, Math.min(window.innerHeight - 1, rect.top));
    proxyInput.style.left = left + "px";
    proxyInput.style.top = top + "px";
    proxyInput.style.width = Math.max(1, Math.min(window.innerWidth - left, rect.width)) + "px";
    proxyInput.style.height = Math.max(1, Math.min(window.innerHeight - top, rect.height)) + "px";
    if (proxyFocusRing) {
      ["left", "top", "width", "height"].forEach(function (name) {
        proxyFocusRing.style[name] = proxyInput.style[name];
      });
    }
  }

  function refreshProxyFocusRing() {
    if (!proxyFocusRing) return;
    if (!proxyBinding || !proxyFieldRect || !frameImg ||
        document.activeElement !== proxyInput) {
      proxyFocusRing.hidden = true;
      return;
    }
    const meta = lastFrameMeta || {};
    const rect = Object.assign({}, proxyFieldRect, {
      x: proxyFieldRect.x + proxyFieldScroll.x - (Number(meta.scrollOffsetX) || 0),
      y: proxyFieldRect.y + proxyFieldScroll.y - (Number(meta.scrollOffsetY) || 0),
    });
    const mapped = remoteRectToClient(rect, frameImg.getBoundingClientRect(), meta,
      frameImg.naturalWidth, frameImg.naturalHeight);
    if (!mapped) {
      proxyFocusRing.hidden = true;
      return;
    }
    positionProxyInput(mapped);
    proxyFocusRing.hidden = false;
  }

  function focusProxy(editable, clientRect, binding) {
    if (!proxyInput || !binding) return;
    const targetId = binding.targetId;
    const focusGen = binding.focusGen;
    if (!targetId || !Number.isInteger(focusGen) || focusGen < 1) return;
    discardLocalBinding(proxyBinding);
    inputFailureNotice = false;
    proxyBinding = null;
    proxyInput.blur();
    if (editable) {
      proxyInput.type = proxyTypeFor(editable);
      setOrRemoveAttr(proxyInput, "autocomplete", editable.autocomplete);
      let inputmode = editable.inputmode;
      if (!inputmode && editable.type === "number") inputmode = "numeric";
      setOrRemoveAttr(proxyInput, "inputmode", inputmode);
      setOrRemoveAttr(proxyInput, "enterkeyhint", editable.enterkeyhint);
    } else {
      proxyInput.type = "text";
      setOrRemoveAttr(proxyInput, "autocomplete", "off");
      setOrRemoveAttr(proxyInput, "inputmode", "");
      setOrRemoveAttr(proxyInput, "enterkeyhint", "");
    }
    proxyInput.value = "";
    proxyFieldRect = editable ? Object.assign({}, editable) : null;
    proxyFieldScroll = {
      x: Number(lastFrameMeta && lastFrameMeta.scrollOffsetX) || 0,
      y: Number(lastFrameMeta && lastFrameMeta.scrollOffsetY) || 0,
    };
    positionProxyInput(clientRect);
    proxyBinding = binding;
    proxyInput.dataset.targetId = targetId;
    proxyInput.dataset.focusGen = String(focusGen);
    delete proxyInput.dataset.bindingId;
    try {
      // Called synchronously inside the user gesture (iOS requirement).
      proxyInput.focus();
    } catch (_err) {
      // focus can fail on non-interactive documents; taps still click remotely
    }
    refreshProxyFocusRing();
  }

  if (frameImg) frameImg.addEventListener("load", refreshProxyFocusRing);
  window.addEventListener("resize", refreshProxyFocusRing);

  function newLocalBinding(targetId, focusGen) {
    return {targetId: targetId, focusGen: focusGen, requestId: ++focusRequestCounter,
      bindingId: null, pending: [], invalid: false};
  }

  function routingPayload(binding) {
    return {targetId: binding.targetId, focusGen: binding.focusGen,
      bindingId: binding.bindingId};
  }

  function applyBindingAck(msg) {
    const binding = proxyBinding;
    if (!binding || binding.invalid || binding.requestId !== msg.requestId ||
        binding.targetId !== msg.targetId || binding.focusGen !== msg.focusGen) return;
    if (!Number.isInteger(msg.bindingId)) return;
    binding.bindingId = msg.bindingId;
    if (proxyInput) proxyInput.dataset.bindingId = String(msg.bindingId);
    const waiting = binding.pending.splice(0);
    waiting.forEach(function (payload) {
      if (!sendJson(Object.assign({}, payload, routingPayload(binding)))) localUndelivered = true;
    });
    finishLocalInputFlush();
  }

  function sendBoundInput(payload, binding) {
    binding = binding === undefined ? proxyBinding : binding;
    if (!binding || binding.invalid || binding !== proxyBinding) {
      if (noteEl && currentState === "pending") noteEl.textContent = STALE_INPUT_MESSAGE;
      if (payload.type === "insert") localUndelivered = true;
      return false;
    }
    if (binding.bindingId === null) {
      binding.pending.push(payload); // memory only, never logged/persisted
      return true;
    }
    return sendJson(Object.assign({}, payload, routingPayload(binding)));
  }

  function sendInsert(text, binding) {
    if (typeof text !== "string" || !text) return;
    sendBoundInput({ type: "insert", text: text }, binding);
  }

  function commitProxyText(text, binding) {
    const value = typeof text === "string" ? text : "";
    if (!value) return;
    if (proxyInput) proxyInput.value = "";
    sendInsert(value, binding);
  }

  function sendKey(key, shift) {
    if (key === "Tab") {
      // The remote field changes without a new local hit-test; don't leave a
      // misleading ring over the old field. Keep the target/document binding.
      proxyFieldRect = null;
      if (proxyFocusRing) proxyFocusRing.hidden = true;
    }
    sendBoundInput({ type: "key", key: key, shift: Boolean(shift) });
  }

  if (proxyInput) {
    proxyInput.addEventListener("blur", clearProxyBinding);
    proxyInput.addEventListener("compositionstart", function () {
      composing = true;
      compositionBinding = proxyBinding;
    });
    proxyInput.addEventListener("compositionupdate", function () {
      composing = true;
    });
    proxyInput.addEventListener("compositionend", function (ev) {
      composing = false;
      const text = ev && typeof ev.data === "string" ? ev.data : "";
      // An empty compositionend cancels the composition, not a partial commit.
      proxyInput.value = "";
      lastCompositionText = text;
      if (compositionEchoTimer !== null) clearTimeout(compositionEchoTimer);
      // A composition's native input echo belongs to this event task. A new
      // commit on a later task may legitimately contain the same text; never
      // discard it based on a wall-clock window.
      compositionEchoTimer = setTimeout(function () {
        lastCompositionText = "";
        compositionEchoTimer = null;
      }, 0);
      commitProxyText(text, compositionBinding);
      compositionBinding = null;
    });
    proxyInput.addEventListener("input", function (ev) {
      if (composing || (ev && ev.isComposing)) return;
      const inputType =
        ev && typeof ev.inputType === "string" ? ev.inputType : "";
      // `insertCompositionText` belongs to the composition path above; clear
      // any value the browser applied after compositionend so the proxy stays
      // empty between commits.
      if (inputType === "insertCompositionText") {
        proxyInput.value = "";
        return;
      }
      if (inputType && inputType !== "insertText" && inputType !== "insertReplacementText") {
        proxyInput.value = "";
        return;
      }
      let text = ev && typeof ev.data === "string" ? ev.data : "";
      if (!text) text = proxyInput.value;
      if (!text) return;
      // Some browsers echo the committed composition as a trailing input event.
      if (inputType !== "insertReplacementText" && text === lastCompositionText) {
        lastCompositionText = "";
        proxyInput.value = "";
        return;
      }
      commitProxyText(text);
    });
    proxyInput.addEventListener("beforeinput", function (ev) {
      if (!ev || ev.inputType !== "deleteContentBackward") return;
      if (composing || ev.isComposing) return;
      // The keydown path already sent this Backspace.
      if (suppressNextDelete) {
        suppressNextDelete = false;
        ev.preventDefault();
        return;
      }
      // Soft keyboards may swallow the keydown and only emit beforeinput.
      ev.preventDefault();
      proxyInput.value = "";
      sendKey("Backspace", false);
    });
    proxyInput.addEventListener("keydown", function (ev) {
      if (!ev || composing || ev.isComposing) return;
      if (ev.key === "Backspace") {
        ev.preventDefault();
        suppressNextDelete = true;
        setTimeout(function () {
          suppressNextDelete = false;
        }, 0);
        sendKey("Backspace", ev.shiftKey);
        return;
      }
      if (ev.key === "Enter") {
        ev.preventDefault();
        sendKey("Enter", ev.shiftKey);
        return;
      }
      if (ev.key === "Tab") {
        ev.preventDefault();
        sendKey("Tab", ev.shiftKey);
      }
    });
    proxyInput.addEventListener("paste", function (ev) {
      if (!ev) return;
      const dt = ev.clipboardData;
      const text =
        dt && typeof dt.getData === "function" ? dt.getData("text") : "";
      ev.preventDefault();
      commitProxyText(text);
    });
  }

  if (keyboardBtn) {
    keyboardBtn.addEventListener("pointerdown", function (ev) {
      ev.stopPropagation();
    });
    keyboardBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      // A canvas/hidden editor may only acquire remote focus through that
      // deferred click. Preserve tap-before-text order for the manual path too.
      const flushed = flushPendingTap();
      const binding = flushed || newLocalBinding(lastFrameTargetId, lastFrameFocusGen);
      // Default text proxy for canvas editors / cross-origin frames (E3).
      focusProxy(null, null, binding);
      if (!flushed && !sendJson({type: "bind", requestId: binding.requestId,
          targetId: binding.targetId, focusGen: binding.focusGen})) invalidateProxy(true);
    });
  }

  // ---- Interactive gesture engine: tap, double-tap zoom, pan, pinch -------

  const activePointers = new Map();
  let gestureMode = "idle"; // "idle" | "tap-or-pan" | "pinch" | "pinch-ended"
  let moved = false;
  let downTime = 0;
  let panStart = { tx: 0, ty: 0 };
  let pinchStartDist = 0;
  let pinchStartMid = { x: 0, y: 0 };
  let pinchStartState = { scale: 1, tx: 0, ty: 0 };

  let pendingTapTimer = null;
  let pendingTapAction = null;
  let lastTapTime = 0;
  let lastTapX = 0;
  let lastTapY = 0;
  // #155: after a tap focuses the proxy, the synthesized mouse events that
  // follow touchend would focus the body and blur it again. `touchend` is the
  // cancelable point that suppresses them.
  let suppressCompatMouse = false;
  const DOUBLE_TAP_MS = 260;
  const DOUBLE_TAP_PX = 28;
  const TAP_MOVE_PX = 10;

  function cancelPendingTap() {
    if (pendingTapTimer !== null) {
      clearTimeout(pendingTapTimer);
      pendingTapTimer = null;
    }
    pendingTapAction = null;
  }

  function flushPendingTap() {
    const action = pendingTapAction;
    cancelPendingTap();
    return action ? action() : null;
  }

  function dispatchRemoteTap(clientX, clientY, imgRect, meta, natW, natH, targetId, focusGen) {
    if (!geom || !targetId || currentState !== "pending") return;
    const pt = geom.mapClientPointToRemote(clientX, clientY, imgRect, meta, natW, natH);
    if (!pt) return;
    if (noteEl) noteEl.textContent = "";
    const binding = newLocalBinding(targetId, focusGen);
    return sendJson({ type: "tap", x: pt.x, y: pt.y, targetId: targetId,
      focusGen: focusGen, requestId: binding.requestId }) ? binding : null;
  }

  function pointerPairMetrics() {
    const pts = Array.from(activePointers.values());
    const a = pts[0];
    const b = pts[1];
    const rect = stageEl.getBoundingClientRect();
    const mid = {
      x: (a.x + b.x) / 2 - rect.left,
      y: (a.y + b.y) / 2 - rect.top,
    };
    const dist = Math.hypot(b.x - a.x, b.y - a.y);
    return { mid: mid, dist: dist, width: rect.width, height: rect.height };
  }

  if (stageEl) {
    stageEl.addEventListener("pointerdown", function (ev) {
      if (currentState !== "pending") return;
      if (zoomResetBtn && (ev.target === zoomResetBtn || zoomResetBtn.contains(ev.target))) {
        return;
      }
      if (fullscreenBtn && (ev.target === fullscreenBtn || fullscreenBtn.contains(ev.target))) {
        return;
      }
      if (keyboardBtn && (ev.target === keyboardBtn || keyboardBtn.contains(ev.target))) {
        return;
      }
      if (ev.pointerType === "mouse" && ev.button !== 0) return;
      if (!frameImg || frameImg.hidden) return;

      try {
        stageEl.setPointerCapture(ev.pointerId);
      } catch (_err) {
        // synthetic events may not support pointer capture
      }

      activePointers.set(ev.pointerId, {
        x: ev.clientX,
        y: ev.clientY,
        startX: ev.clientX,
        startY: ev.clientY,
      });

      if (activePointers.size === 1) {
        gestureMode = "tap-or-pan";
        moved = false;
        downTime = Date.now();
        panStart = { tx: zoomState.tx, ty: zoomState.ty };
      } else if (activePointers.size === 2) {
        cancelPendingTap();
        gestureMode = "pinch";
        moved = true;
        const m = pointerPairMetrics();
        pinchStartDist = m.dist;
        pinchStartMid = m.mid;
        pinchStartState = Object.assign({}, zoomState);
      }
    });

    stageEl.addEventListener("pointermove", function (ev) {
      const p = activePointers.get(ev.pointerId);
      if (!p) return;
      p.x = ev.clientX;
      p.y = ev.clientY;

      if (gestureMode === "pinch" && activePointers.size >= 2 && geom) {
        const m = pointerPairMetrics();
        if (pinchStartDist > 4) {
          const next = geom.pinchTransform(
            pinchStartState,
            pinchStartMid,
            m.mid,
            m.dist / pinchStartDist,
            m.width,
            m.height
          );
          applyZoomState(next);
        }
        return;
      }

      if (gestureMode === "tap-or-pan" && activePointers.size === 1) {
        const dx = p.x - p.startX;
        const dy = p.y - p.startY;
        if (Math.hypot(dx, dy) > TAP_MOVE_PX) {
          moved = true;
          cancelPendingTap();
          if (zoomState.scale > 1.01 && geom) {
            const rect = stageEl.getBoundingClientRect();
            const next = geom.clampPan(
              zoomState.scale,
              panStart.tx + dx,
              panStart.ty + dy,
              rect.width,
              rect.height
            );
            applyZoomState(next);
          }
        }
      }
    });

    function onPointerEnd(ev) {
      const p = activePointers.get(ev.pointerId);
      if (!p) return;
      activePointers.delete(ev.pointerId);

      if (
        ev.type === "pointerup" &&
        gestureMode === "tap-or-pan" &&
        !moved &&
        activePointers.size === 0 &&
        Date.now() - downTime < 600
      ) {
        const now = Date.now();
        const cx = ev.clientX;
        const cy = ev.clientY;
        const imgRect = frameImg.getBoundingClientRect();
        const metaCopy = lastFrameMeta ? Object.assign({}, lastFrameMeta) : {};
        const natW = frameImg.naturalWidth;
        const natH = frameImg.naturalHeight;
        const tid = lastFrameTargetId;
        const tapFocusGen = lastFrameFocusGen;

        // #155: hit-test the remote editables locally and focus the proxy
        // input synchronously, inside this user gesture (iOS only raises the
        // keyboard then). The remote click goes out immediately (not through
        // the double-tap delay) so the remote field is focused before any
        // keyboard input that follows the tap.
        let editableHandled = false;
        if (editablesTargetId && editablesTargetId === tid && editablesFocusGen === tapFocusGen && geom) {
          const pt = geom.mapClientPointToRemote(
            cx, cy, imgRect, metaCopy, natW, natH
          );
          const hit = pt ? editableAtRemotePoint(pt.x, pt.y) : null;
          if (hit && !hit.disabled && !hit.readonly) {
            // Never send this click ahead of a preceding deferred plain tap.
            flushPendingTap();
            const binding = newLocalBinding(tid, tapFocusGen);
            focusProxy(
              hit,
              remoteRectToClient(hit, imgRect, metaCopy, natW, natH),
              binding
            );
            // Keep the synthesized mouse events (which would blur the proxy
            // by focusing the body) from undoing the in-gesture focus.
            suppressCompatMouse = ev.pointerType === "touch";
            if (noteEl) noteEl.textContent = "";
            if (!sendJson({type: "tap", x: pt.x, y: pt.y, targetId: tid,
                focusGen: tapFocusGen, requestId: binding.requestId,
                editable: true})) invalidateProxy(true);
            editableHandled = true;
          }
        }

        const isDoubleTap =
          lastTapTime > 0 &&
          now - lastTapTime < DOUBLE_TAP_MS &&
          Math.hypot(cx - lastTapX, cy - lastTapY) < DOUBLE_TAP_PX;

        if (isDoubleTap && geom) {
          cancelPendingTap();
          lastTapTime = 0;
          const sRect = stageEl.getBoundingClientRect();
          const next = geom.doubleTapZoom(
            zoomState,
            { x: cx - sRect.left, y: cy - sRect.top },
            sRect.width,
            sRect.height
          );
          applyZoomState(next);
        } else {
          lastTapTime = now;
          lastTapX = cx;
          lastTapY = cy;
          if (!editableHandled) {
            cancelPendingTap();
            pendingTapAction = function () {
              return dispatchRemoteTap(cx, cy, imgRect, metaCopy, natW, natH, tid, tapFocusGen);
            };
            pendingTapTimer = setTimeout(flushPendingTap, DOUBLE_TAP_MS);
          }
        }
      }

      if (activePointers.size === 0) {
        gestureMode = "idle";
      } else if (gestureMode === "pinch") {
        gestureMode = "pinch-ended";
      }
    }

    stageEl.addEventListener("pointerup", onPointerEnd);
    stageEl.addEventListener("pointercancel", onPointerEnd);
    stageEl.addEventListener(
      "touchend",
      function (ev) {
        if (!suppressCompatMouse) return;
        suppressCompatMouse = false;
        ev.preventDefault();
      },
      { passive: false }
    );
  }

  // ---- Human-only vault actions (#157) ------------------------------------

  function applyVaultStatus(msg) {
    vaultWaiting = msg.state === "waiting";
    if (vaultStatus) {
      vaultStatus.dataset.state = msg.state || "";
      vaultStatus.textContent = msg.message || "";
    }
    if (vaultRetry) vaultRetry.hidden = msg.state !== "pending-approval";
    if (vaultConfirm) vaultConfirm.hidden = msg.state !== "confirm";
    if (vaultResults) vaultResults.querySelectorAll("button").forEach(b => { b.disabled = vaultWaiting; });
  }

  function fillVault(item, field, confirmPlaintext) {
    if (vaultWaiting) return;
    if (!vaultBinding || !Number.isInteger(vaultBinding.bindingId)) {
      applyVaultStatus({state: "error", message: STALE_INPUT_MESSAGE});
      return;
    }
    vaultSelection = {item: item, field: field};
    applyVaultStatus({state: "waiting", message: "Waiting for your approval in Telegram…"});
    var payload = Object.assign({type: "vault-fill", item: item, field: field}, vaultBinding);
    if (confirmPlaintext) payload.confirmPlaintext = true;
    if (!sendJson(payload)) {
      applyVaultStatus({state: "error", message: "Connection closed. Refresh to check status."});
    }
  }

  function renderVaultResults(msg) {
    if (!vaultResults) return;
    vaultResults.replaceChildren();
    if (vaultDomain) vaultDomain.textContent = domainFromUrl(currentTab.url) || msg.domain || "";
    if (vaultQuery && typeof msg.query === "string") vaultQuery.value = msg.query;
    (msg.items || []).forEach(function(item) {
      const card = document.createElement("div");
      card.className = "vault-item";
      const name = document.createElement("h3");
      name.textContent = item.name;
      const description = document.createElement("p");
      description.textContent = item.description;
      card.append(name, description);
      (item.fields || []).forEach(function(field) {
        const button = document.createElement("button");
        button.type = "button";
        button.dataset.field = field;
        button.textContent = "Fill " + field;
        button.className = ["username", "password"].includes(field) ? "btn-primary" : "btn-secondary";
        button.disabled = vaultWaiting;
        button.addEventListener("click", () => fillVault(item.name, field));
        card.append(button);
      });
      vaultResults.append(card);
    });
    if (!vaultWaiting) applyVaultStatus({state: "", message: msg.items.length ? "Tap a field to fill it" : "No matching items"});
  }

  if (vaultBtn) {
    // Capture #155's acknowledged binding before the local search UI blurs the
    // proxy. This is still the same token, not a new focus claim. The daemon
    // rejects it if another tap/navigation/viewer wins while the panel is open.
    vaultBtn.addEventListener("pointerdown", function() {
      vaultBinding = proxyBinding && !proxyBinding.invalid && proxyBinding.bindingId !== null
        ? Object.assign(routingPayload(proxyBinding), {requestId: proxyBinding.requestId}) : null;
    });
    vaultBtn.addEventListener("click", function() {
      flushPendingTap();
      if (vaultBackdrop) vaultBackdrop.hidden = false;
      if (vaultDomain) vaultDomain.textContent = domainFromUrl(currentTab.url);
      if (!vaultWaiting) {
        applyVaultStatus({state: "", message: "Searching…"});
        sendJson({type: "vault-search", query: "", prefill: true});
      }
    });
    document.getElementById("vault-close").addEventListener("click", function() {
      vaultBackdrop.hidden = true;
    });
    document.getElementById("vault-form").addEventListener("submit", function(ev) {
      ev.preventDefault();
      sendJson({type: "vault-search", query: vaultQuery.value});
    });
    vaultRetry.addEventListener("click", function() {
      if (vaultSelection) fillVault(vaultSelection.item, vaultSelection.field);
    });
    vaultConfirm.addEventListener("click", function() {
      if (vaultSelection) fillVault(vaultSelection.item, vaultSelection.field, true);
    });
  }

  // ---- WebSocket connection -----------------------------------------------

  if (currentState === "pending") {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = proto + "//" + window.location.host + "/h/" + encodeURIComponent(handoffId) + "/ws";
    ws = new WebSocket(url);
    ws.binaryType = "blob";
    ws.onopen = function () {
      if (frameCount === 0) {
        scheduleNoFramesHint();
      }
    };
    ws.onmessage = function (ev) {
      if (typeof ev.data !== "string") {
        handleBinaryFrame(ev.data);
        return;
      }
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") {
          renderState(msg);
        } else if (msg.type === "tab") {
          applyTabUpdate(msg);
        } else if (msg.type === "stream") {
          applyStreamUpdate(msg);
        } else if (msg.type === "tabs") {
          renderTabs(msg.tabs);
        } else if (msg.type === "frame") {
          pendingFrameMeta = { ...msg, gapEpoch };
        } else if (msg.type === "editables") {
          applyEditables(msg);
        } else if (msg.type === "vault-results") {
          renderVaultResults(msg);
        } else if (msg.type === "vault-status") {
          applyVaultStatus(msg);
        } else if (msg.type === "binding") {
          applyBindingAck(msg);
        } else if (msg.type === "dialog") {
          showDialogModal(msg);
        } else if (msg.type === "dialog-closed") {
          if (!activeDialog || !msg.targetId || activeDialog.targetId === msg.targetId) {
            hideDialogModal();
          }
        } else if (msg.type === "error") {
          if (msg.code === "focus_moved") {
            const matches = !proxyBinding ||
              (msg.bindingId !== null && proxyBinding.bindingId === msg.bindingId) ||
              (msg.requestId !== null && proxyBinding.requestId === msg.requestId);
            if (matches) {
              invalidateProxy(false);
              if (noteEl && !inputFailureNotice) noteEl.textContent = msg.message || STALE_INPUT_MESSAGE;
            }
          } else {
            if (msg.code === "input_failed") {
              inputFailureNotice = true;
              invalidateProxy(false);
            }
            if (msg.code === "focus_failed" && proxyBinding &&
                msg.requestId !== null && msg.requestId !== undefined &&
                proxyBinding.requestId === msg.requestId) {
              // This Keyboard claim was refused: drop its local proxy session
              // (and anything it buffered) so nothing is typed blind. A reply
              // to an older request never cancels a newer binding.
              invalidateProxy(false);
            }
            if (noteEl) noteEl.textContent = msg.message || "Action rejected";
            if (msg.code === "input_busy" || msg.code === "undelivered_input") {
              pendingAction = null;
              enableActionButtons();
            }
          }
        }
      } catch (_err) {
        // ignore malformed control frame
      }
    };
    ws.onclose = function () {
      clearNoFramesTimer();
      cancelPendingTap();
      pendingAction = null;
      invalidateProxy(false);
      if (currentState === "pending" && noteEl) {
        noteEl.textContent = "Connection closed. Refresh to check status.";
      }
    };
    setInterval(updateTimer, 1000);
    updateTimer();
  }
})();
