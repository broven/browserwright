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

  let expiresAt = Number(root.dataset.expiresAt || "0");
  let currentState = root.dataset.state || "pending";
  let ws = null;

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

  function renderState(msg) {
    currentState = msg.state || currentState;
    if (typeof msg.expires_at === "number") {
      expiresAt = msg.expires_at;
    }
    if (domainEl && msg.domain) {
      domainEl.textContent = msg.domain;
    }
    if (badgeEl) {
      badgeEl.textContent = currentState;
      badgeEl.className = "badge " + (currentState === "pending" ? "pending" : "ended");
    }
    if (currentState !== "pending") {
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
    ws.onmessage = function (ev) {
      if (typeof ev.data !== "string") return;
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") {
          renderState(msg);
        } else if (msg.type === "error" && noteEl) {
          noteEl.textContent = msg.message || "Action rejected";
        }
      } catch (_err) {
        // ignore malformed control frame
      }
    };
    ws.onclose = function () {
      if (currentState === "pending" && noteEl) {
        noteEl.textContent = "Connection closed. Refresh to check status.";
      }
    };
    setInterval(updateTimer, 1000);
    updateTimer();
  }
})();
