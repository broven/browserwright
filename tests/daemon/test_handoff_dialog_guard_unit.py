"""Unit test for #153's executor-side dialog auto-dismiss guard (ADR-0018 4c).

Playwright dismisses a JS dialog whenever it believes no ``dialog`` listener is
registered; while a handoff is pending the executor must keep no-op listeners
armed so a guarded read (``page.title()`` or the executor's own event pumping)
cannot answer the human's dialog away.
"""
from __future__ import annotations

from typing import Any


def test_executor_dialog_guard_registers_and_removes_noop_handler():
    from browserwright._executor.process import _Worker
    from browserwright.repl import handoff_guard

    class _FakeEmitter:
        def __init__(self) -> None:
            self.listeners: dict[str, list[Any]] = {}

        def on(self, event: str, fn: Any) -> None:
            self.listeners.setdefault(event, []).append(fn)

        def remove_listener(self, event: str, fn: Any) -> None:
            lst = self.listeners.get(event)
            if lst and fn in lst:
                lst.remove(fn)

    class _FakePage(_FakeEmitter):
        pass

    class _FakeContext(_FakeEmitter):
        def __init__(self, pages: list[_FakePage]) -> None:
            super().__init__()
            self.pages = pages

    p1 = _FakePage()
    p2 = _FakePage()
    ctx = _FakeContext([p1])

    worker = _Worker("s-dlg")
    worker._connected = True
    worker._context = ctx
    worker._page = p1

    handoff_guard.reset_guard_for_tests()
    try:
        # Guard activates -> context & p1 get noop dialog handler
        handoff_guard.apply_stamp("h-1", 1)
        worker._sync_dialog_guard()
        assert len(ctx.listeners.get("dialog", [])) == 1
        assert len(p1.listeners.get("dialog", [])) == 1
        assert len(ctx.listeners.get("page", [])) == 1

        # New page added while guarded -> gets handler via context page listener
        ctx.pages.append(p2)
        for cb in list(ctx.listeners.get("page", [])):
            cb(p2)
        assert len(p2.listeners.get("dialog", [])) == 1

        # Guard lifts -> all noop dialog & page listeners removed
        handoff_guard.apply_stamp(None, 2)
        worker._sync_dialog_guard()
        assert ctx.listeners.get("dialog", []) == []
        assert ctx.listeners.get("page", []) == []
        assert p1.listeners.get("dialog", []) == []
        assert p2.listeners.get("dialog", []) == []
    finally:
        handoff_guard.reset_guard_for_tests()


def test_executor_dialog_guard_survives_context_replacement():
    from browserwright._executor.process import _Worker
    from browserwright.repl import handoff_guard

    class _Emitter:
        def __init__(self) -> None:
            self.listeners: dict[str, list[Any]] = {}

        def on(self, event: str, fn: Any) -> None:
            self.listeners.setdefault(event, []).append(fn)

        def remove_listener(self, event: str, fn: Any) -> None:
            lst = self.listeners.get(event)
            if lst and fn in lst:
                lst.remove(fn)

    class _Page(_Emitter):
        pass

    class _Context(_Emitter):
        def __init__(self) -> None:
            super().__init__()
            self.pages: list[_Page] = []

    worker = _Worker("s-dlg2")
    worker._connected = True
    old_ctx = _Context()
    old_page = _Page()
    worker._context = old_ctx
    worker._page = old_page
    handoff_guard.reset_guard_for_tests()
    try:
        handoff_guard.apply_stamp("h-2", 1)
        worker._sync_dialog_guard()
        assert len(old_ctx.listeners.get("dialog", [])) == 1

        # Reconnect replaced the context under an armed guard: re-arm on the new one.
        new_ctx = _Context()
        new_page = _Page()
        worker._context = new_ctx
        worker._page = new_page
        worker._sync_dialog_guard()
        assert len(new_ctx.listeners.get("dialog", [])) == 1
        assert len(new_page.listeners.get("dialog", [])) == 1
    finally:
        handoff_guard.reset_guard_for_tests()
