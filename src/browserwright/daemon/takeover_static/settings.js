(function () {
  "use strict";

  const badgeEl = document.getElementById("bark-status-badge");
  const currentEl = document.getElementById("bark-current");
  const maskedEl = document.getElementById("bark-masked");
  const envNoteEl = document.getElementById("bark-env-note");
  const formEl = document.getElementById("bark-form");
  const inputEl = document.getElementById("bark-endpoint-input");
  const saveBtn = document.getElementById("bark-save-btn");
  const testBtn = document.getElementById("bark-test-btn");
  const clearBtn = document.getElementById("bark-clear-btn");
  const statusEl = document.getElementById("settings-status");

  let ws = null;
  let reconnectTimer = null;

  function setStatus(text, kind) {
    if (!statusEl) return;
    statusEl.textContent = text || "";
    statusEl.className = "status-note" + (kind ? " status-" + kind : "");
  }

  function setBusy(busy) {
    if (saveBtn) saveBtn.disabled = busy;
    if (testBtn) testBtn.disabled = busy;
    if (clearBtn) clearBtn.disabled = busy;
  }

  function renderBark(bark) {
    if (!bark || typeof bark !== "object") return;
    const configured = Boolean(bark.configured);
    if (badgeEl) {
      badgeEl.textContent = configured ? "configured" : "not configured";
      badgeEl.className = "badge " + (configured ? "ok" : "pending");
    }
    if (currentEl && maskedEl) {
      if (bark.masked) {
        maskedEl.textContent = bark.masked;
        currentEl.hidden = false;
      } else {
        maskedEl.textContent = "";
        currentEl.hidden = true;
      }
    }
    if (envNoteEl) {
      envNoteEl.hidden = bark.source !== "env";
    }
    if (testBtn) {
      testBtn.disabled = !configured;
    }
  }

  function sendJson(payload) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setStatus("Not connected to daemon. Reconnecting…", "warn");
      return false;
    }
    ws.send(JSON.stringify(payload));
    return true;
  }

  function connect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = proto + "//" + window.location.host + "/settings/ws";
    ws = new WebSocket(url);

    ws.addEventListener("open", function () {
      setStatus("", "");
    });

    ws.addEventListener("message", function (ev) {
      let msg = null;
      try {
        msg = JSON.parse(ev.data);
      } catch (_e) {
        return;
      }
      if (!msg || typeof msg.type !== "string") return;
      if (msg.type === "settings") {
        setBusy(false);
        renderBark(msg.bark);
      } else if (msg.type === "settings_saved") {
        setBusy(false);
        if (inputEl) inputEl.value = "";
        setStatus(msg.message || "Saved.", "ok");
      } else if (msg.type === "test_bark_result") {
        setBusy(false);
        setStatus(msg.message || (msg.ok ? "Test push sent." : "Test push failed."), msg.ok ? "ok" : "error");
      } else if (msg.type === "error") {
        setBusy(false);
        setStatus(msg.message || "Request failed.", "error");
      }
    });

    ws.addEventListener("close", function () {
      setBusy(false);
      reconnectTimer = setTimeout(connect, 2000);
    });
  }

  if (formEl) {
    formEl.addEventListener("submit", function (ev) {
      ev.preventDefault();
      const val = inputEl ? inputEl.value.trim() : "";
      if (!val) {
        setStatus("Enter a Bark URL (https://...) or click Clear to remove.", "warn");
        return;
      }
      setBusy(true);
      setStatus("Saving…", "");
      if (!sendJson({ type: "set_bark_endpoint", endpoint: val })) {
        setBusy(false);
      }
    });
  }

  if (clearBtn) {
    clearBtn.addEventListener("click", function () {
      setBusy(true);
      setStatus("Clearing…", "");
      if (!sendJson({ type: "set_bark_endpoint", endpoint: "" })) {
        setBusy(false);
      }
    });
  }

  if (testBtn) {
    testBtn.addEventListener("click", function () {
      setBusy(true);
      setStatus("Sending test push…", "");
      if (!sendJson({ type: "test_bark" })) {
        setBusy(false);
      }
    });
  }

  connect();
})();
