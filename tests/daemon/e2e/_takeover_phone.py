"""Seam-B mobile-emulated phone fixture for driving the takeover UI in E2E.

Launches a **separate** Chrome for Testing process via ``playwright.sync_api``
with the ``iPhone 13`` device descriptor (mobile viewport, touch, mobile UA,
deviceScaleFactor) so E2E tests exercise the real takeover HTML/CSS/JS over a
real WebSocket without sharing a profile or port with the remote session Chrome.

Kept free of slice-specific handoff logic so later slices (#153 taps/zoom/tabs,
#155 keyboard, #156 extension, #157 vault) can extend ``TakeoverPhone`` with
``tap()``, ``type()``, etc.
"""
from __future__ import annotations

import contextlib
import io
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from ._real_browser import find_cft_binary


class TakeoverPhone:
    """One mobile-emulated viewer open on a takeover page."""

    def __init__(
        self,
        *,
        page: Page,
        context: BrowserContext,
        browser: Browser,
        playwright: Playwright | None = None,
        owns_browser: bool = False,
    ) -> None:
        self.page = page
        self.context = context
        self.browser = browser
        self._playwright = playwright
        self._owns_browser = owns_browser
        self._closed = False
        self._cdp_session: Any = None
        self._text_frames: list[str] = []
        self.page.on("websocket", lambda socket: socket.on(
            "framereceived", lambda data: self._text_frames.append(data) if isinstance(data, str) else None,
        ))

    @classmethod
    def launch(
        cls,
        url: str | None = None,
        *,
        executable_path: Path | str | None = None,
        device: str = "iPhone 13",
        headless: bool = True,
        timeout: float = 20.0,
    ) -> "TakeoverPhone":
        """Launch a standalone phone Chrome and optionally open ``url``."""
        cft = Path(executable_path) if executable_path is not None else find_cft_binary()
        if cft is None:
            raise RuntimeError(
                "Chrome for Testing binary not found; install with: "
                "npx @puppeteer/browsers install chrome@stable --path /tmp/chrome-for-testing"
            )
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(
                executable_path=str(cft),
                headless=headless,
                args=["--no-proxy-server"],
            )
            device_opts = dict(pw.devices[device])
            context = browser.new_context(**device_opts)
            page = context.new_page()
            phone = cls(
                page=page,
                context=context,
                browser=browser,
                playwright=pw,
                owns_browser=True,
            )
            if url is not None:
                phone.open(url, timeout=timeout)
            return phone
        except BaseException:
            with contextlib.suppress(Exception):
                pw.stop()
            raise

    def open(self, url: str, *, timeout: float = 20.0) -> "TakeoverPhone":
        self.page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        return self

    def frame_count(self) -> int:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && typeof window.__bwTakeover.frames === 'number')"
            " ? window.__bwTakeover.frames : 0"
        )
        return int(val or 0)

    def last_frame_at(self) -> int:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && typeof window.__bwTakeover.lastFrameAt === 'number')"
            " ? window.__bwTakeover.lastFrameAt : 0"
        )
        return int(val or 0)

    def current_tab(self) -> dict[str, Any]:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && window.__bwTakeover.tab) ? window.__bwTakeover.tab : {}"
        )
        return dict(val) if isinstance(val, dict) else {}

    def ws_state(self) -> int:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && typeof window.__bwTakeover.wsState === 'number')"
            " ? window.__bwTakeover.wsState : 3"
        )
        return int(val)

    def wait_for_frames(self, n: int = 1, timeout: float = 20.0) -> int:
        """Wait until at least ``n`` frames have been received and rendered."""
        deadline = time.monotonic() + timeout
        last_count = 0
        last_ready = False
        while time.monotonic() < deadline:
            info = self.page.evaluate(
                """() => {
                    const hook = window.__bwTakeover;
                    const img = document.getElementById('live-frame');
                    return {
                        frames: hook && typeof hook.frames === 'number' ? hook.frames : 0,
                        ready: Boolean(img && !img.hidden && img.complete && img.naturalWidth > 0),
                    };
                }"""
            )
            last_count = int(info.get("frames") or 0)
            last_ready = bool(info.get("ready"))
            if last_count >= n and last_ready:
                return last_count
            time.sleep(0.1)
        raise TimeoutError(
            f"phone did not receive {n} rendered frames within {timeout:.1f}s "
            f"(frames={last_count}, ready={last_ready}, tab={self.current_tab()!r})"
        )

    def wait_for_ws_closed(self, timeout: float = 10.0) -> None:
        """Wait until the takeover page's WebSocket reaches CLOSED (readyState == 3)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.ws_state() == 3:
                return
            time.sleep(0.1)
        raise TimeoutError(
            f"phone WebSocket did not close within {timeout:.1f}s (wsState={self.ws_state()})"
        )

    def screenshot(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(out), type="png")
        return out

    def screenshot_frame_color(
        self,
        region: tuple[float, float, float, float] | None = None,
    ) -> tuple[int, int, int]:
        """Return average ``(R, G, B)`` of the displayed live frame inside ``region``.

        ``region`` may be ``None`` (center 50% of the rendered frame), normalized
        fractions ``(x0, y0, x1, y1)`` in ``[0, 1]``, or pixel coordinates
        ``(left, top, right, bottom)``.
        """
        img_bytes = self.page.locator("#live-frame").screenshot(type="png")
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = img.size
        if region is None:
            box = (int(w * 0.25), int(h * 0.25), max(1, int(w * 0.75)), max(1, int(h * 0.75)))
        else:
            x0, y0, x1, y1 = region
            if 0.0 <= x0 <= 1.0 and 0.0 <= y0 <= 1.0 and 0.0 <= x1 <= 1.0 and 0.0 <= y1 <= 1.0:
                box = (
                    int(w * x0),
                    int(h * y0),
                    max(int(w * x0) + 1, int(w * x1)),
                    max(int(h * y0) + 1, int(h * y1)),
                )
            else:
                box = (int(x0), int(y0), int(x1), int(y1))
        cropped = img.crop(box)
        if hasattr(cropped, "get_flattened_data"):
            pixels = list(cropped.get_flattened_data())
        else:
            pixels = list(cropped.getdata())
        if not pixels:
            raise RuntimeError(f"empty region {box!r} for frame size {(w, h)!r}")
        r = sum(p[0] for p in pixels) // len(pixels)
        g = sum(p[1] for p in pixels) // len(pixels)
        b = sum(p[2] for p in pixels) // len(pixels)
        return (r, g, b)

    def wait_for_frame_color(
        self,
        predicate: Callable[[tuple[int, int, int]], bool],
        *,
        timeout: float = 15.0,
        region: tuple[float, float, float, float] | None = None,
    ) -> tuple[int, int, int]:
        deadline = time.monotonic() + timeout
        last_rgb = (0, 0, 0)
        while time.monotonic() < deadline:
            last_rgb = self.screenshot_frame_color(region=region)
            if predicate(last_rgb):
                return last_rgb
            time.sleep(0.15)
        raise TimeoutError(
            f"frame color did not match within {timeout:.1f}s (last RGB={last_rgb})"
        )

    def hand_back(self) -> None:
        self.page.locator('button[data-action="handback"]').tap()

    def decline(self) -> None:
        self.page.locator('button[data-action="decline"]').tap()

    # ---- interactive helpers (#153+; reused by #155/#156/#157) ------------

    def domain_text(self) -> str:
        return (self.page.locator("#current-domain").text_content() or "").strip()

    def url_text(self) -> str:
        return (self.page.locator("#current-url").text_content() or "").strip()

    def tabs(self) -> list[dict[str, Any]]:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && Array.isArray(window.__bwTakeover.tabs))"
            " ? window.__bwTakeover.tabs : []"
        )
        return list(val) if isinstance(val, list) else []

    def wait_for_tabs(
        self,
        predicate: Callable[[list[dict[str, Any]]], bool],
        *,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        last: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            last = self.tabs()
            if predicate(last):
                return last
            time.sleep(0.1)
        raise TimeoutError(
            f"phone tabs did not match predicate within {timeout:.1f}s (last={last!r})"
        )

    def dialog(self) -> dict[str, Any] | None:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && window.__bwTakeover.dialog) ? window.__bwTakeover.dialog : null"
        )
        return dict(val) if isinstance(val, dict) else None

    def wait_for_dialog(self, *, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            dlg = self.dialog()
            visible = self.page.locator("#js-dialog-backdrop").is_visible()
            if dlg is not None and visible:
                return dlg
            time.sleep(0.1)
        raise TimeoutError(
            f"JS dialog did not appear on phone within {timeout:.1f}s (dialog={self.dialog()!r})"
        )

    def wait_for_dialog_closed(self, *, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.dialog() is None and not self.page.locator("#js-dialog-backdrop").is_visible():
                return
            time.sleep(0.1)
        raise TimeoutError(
            f"JS dialog did not close on phone within {timeout:.1f}s (dialog={self.dialog()!r})"
        )

    def zoom_state(self) -> dict[str, float]:
        val = self.page.evaluate(
            "() => (window.__bwTakeover && window.__bwTakeover.zoom)"
            " ? window.__bwTakeover.zoom : {scale: 1, tx: 0, ty: 0}"
        )
        return {
            "scale": float(val.get("scale", 1.0)),
            "tx": float(val.get("tx", 0.0)),
            "ty": float(val.get("ty", 0.0)),
        }

    def set_zoom(
        self, scale: float, pan: tuple[float, float] = (0.0, 0.0),
    ) -> dict[str, float]:
        val = self.page.evaluate(
            "([s, tx, ty]) => window.__bwTakeover.setZoom(s, tx, ty)",
            [float(scale), float(pan[0]), float(pan[1])],
        )
        return {
            "scale": float(val.get("scale", 1.0)),
            "tx": float(val.get("tx", 0.0)),
            "ty": float(val.get("ty", 0.0)),
        }

    def remote_to_client(self, css_x: float, css_y: float) -> tuple[float, float]:
        """Map a remote page CSS coordinate to its current client (x, y) on the phone."""
        res = self.page.evaluate(
            """([rx, ry]) => {
                const img = document.getElementById('live-frame');
                const stage = document.getElementById('live-stage');
                const hook = window.__bwTakeover;
                const geom = window.bwTakeoverGeom;
                if (!img || !stage || !hook || !geom) return null;
                const meta = hook.lastFrameMeta || {};
                const rawRect = img.getBoundingClientRect();
                const rect = geom.fittedImageRect(rawRect, img.naturalWidth, img.naturalHeight);
                const dw = Number(meta.deviceWidth) || img.naturalWidth || 0;
                const dh = Number(meta.deviceHeight) || img.naturalHeight || 0;
                if (!rect || dw <= 0 || dh <= 0) return null;
                const cx = rect.left + (rx / dw) * rect.width;
                const cy = rect.top + (ry / dw) * rect.width;
                const s = stage.getBoundingClientRect();
                return {
                    x: cx,
                    y: cy,
                    inStage: cx >= s.left && cx <= s.right && cy >= s.top && cy <= s.bottom,
                    stage: {left: s.left, top: s.top, right: s.right, bottom: s.bottom, width: s.width, height: s.height},
                };
            }""",
            [float(css_x), float(css_y)],
        )
        if not res:
            raise RuntimeError("cannot map remote coordinates: frame not ready")
        if not res.get("inStage"):
            raise RuntimeError(
                f"remote ({css_x}, {css_y}) maps to ({res['x']:.1f}, {res['y']:.1f}), "
                f"outside visible stage {res['stage']!r}"
            )
        return (float(res["x"]), float(res["y"]))

    def map_remote_or_none(self, css_x: float, css_y: float) -> dict[str, Any] | None:
        """Map a remote CSS point to client coordinates without raising when it
        lies outside the visible stage (or before a frame has arrived)."""
        return self.page.evaluate(
            """([rx, ry]) => {
                const img = document.getElementById('live-frame');
                const stage = document.getElementById('live-stage');
                const hook = window.__bwTakeover;
                const geom = window.bwTakeoverGeom;
                if (!img || !stage || !hook || !geom) return null;
                const meta = hook.lastFrameMeta || {};
                const rawRect = img.getBoundingClientRect();
                const rect = geom.fittedImageRect(rawRect, img.naturalWidth, img.naturalHeight);
                const dw = Number(meta.deviceWidth) || img.naturalWidth || 0;
                const dh = Number(meta.deviceHeight) || img.naturalHeight || 0;
                if (!rect || dw <= 0 || dh <= 0) return null;
                const cx = rect.left + (rx / dw) * rect.width;
                const cy = rect.top + (ry / dw) * rect.width;
                const s = stage.getBoundingClientRect();
                return {
                    x: cx,
                    y: cy,
                    inStage: cx >= s.left && cx <= s.right && cy >= s.top && cy <= s.bottom,
                };
            }""",
            [float(css_x), float(css_y)],
        )

    def stage_rect(self) -> dict[str, float]:
        return dict(self.page.evaluate(
            """() => {
                const s = document.getElementById('live-stage').getBoundingClientRect();
                return {left: s.left, top: s.top, width: s.width, height: s.height};
            }"""
        ))

    def tap_stage_fraction(self, fx: float, fy: float) -> tuple[float, float]:
        """Tap a fractional point of the live *stage* (not of the image contents)."""
        s = self.stage_rect()
        cx = s["left"] + fx * s["width"]
        cy = s["top"] + fy * s["height"]
        self.page.touchscreen.tap(cx, cy)
        return (cx, cy)

    # ---- real touch gestures via CDP Input.dispatchTouchEvent ------------

    def _touch_cdp(self):
        cdp = getattr(self, "_cdp_session", None)
        if cdp is None:
            cdp = self.context.new_cdp_session(self.page)
            self._cdp_session = cdp
        return cdp

    def pinch(self, scale: float = 2.0, *, steps: int = 6) -> dict[str, float]:
        """Synthesize a real two-finger pinch on the live stage."""
        s = self.stage_rect()
        cx = s["left"] + s["width"] / 2.0
        cy = s["top"] + s["height"] / 2.0
        start = max(20.0, min(s["width"], s["height"]) * 0.15)
        end = start * max(1.0, float(scale))
        cdp = self._touch_cdp()
        cdp.send("Input.dispatchTouchEvent", {
            "type": "touchStart",
            "touchPoints": [
                {"x": cx - start, "y": cy, "id": 1},
                {"x": cx + start, "y": cy, "id": 2},
            ],
        })
        for i in range(1, steps + 1):
            d = start + (end - start) * i / steps
            cdp.send("Input.dispatchTouchEvent", {
                "type": "touchMove",
                "touchPoints": [
                    {"x": cx - d, "y": cy, "id": 1},
                    {"x": cx + d, "y": cy, "id": 2},
                ],
            })
        cdp.send("Input.dispatchTouchEvent", {
            "type": "touchEnd", "touchPoints": [],
        })
        return self.zoom_state()

    def drag(self, dx: float, dy: float, *, steps: int = 6) -> dict[str, float]:
        """Synthesize a one-finger drag on the live stage."""
        s = self.stage_rect()
        cx = s["left"] + s["width"] / 2.0
        cy = s["top"] + s["height"] / 2.0
        cdp = self._touch_cdp()
        cdp.send("Input.dispatchTouchEvent", {
            "type": "touchStart",
            "touchPoints": [{"x": cx, "y": cy, "id": 1}],
        })
        for i in range(1, steps + 1):
            cdp.send("Input.dispatchTouchEvent", {
                "type": "touchMove",
                "touchPoints": [{
                    "x": cx + dx * i / steps,
                    "y": cy + dy * i / steps,
                    "id": 1,
                }],
            })
        cdp.send("Input.dispatchTouchEvent", {
            "type": "touchEnd", "touchPoints": [],
        })
        return self.zoom_state()

    def tap_remote(self, css_x: float, css_y: float) -> tuple[float, float]:
        """Tap the phone screen at the current rendered position of remote (css_x, css_y)."""
        cx, cy = self.remote_to_client(css_x, css_y)
        self.page.touchscreen.tap(cx, cy)
        return (cx, cy)

    def tap(self, x_frac: float, y_frac: float) -> tuple[float, float]:
        """Tap fractional coordinates (0..1, 0..1) of the live frame."""
        res = self.page.evaluate(
            """([fx, fy]) => {
                const img = document.getElementById('live-frame');
                const geom = window.bwTakeoverGeom;
                if (!img) return null;
                const rawRect = img.getBoundingClientRect();
                const rect = geom
                    ? geom.fittedImageRect(rawRect, img.naturalWidth, img.naturalHeight)
                    : rawRect;
                if (!rect || rect.width <= 0 || rect.height <= 0) return null;
                return { x: rect.left + fx * rect.width, y: rect.top + fy * rect.height };
            }""",
            [float(x_frac), float(y_frac)],
        )
        if not res:
            raise RuntimeError("cannot tap live frame: frame not ready")
        cx, cy = float(res["x"]), float(res["y"])
        self.page.touchscreen.tap(cx, cy)
        return (cx, cy)

    def switch_tab(self, index_or_target: int | str) -> None:
        if isinstance(index_or_target, int):
            self.page.locator("#tab-bar .tab-pill").nth(index_or_target).tap()
        else:
            self.page.locator(f'#tab-bar .tab-pill[data-target-id="{index_or_target}"]').tap()

    def navigate(self, url: str) -> None:
        inp = self.page.locator("#address-input")
        inp.fill(url)
        self.page.locator("#address-go").tap()

    def answer_dialog(
        self, *, accept: bool = True, prompt_text: str | None = None,
    ) -> None:
        self.wait_for_dialog()
        if prompt_text is not None:
            self.page.locator("#js-dialog-input").fill(prompt_text)
        btn = "#js-dialog-ok" if accept else "#js-dialog-cancel"
        self.page.locator(btn).tap()

    # ---- keyboard helpers (#155) ----------------------------------------

    def editables(self) -> list[dict[str, Any]]:
        """The remote editable rects last received from the daemon."""
        val = self.page.evaluate(
            "() => (window.__bwTakeover && Array.isArray(window.__bwTakeover.editables))"
            " ? window.__bwTakeover.editables : []"
        )
        return list(val) if isinstance(val, list) else []

    def wait_for_editables(
        self,
        predicate: Callable[[list[dict[str, Any]]], bool],
        *,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        last: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            last = self.editables()
            if predicate(last):
                return last
            time.sleep(0.1)
        raise TimeoutError(
            f"phone editables did not match predicate within {timeout:.1f}s (last={last!r})"
        )

    def editable_matching(self, **attrs: Any) -> dict[str, Any]:
        """Wait for and return one editable rect whose attributes match."""
        def _match(rects: list[dict[str, Any]]) -> bool:
            return any(
                all(r.get(k) == v for k, v in attrs.items()) for r in rects
            )
        rects = self.wait_for_editables(_match)
        return next(
            r for r in rects
            if all(r.get(k) == v for k, v in attrs.items())
        )

    def tap_editable(self, **attrs: Any) -> tuple[float, float]:
        rect = self.editable_matching(**attrs)
        return self.tap_remote(
            float(rect["x"]) + float(rect["w"]) / 2.0,
            float(rect["y"]) + float(rect["h"]) / 2.0,
        )

    def proxy_state(self) -> dict[str, Any]:
        """Whether the phone's proxy input is focused, and its mirrored attrs.

        Deliberately exposes no ``value``: typed text must never be observable
        through the test hook.
        """
        val = self.page.evaluate(
            """() => {
                const hook = window.__bwTakeover;
                const el = document.getElementById('proxy-input');
                if (!hook || !el) return null;
                const r = el.getBoundingClientRect();
                return {
                    active: document.activeElement === el,
                    targetId: el.dataset.targetId || '',
                    focusGen: Number(el.dataset.focusGen) || 0,
                    bindingId: Number(el.dataset.bindingId) || 0,
                    ringVisible: Boolean(document.getElementById('proxy-focus-ring') &&
                        !document.getElementById('proxy-focus-ring').hidden),
                    type: el.type,
                    autocomplete: el.getAttribute('autocomplete'),
                    inputmode: el.getAttribute('inputmode'),
                    enterkeyhint: el.getAttribute('enterkeyhint'),
                    rect: {left: r.left, top: r.top, width: r.width, height: r.height},
                };
            }"""
        )
        return dict(val) if isinstance(val, dict) else {}

    def wait_for_proxy(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.proxy_state()
            if predicate(last):
                return last
            time.sleep(0.1)
        raise TimeoutError(
            f"phone proxy did not match predicate within {timeout:.1f}s (last={last!r})"
        )

    def type_text(self, text: str) -> None:
        """Type into the focused proxy input (real key + input events)."""
        self.page.keyboard.type(text)

    def press(self, key: str) -> None:
        """Press one key (e.g. ``Backspace``, ``Enter``, ``Shift+Tab``)."""
        self.page.keyboard.press(key)

    def ime_compose(self, stages: list[str], final: str) -> None:
        """Drive a real IME composition on the focused proxy input.

        ``Input.imeSetComposition`` starts/updates a composition (composition
        events fire in the page); ``Input.insertText`` commits it, which is
        what a real IME does when the user picks a candidate.
        """
        cdp = self.context.new_cdp_session(self.page)
        try:
            for text in stages:
                cdp.send(
                    "Input.imeSetComposition",
                    {
                        "text": text,
                        "selectionStart": len(text),
                        "selectionEnd": len(text),
                    },
                )
            cdp.send("Input.insertText", {"text": final})
        finally:
            with contextlib.suppress(Exception):
                cdp.detach()

    def paste(self, text: str) -> None:
        """Dispatch a paste ClipboardEvent with ``text`` on the proxy input."""
        self.page.evaluate(
            """(text) => {
                const el = document.getElementById('proxy-input');
                if (!el) throw new Error('proxy input missing');
                const dt = new DataTransfer();
                dt.setData('text/plain', text);
                el.dispatchEvent(new ClipboardEvent('paste', {
                    clipboardData: dt,
                    bubbles: true,
                    cancelable: true,
                }));
            }""",
            text,
        )

    def capture_input_wire(self) -> None:
        """Record only routing/tap metadata and retain a test-only socket ref."""
        self.page.evaluate("""() => {
            window.__bwTestWire = [];
            const send = WebSocket.prototype.send;
            WebSocket.prototype.send = function(data) {
                if (typeof data === 'string') {
                    const msg = JSON.parse(data);
                    if (['tap', 'bind', 'insert', 'key', 'handback', 'decline'].includes(msg.type)) {
                        window.__bwTestSocket = this;
                        window.__bwTestWire.push({type: msg.type, x: msg.x,
                            targetId: msg.targetId, focusGen: msg.focusGen});
                    }
                }
                return send.call(this, data);
            };
        }""")

    def input_wire(self) -> list[dict[str, Any]]:
        return self.page.evaluate("() => window.__bwTestWire || []")

    def send_input_message(self, payload: dict[str, Any]) -> None:
        """Replay a delayed input packet through the real takeover socket."""
        self.page.evaluate("""payload => {
            if (!window.__bwTestSocket) throw new Error('no captured takeover socket');
            window.__bwTestSocket.send(JSON.stringify(payload));
        }""", payload)

    def open_vault(self) -> None:
        self.page.locator("#vault-btn").tap(timeout=3000)
        self.page.locator("#vault-panel").wait_for(state="visible")
        self.page.wait_for_function("() => document.getElementById('vault-status').textContent !== 'Searching…'")

    def vault_query(self, query: str | None = None) -> str:
        field = self.page.locator("#vault-query")
        if query is not None:
            field.fill(query)
            self.page.locator("#vault-search").tap()
        return field.input_value()

    def vault_results(self) -> list[dict[str, Any]]:
        return self.page.locator(".vault-item").evaluate_all("""nodes => nodes.map(n => ({
            name: n.querySelector('h3').textContent,
            description: n.querySelector('p').textContent,
            fields: Array.from(n.querySelectorAll('[data-field]')).map(b => b.dataset.field),
        }))""")

    def vault_fill(self, item: str, field: str) -> None:
        result = self.page.locator(".vault-item").filter(
            has=self.page.get_by_role("heading", name=item, exact=True),
        )
        result.get_by_role("button", name="Fill " + field, exact=True).tap()

    def vault_status(self, state: str | None = None) -> dict[str, str]:
        note = self.page.locator("#vault-status")
        if state is not None:
            self.page.wait_for_function("s => document.getElementById('vault-status').dataset.state === s", arg=state)
        return {"state": note.get_attribute("data-state") or "", "message": note.inner_text()}

    def vault_retry(self) -> None:
        self.page.locator("#vault-retry").tap()

    def vault_confirm(self) -> None:
        self.page.locator("#vault-confirm").tap()

    def text_frames(self) -> list[str]:
        return list(self._text_frames)

    def keyboard_button(self) -> None:
        """Tap the always-available keyboard button (summons the proxy input)."""
        self.page.locator("#keyboard-btn").tap()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._cdp_session is not None:
            with contextlib.suppress(Exception):
                self._cdp_session.detach()
            self._cdp_session = None
        with contextlib.suppress(Exception):
            self.page.close()
        with contextlib.suppress(Exception):
            self.context.close()
        if self._owns_browser:
            with contextlib.suppress(Exception):
                self.browser.close()
            if self._playwright is not None:
                with contextlib.suppress(Exception):
                    self._playwright.stop()


class TakeoverPhonePool:
    """Shares one separate phone Chrome process across pages within a test."""

    def __init__(
        self,
        *,
        executable_path: Path,
        device: str = "iPhone 13",
        headless: bool = True,
    ) -> None:
        self._executable_path = executable_path
        self._device = device
        self._headless = headless
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._phones: list[TakeoverPhone] = []

    def _ensure_browser(self) -> tuple[Playwright, Browser]:
        if self._playwright is None:
            self._playwright = sync_playwright().start()
        if self._browser is None:
            self._browser = self._playwright.chromium.launch(
                executable_path=str(self._executable_path),
                headless=self._headless,
                args=["--no-proxy-server"],
            )
        return self._playwright, self._browser

    def __call__(self, url: str, *, timeout: float = 20.0) -> TakeoverPhone:
        pw, browser = self._ensure_browser()
        device_opts = dict(pw.devices[self._device])
        context = browser.new_context(**device_opts)
        page = context.new_page()
        phone = TakeoverPhone(
            page=page,
            context=context,
            browser=browser,
            playwright=None,
            owns_browser=False,
        )
        self._phones.append(phone)
        phone.open(url, timeout=timeout)
        return phone

    def close(self) -> None:
        for phone in list(self._phones):
            phone.close()
        self._phones.clear()
        if self._browser is not None:
            with contextlib.suppress(Exception):
                self._browser.close()
            self._browser = None
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                self._playwright.stop()
            self._playwright = None
