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

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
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
