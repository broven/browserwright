(function () {
  const root = document.getElementById("handoff-app");
  if (!root) return;
  const handoffId = root.dataset.handoffId;
  if (!handoffId) return;

  const badgeEl = document.getElementById("state-badge");
  const domainEl = document.getElementById("current-domain");
  const timerEl = document.getElementById("time-left");
  const actionsEl = document.getElementById("action-buttons");
  const noteEl = document.getElementById("status-note");
  const frameImg = document.getElementById("live-frame");
  const noFramesHintEl = document.getElementById("no-frames-hint");
  const loadingEl = document.getElementById("stage-loading");

  let expiresAt = Number(root.dataset.expiresAt || "0");
  let currentState = root.dataset.state || "pending";
  let ws = null;

  // Live view state (view-only in #159; later slices layer taps/keys on top).
  let frameCount = 0;
  let lastFrameAt = 0;
  let lastFrameTargetId = "";
  let pendingFrameMeta = null;
  let currentTab = { targetId: "", url: "", title: "" };
  let currentBlobUrl = null;
  let previousBlobUrl = null;
  let noFramesTimer = null;
  const NO_FRAMES_TIMEOUT_MS = 5000;

  // Test-only read-only inspection hook for E2E assertions (holds no secrets).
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
      get tab() {
        return Object.assign({}, currentTab);
      },
      get wsState() {
        return ws ? ws.readyState : WebSocket.CLOSED;
      },
      get state() {
        return currentState;
      },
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

  function scheduleNoFramesHint() {
    clearNoFramesTimer();
    if (currentState !== "pending") return;
    noFramesTimer = setTimeout(function () {
      noFramesTimer = null;
      if (currentState !== "pending") return;
      if (loadingEl) loadingEl.hidden = true;
      if (noFramesHintEl) noFramesHintEl.hidden = false;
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

  function applyTabUpdate(msg) {
    const nextTargetId = typeof msg.targetId === "string" ? msg.targetId : currentTab.targetId;
    const nextUrl = typeof msg.url === "string" ? msg.url : currentTab.url;
    const nextTitle = typeof msg.title === "string" ? msg.title : currentTab.title;
    const switchedTarget =
      Boolean(nextTargetId) && Boolean(lastFrameTargetId) && nextTargetId !== lastFrameTargetId;

    currentTab = {
      targetId: nextTargetId,
      url: nextUrl,
      title: nextTitle,
    };

    const dom = domainFromUrl(nextUrl);
    if (domainEl && dom) {
      domainEl.textContent = dom;
      document.title = "Handoff — " + dom;
    }

    if (switchedTarget) {
      // Wait for a frame from the newly focused tab; show E4 hint if none arrives.
      scheduleNoFramesHint();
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
    if (pendingFrameMeta && typeof pendingFrameMeta.targetId === "string") {
      lastFrameTargetId = pendingFrameMeta.targetId;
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
    }
    if (badgeEl) {
      badgeEl.textContent = currentState;
      badgeEl.className = "badge " + (currentState === "pending" ? "pending" : "ended");
    }
    if (currentState !== "pending") {
      hideNoFramesHint();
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

  function sendAction(type) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (actionsEl) {
      actionsEl.querySelectorAll("button").forEach(function (b) {
        b.disabled = true;
      });
    }
    ws.send(JSON.stringify({ type: type }));
  }

  if (actionsEl) {
    actionsEl.addEventListener("click", function (ev) {
      const btn = ev.target.closest("button[data-action]");
      if (!btn) return;
      sendAction(btn.dataset.action);
    });
  }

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
        } else if (msg.type === "frame") {
          pendingFrameMeta = msg;
        } else if (msg.type === "error" && noteEl) {
          noteEl.textContent = msg.message || "Action rejected";
        }
      } catch (_err) {
        // ignore malformed control frame
      }
    };
    ws.onclose = function () {
      clearNoFramesTimer();
      if (currentState === "pending" && noteEl) {
        noteEl.textContent = "Connection closed. Refresh to check status.";
      }
    };
    setInterval(updateTimer, 1000);
    updateTimer();
  }
})();
