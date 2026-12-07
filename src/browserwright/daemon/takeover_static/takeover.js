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

  let expiresAt = Number(root.dataset.expiresAt || "0");
  let currentState = root.dataset.state || "pending";
  let ws = null;

  // Live view & interactive state
  let frameCount = 0;
  let lastFrameAt = 0;
  let lastFrameTargetId = "";
  let lastFrameMeta = null;
  let pendingFrameMeta = null;
  let currentTab = { targetId: "", url: "", title: "" };
  let sessionTabs = [];
  let activeDialog = null;
  let zoomState = { scale: 1, tx: 0, ty: 0 };
  let currentBlobUrl = null;
  let previousBlobUrl = null;
  let noFramesTimer = null;
  const NO_FRAMES_TIMEOUT_MS = 5000;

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

  function updateDomainAndUrlDisplay(url) {
    const dom = domainFromUrl(url);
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
  }

  // The daemon says when the picture stopped without a new tab taking over
  // (a failed or abandoned switch, a failed stream restart). A static page
  // legitimately sends no frames, so only this signal (or waiting for a
  // first frame) starts the no-frames countdown; the next frame clears it.
  function applyStreamUpdate(msg) {
    if (msg.active) return;
    // One countdown per gap: repeated notices while the stream stays down
    // (a restart failing on every poll) must not keep pushing the hint out.
    const hintShown = noFramesHintEl && !noFramesHintEl.hidden;
    if (noFramesTimer === null && !hintShown) scheduleNoFramesHint();
  }

  function applyTabUpdate(msg) {
    if (msg.gone) {
      currentTab = { targetId: "", url: "", title: "" };
      lastFrameTargetId = "";
      resetZoom();
      if (frameImg) frameImg.hidden = true;
      showNoFramesHintNow();
      return;
    }
    const prevTargetId = currentTab.targetId;
    const nextTargetId = typeof msg.targetId === "string" ? msg.targetId : currentTab.targetId;
    const nextUrl = typeof msg.url === "string" ? msg.url : currentTab.url;
    const nextTitle = typeof msg.title === "string" ? msg.title : currentTab.title;
    // Compare against currentTab.targetId (not lastFrameTargetId) so switching
    // to a tab that has not produced a frame yet is always detected accurately.
    const switchedTarget = geom
      ? geom.isTabSwitch(prevTargetId, nextTargetId)
      : Boolean(nextTargetId) && Boolean(prevTargetId) && nextTargetId !== prevTargetId;

    currentTab = {
      targetId: nextTargetId,
      url: nextUrl,
      title: nextTitle,
    };

    updateDomainAndUrlDisplay(nextUrl);

    if (switchedTarget) {
      resetZoom();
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

    frameImg.src = nextUrl;
    frameImg.hidden = false;
    frameCount += 1;
    lastFrameAt = Date.now();
    if (pendingFrameMeta) {
      if (typeof pendingFrameMeta.targetId === "string") {
        lastFrameTargetId = pendingFrameMeta.targetId;
      }
      if (pendingFrameMeta.metadata && typeof pendingFrameMeta.metadata === "object") {
        lastFrameMeta = pendingFrameMeta.metadata;
      }
    }
    pendingFrameMeta = null;
    hideNoFramesHint();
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
      hideNoFramesHint();
      hideDialogModal();
      if (addressInput) addressInput.disabled = true;
      if (addressGoBtn) addressGoBtn.disabled = true;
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

  function sendAction(type) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (actionsEl) {
      actionsEl.querySelectorAll("button").forEach(function (b) {
        b.disabled = true;
      });
    }
    ws.send(JSON.stringify({ type: type }));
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
  let lastTapTime = 0;
  let lastTapX = 0;
  let lastTapY = 0;
  const DOUBLE_TAP_MS = 260;
  const DOUBLE_TAP_PX = 28;
  const TAP_MOVE_PX = 10;

  function cancelPendingTap() {
    if (pendingTapTimer !== null) {
      clearTimeout(pendingTapTimer);
      pendingTapTimer = null;
    }
  }

  function dispatchRemoteTap(clientX, clientY, imgRect, meta, natW, natH, targetId) {
    if (!geom || !targetId || currentState !== "pending") return;
    const pt = geom.mapClientPointToRemote(clientX, clientY, imgRect, meta, natW, natH);
    if (!pt) return;
    if (noteEl) noteEl.textContent = "";
    sendJson({ type: "tap", x: pt.x, y: pt.y, targetId: targetId });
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
          const imgRect = frameImg.getBoundingClientRect();
          const metaCopy = lastFrameMeta ? Object.assign({}, lastFrameMeta) : {};
          const natW = frameImg.naturalWidth;
          const natH = frameImg.naturalHeight;
          const tid = lastFrameTargetId || currentTab.targetId;
          cancelPendingTap();
          pendingTapTimer = setTimeout(function () {
            pendingTapTimer = null;
            dispatchRemoteTap(cx, cy, imgRect, metaCopy, natW, natH, tid);
          }, DOUBLE_TAP_MS);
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
          pendingFrameMeta = msg;
        } else if (msg.type === "dialog") {
          showDialogModal(msg);
        } else if (msg.type === "dialog-closed") {
          if (!activeDialog || !msg.targetId || activeDialog.targetId === msg.targetId) {
            hideDialogModal();
          }
        } else if (msg.type === "error" && noteEl) {
          noteEl.textContent = msg.message || "Action rejected";
        }
      } catch (_err) {
        // ignore malformed control frame
      }
    };
    ws.onclose = function () {
      clearNoFramesTimer();
      cancelPendingTap();
      if (currentState === "pending" && noteEl) {
        noteEl.textContent = "Connection closed. Refresh to check status.";
      }
    };
    setInterval(updateTimer, 1000);
    updateTimer();
  }
})();
