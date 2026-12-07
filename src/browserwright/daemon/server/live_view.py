"""Per-handoff live screencast fan-out over the takeover WebSocket (ADR-0018).

One ``HandoffLiveView`` exists per pending handoff that has >= 1 connected
viewer:
  - On first viewer connect: resolves the session's front tab, opens a
    backend-agnostic ``PageChannel`` via ``Upstream.open_page_channel``, calls
    ``Page.enable``, ``Page.bringToFront`` (so background tabs produce frames),
    and ``Page.startScreencast``.
  - Never calls any ``Emulation.*`` method on the remote page.
  - Wire format per frame: one text JSON message
    ``{"type":"frame","seq":n,"metadata":{...},"targetId":"..."}`` immediately
    followed by one binary message carrying the raw JPEG bytes.
  - Tab updates: text JSON ``{"type":"tab","targetId","url","title"}`` on
    initial attach, ``switch_to(target_id)``, main-frame ``Page.frameNavigated``
    / ``Page.navigatedWithinDocument``, and ``Target.targetInfoChanged``.
  - Backpressure: each ``Page.screencastFrame`` is acked with
    ``Page.screencastFrameAck`` **after** handing the frame to every viewer's
    single-slot send queue (slow viewers drop older unsent frames rather than
    buffering).
  - Teardown: stops the screencast and closes the ``PageChannel`` when the
    last viewer leaves or the handoff leaves ``pending``.
  - Logging: never logs frame payloads or ws message bodies; only counts/types
    at DEBUG on the takeover logger.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .upstream import PageChannel

logger = logging.getLogger("browserwright.daemon.server.takeover")

SCREENCAST_FORMAT = "jpeg"
SCREENCAST_QUALITY = 60
SCREENCAST_MAX_WIDTH = 1280
SCREENCAST_MAX_HEIGHT = 1280
SCREENCAST_EVERY_NTH_FRAME = 1

OpenChannelFn = Callable[[str, str], Awaitable[PageChannel]]
ResolveFrontTabFn = Callable[[str], Awaitable[dict[str, str]]]


class LiveViewViewer:
    """Per-socket outbound pump with single-slot frame dropping backpressure."""

    def __init__(self, conn: Any, *, handoff_id: str) -> None:
        self.conn = conn
        self._handoff_id = handoff_id
        self._pending_tabs: list[str] = []
        self._pending_frame: tuple[str, bytes] | None = None
        self._wake = asyncio.Event()
        self._closed = False
        self.dropped_frames = 0
        self.sent_frames = 0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._sender_loop())

    def enqueue_tab(self, tab_json: str) -> None:
        if self._closed:
            return
        # Keep only the latest few tab messages if a viewer stalls.
        if len(self._pending_tabs) >= 8:
            self._pending_tabs.pop(0)
        self._pending_tabs.append(tab_json)
        self._wake.set()

    def enqueue_frame(self, header_json: str, jpeg_bytes: bytes) -> None:
        if self._closed:
            return
        if self._pending_frame is not None:
            self.dropped_frames += 1
        self._pending_frame = (header_json, jpeg_bytes)
        self._wake.set()

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pending_tabs.clear()
        self._pending_frame = None
        self._wake.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _sender_loop(self) -> None:
        try:
            while not self._closed:
                await self._wake.wait()
                self._wake.clear()
                while not self._closed:
                    if self._pending_tabs:
                        tab_msg = self._pending_tabs.pop(0)
                        await self.conn.send(tab_msg)
                        continue
                    frame = self._pending_frame
                    if frame is not None:
                        self._pending_frame = None
                        header_json, jpeg_bytes = frame
                        await self.conn.send(header_json)
                        await self.conn.send(jpeg_bytes)
                        self.sent_frames += 1
                        continue
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - socket closed or broken
            logger.debug(
                "live_view(%s): viewer sender ended (%s)",
                self._handoff_id,
                type(e).__name__,
            )
            self._closed = True
            self._pending_tabs.clear()
            self._pending_frame = None


class HandoffLiveView:
    """Single CDP screencast stream fanned out to all viewers of one handoff."""

    def __init__(
        self,
        *,
        handoff_id: str,
        session_id: str,
        open_channel: OpenChannelFn,
        resolve_front_tab: ResolveFrontTabFn,
    ) -> None:
        self.handoff_id = handoff_id
        self.session_id = session_id
        self._open_channel = open_channel
        self._resolve_front_tab = resolve_front_tab
        self._lock = asyncio.Lock()
        self._viewers: set[LiveViewViewer] = set()
        self._channel: PageChannel | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._channel_gen = 0
        self._target_id = ""
        self._tab_url = ""
        self._tab_title = ""
        self._main_frame_id: str | None = None
        self._seq = 0
        self._last_frame: tuple[str, bytes] | None = None
        self._incoming: asyncio.Queue[tuple[int, PageChannel, dict[str, Any]] | None] = (
            asyncio.Queue()
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def is_active(self) -> bool:
        return not self._stopped and bool(self._viewers) and self._channel is not None

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)

    def _tab_payload_json(self) -> str:
        return json.dumps({
            "type": "tab",
            "targetId": self._target_id,
            "url": self._tab_url,
            "title": self._tab_title,
        })

    def _broadcast_tab(self) -> None:
        if not self._target_id and not self._tab_url and not self._tab_title:
            return
        payload = self._tab_payload_json()
        for v in list(self._viewers):
            v.enqueue_tab(payload)

    async def add_viewer(self, conn: Any) -> LiveViewViewer:
        viewer = LiveViewViewer(conn, handoff_id=self.handoff_id)
        async with self._lock:
            if self._stopped:
                raise RuntimeError(f"live view for handoff {self.handoff_id} is stopped")
            first_viewer = not self._viewers
            self._viewers.add(viewer)
            viewer.start()
            if first_viewer or self._channel is None:
                try:
                    await self._start_initial_locked()
                except BaseException:
                    self._viewers.discard(viewer)
                    await viewer.stop()
                    raise
            else:
                # Immediately send current tab and last cached frame so a
                # second viewer joining a static page does not see a blank area.
                if self._target_id or self._tab_url or self._tab_title:
                    viewer.enqueue_tab(self._tab_payload_json())
                if self._last_frame is not None:
                    viewer.enqueue_frame(*self._last_frame)
        logger.debug(
            "live_view(%s): viewer joined count=%d",
            self.handoff_id,
            len(self._viewers),
        )
        return viewer

    async def remove_viewer(self, viewer: LiveViewViewer) -> bool:
        """Remove ``viewer``. Returns ``True`` when this was the last viewer."""
        async with self._lock:
            self._viewers.discard(viewer)
            await viewer.stop()
            empty = not self._viewers
            if empty:
                await self._stop_locked()
            logger.debug(
                "live_view(%s): viewer left remaining=%d",
                self.handoff_id,
                len(self._viewers),
            )
            return empty

    async def switch_to(
        self,
        target_id: str,
        *,
        url: str | None = None,
        title: str | None = None,
    ) -> None:
        """Switch the live screencast to another target (used by #153)."""
        if not isinstance(target_id, str) or not target_id:
            raise ValueError("switch_to requires a non-empty target_id")
        async with self._lock:
            if self._stopped:
                return
            await self._attach_target_locked(
                target_id,
                url=url if url is not None else "",
                title=title if title is not None else "",
            )

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _start_initial_locked(self) -> None:
        tab = await self._resolve_front_tab(self.session_id)
        target_id = str(tab.get("targetId") or "")
        if not target_id:
            raise RuntimeError(
                f"cannot start live view for session {self.session_id}: no active target"
            )
        await self._attach_target_locked(
            target_id,
            url=str(tab.get("url") or ""),
            title=str(tab.get("title") or ""),
        )

    async def _close_channel_locked(self) -> None:
        unsub = self._unsubscribe
        self._unsubscribe = None
        if unsub is not None:
            with contextlib.suppress(Exception):
                unsub()
        ch = self._channel
        self._channel = None
        self._channel_gen += 1
        self._last_frame = None
        self._main_frame_id = None
        if ch is not None:
            with contextlib.suppress(Exception):
                await ch.close()

    async def _attach_target_locked(
        self,
        target_id: str,
        *,
        url: str = "",
        title: str = "",
    ) -> None:
        await self._close_channel_locked()
        if self._stopped or not self._viewers:
            return

        ch = await self._open_channel(self.session_id, target_id)
        try:
            if self._stopped or not self._viewers:
                await ch.close()
                return
            gen = self._channel_gen + 1
            self._channel_gen = gen
            self._channel = ch
            self._target_id = target_id
            self._tab_url = url
            self._tab_title = title
            self._main_frame_id = None

            if self._worker_task is None or self._worker_task.done():
                self._worker_task = asyncio.create_task(self._frame_worker())

            self._unsubscribe = ch.subscribe(
                lambda ev, _g=gen, _c=ch: self._on_channel_event(_g, _c, ev)
            )
            self._broadcast_tab()

            # Enable Page events for navigation updates (best-effort).
            with contextlib.suppress(Exception):
                await ch.send("Page.enable", {})
            # Bring background tabs to the front so Chrome emits frames (E4).
            with contextlib.suppress(Exception):
                await ch.send("Page.bringToFront", {})
            # Start JPEG screencast; never touch Emulation.* on the remote page.
            await ch.send(
                "Page.startScreencast",
                {
                    "format": SCREENCAST_FORMAT,
                    "quality": SCREENCAST_QUALITY,
                    "maxWidth": SCREENCAST_MAX_WIDTH,
                    "maxHeight": SCREENCAST_MAX_HEIGHT,
                    "everyNthFrame": SCREENCAST_EVERY_NTH_FRAME,
                },
            )
            logger.debug(
                "live_view(%s): screencast started target=%s",
                self.handoff_id,
                target_id,
            )
        except BaseException:
            # Close immediately on any error/cancellation so no channel leaks.
            if self._channel is ch:
                await self._close_channel_locked()
            else:
                with contextlib.suppress(Exception):
                    await ch.close()
            raise

    async def _stop_locked(self) -> None:
        self._stopped = True
        for v in list(self._viewers):
            await v.stop()
        self._viewers.clear()
        await self._close_channel_locked()
        worker = self._worker_task
        self._worker_task = None
        if worker is not None and not worker.done():
            self._incoming.put_nowait(None)
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
        while not self._incoming.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._incoming.get_nowait()
        logger.debug("live_view(%s): stopped", self.handoff_id)

    def _on_channel_event(
        self, gen: int, ch: PageChannel, event: dict[str, Any],
    ) -> None:
        if self._stopped or gen != self._channel_gen:
            return
        method = event.get("method")
        params = event.get("params") or {}
        if method == "Page.screencastFrame":
            self._incoming.put_nowait((gen, ch, params))
            return
        if method == "Page.frameNavigated":
            frame = params.get("frame") if isinstance(params, dict) else None
            if isinstance(frame, dict) and not frame.get("parentId"):
                fid = frame.get("id")
                if isinstance(fid, str) and fid:
                    self._main_frame_id = fid
                new_url = frame.get("url")
                if isinstance(new_url, str) and new_url != self._tab_url:
                    self._tab_url = new_url
                    self._broadcast_tab()
            return
        if method == "Page.navigatedWithinDocument":
            fid = params.get("frameId") if isinstance(params, dict) else None
            new_url = params.get("url") if isinstance(params, dict) else None
            if (
                isinstance(new_url, str)
                and new_url != self._tab_url
                and (self._main_frame_id is None or fid == self._main_frame_id)
            ):
                self._tab_url = new_url
                self._broadcast_tab()
            return
        if method == "Target.targetInfoChanged":
            info = params.get("targetInfo") if isinstance(params, dict) else None
            if isinstance(info, dict) and info.get("targetId") == self._target_id:
                new_url = info.get("url")
                new_title = info.get("title")
                changed = False
                if isinstance(new_url, str) and new_url != self._tab_url:
                    self._tab_url = new_url
                    changed = True
                if isinstance(new_title, str) and new_title != self._tab_title:
                    self._tab_title = new_title
                    changed = True
                if changed:
                    self._broadcast_tab()
            return

    async def _frame_worker(self) -> None:
        """Process one screencastFrame at a time: fan out to queues, then ack."""
        try:
            while not self._stopped:
                item = await self._incoming.get()
                if item is None:
                    return
                gen, ch, params = item
                if self._stopped or gen != self._channel_gen:
                    continue
                data_b64 = params.get("data")
                frame_sid = params.get("sessionId")
                if not isinstance(data_b64, str) or not data_b64:
                    continue
                try:
                    jpeg_bytes = base64.b64decode(data_b64)
                except Exception:  # noqa: BLE001 - drop corrupt frame
                    continue

                raw_meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
                metadata = {
                    "deviceWidth": raw_meta.get("deviceWidth", 0),
                    "deviceHeight": raw_meta.get("deviceHeight", 0),
                    "offsetTop": raw_meta.get("offsetTop", 0),
                    "pageScaleFactor": raw_meta.get("pageScaleFactor", 1),
                    "scrollOffsetX": raw_meta.get("scrollOffsetX", 0),
                    "scrollOffsetY": raw_meta.get("scrollOffsetY", 0),
                    "timestamp": raw_meta.get("timestamp"),
                }
                self._seq += 1
                header_json = json.dumps({
                    "type": "frame",
                    "seq": self._seq,
                    "metadata": metadata,
                    "targetId": self._target_id,
                })
                self._last_frame = (header_json, jpeg_bytes)

                # Hand frame to every viewer's single-slot send queue FIRST.
                viewers = list(self._viewers)
                for viewer in viewers:
                    viewer.enqueue_frame(header_json, jpeg_bytes)

                logger.debug(
                    "live_view(%s): frame seq=%d viewers=%d bytes=%d",
                    self.handoff_id,
                    self._seq,
                    len(viewers),
                    len(jpeg_bytes),
                )

                # Ack AFTER the frame was handed to the viewers' send queues
                # (natural backpressure: never more than one un-acked frame).
                if frame_sid is not None and not self._stopped and gen == self._channel_gen:
                    with contextlib.suppress(Exception):
                        await ch.send(
                            "Page.screencastFrameAck",
                            {"sessionId": frame_sid},
                            timeout=5.0,
                        )
        except asyncio.CancelledError:
            raise


class LiveViewManager:
    """Tracks active per-handoff ``HandoffLiveView`` instances."""

    def __init__(
        self,
        *,
        open_channel: OpenChannelFn,
        resolve_front_tab: ResolveFrontTabFn,
    ) -> None:
        self._open_channel = open_channel
        self._resolve_front_tab = resolve_front_tab
        self._views: dict[str, HandoffLiveView] = {}

    def get(self, handoff_id: str) -> HandoffLiveView | None:
        lv = self._views.get(handoff_id)
        if lv is not None and lv.is_active:
            return lv
        return None

    def active_handoff_ids(self) -> list[str]:
        return sorted(hid for hid, lv in self._views.items() if lv.is_active)

    def active_count(self) -> int:
        return sum(1 for lv in self._views.values() if lv.is_active)

    async def add_viewer(
        self, handoff_id: str, session_id: str, conn: Any,
    ) -> LiveViewViewer:
        lv = self._views.get(handoff_id)
        if lv is None or lv._stopped:
            lv = HandoffLiveView(
                handoff_id=handoff_id,
                session_id=session_id,
                open_channel=self._open_channel,
                resolve_front_tab=self._resolve_front_tab,
            )
            self._views[handoff_id] = lv
        try:
            return await lv.add_viewer(conn)
        except BaseException:
            if lv.viewer_count == 0 and self._views.get(handoff_id) is lv:
                self._views.pop(handoff_id, None)
            raise

    async def remove_viewer(self, handoff_id: str, viewer: LiveViewViewer) -> None:
        lv = self._views.get(handoff_id)
        if lv is None:
            await viewer.stop()
            return
        empty = await lv.remove_viewer(viewer)
        if empty and self._views.get(handoff_id) is lv:
            self._views.pop(handoff_id, None)

    async def stop(self, handoff_id: str) -> None:
        lv = self._views.pop(handoff_id, None)
        if lv is not None:
            await lv.stop()

    async def stop_all(self) -> None:
        views = list(self._views.values())
        self._views.clear()
        for lv in views:
            await lv.stop()
