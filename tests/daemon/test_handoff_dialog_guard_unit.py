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


# ---- Shared-attach dialog ownership (F1) -----------------------------------


class _Emitter:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Any]] = {}

    def on(self, event: str, fn: Any) -> None:
        self._handlers.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Any) -> None:
        lst = self._handlers.get(event)
        if lst and fn in lst:
            lst.remove(fn)

    def listeners(self, event: str) -> list[Any]:
        return list(self._handlers.get(event, []))


class _Page(_Emitter):
    def __init__(self, url: str, target_id: str = "t1") -> None:
        super().__init__()
        self.url = url
        self.target_id = target_id
        self._impl_obj = self

    def _sync(self, coroutine):
        import asyncio
        return asyncio.run(coroutine)


class _Context(_Emitter):
    def __init__(self) -> None:
        super().__init__()
        self.pages: list[_Page] = []
        self._impl_obj = self

    async def new_cdp_session(self, page):
        class Channel:
            async def send(self, method, params):
                assert method == "Target.getTargetInfo"
                return {"targetInfo": {"targetId": page.target_id}}

            async def detach(self):
                pass

        return Channel()


class _Dialog:
    def __init__(self, page: _Page, dtype: str = "alert") -> None:
        self.page = page
        self.type = dtype
        self.actions: list[str] = []

    def accept(self) -> None:
        self.actions.append("accept")

    def dismiss(self) -> None:
        self.actions.append("dismiss")


def _worker_with_shared_attach(monkeypatch, targets: list[dict[str, Any]]) -> Any:
    from browserwright._executor.process import _Worker
    import browserwright.repl.playwright_handle as ph
    import browserwright.session as session_mod

    worker = _Worker("s-shared")
    worker._context = _Context()
    worker._page = _Page("https://mine.example/")
    worker._shared_dialog_handler = lambda _d: None
    worker._shared_dialog_ctx = worker._context
    monkeypatch.setattr(ph, "_agent_page_targets", lambda _sess: list(targets), raising=False)
    monkeypatch.setattr(
        session_mod, "current_session", lambda: object(), raising=False,
    )
    return worker


def test_shared_attach_handler_leaves_foreign_dialogs_alone(monkeypatch):
    worker = _worker_with_shared_attach(
        monkeypatch, [{"targetId": "t1", "url": "https://mine.example/"}],
    )
    # Same URL as our page, but a different exact target id (URL matching is
    # not ownership evidence in the shared default browser context).
    dlg = _Dialog(_Page("https://mine.example/", target_id="user-tab"))
    worker._handle_shared_attach_dialog(dlg)
    assert dlg.actions == []


def test_shared_attach_handler_ignores_doubt_and_no_targets(monkeypatch):
    worker = _worker_with_shared_attach(
        monkeypatch,
        [
            {"targetId": "t1", "url": "https://same.example/"},
            {"targetId": "t2", "url": "https://same.example/"},
        ],
    )
    dlg = _Dialog(_Page("https://same.example/", target_id="unowned-same-url"))
    worker._handle_shared_attach_dialog(dlg)
    assert dlg.actions == []

    worker2 = _worker_with_shared_attach(monkeypatch, [])
    dlg2 = _Dialog(_Page("https://mine.example/"))
    worker2._handle_shared_attach_dialog(dlg2)
    assert dlg2.actions == []


def test_shared_attach_handler_leaves_our_dialog_for_the_handoff(monkeypatch):
    from browserwright.repl import handoff_guard

    worker = _worker_with_shared_attach(
        monkeypatch, [{"targetId": "t1", "url": "https://mine.example/"}],
    )
    handoff_guard.reset_guard_for_tests()
    try:
        handoff_guard.apply_stamp("h-shared", 1)
        dlg = _Dialog(_Page("https://mine.example/"))
        worker._handle_shared_attach_dialog(dlg)
        assert dlg.actions == []
    finally:
        handoff_guard.reset_guard_for_tests()


def test_shared_attach_handler_mirrors_default_for_our_page(monkeypatch):
    worker = _worker_with_shared_attach(
        monkeypatch, [{"targetId": "t1", "url": "https://mine.example/"}],
    )
    page = _Page("https://mine.example/")
    dlg = _Dialog(page)
    worker._handle_shared_attach_dialog(dlg)
    assert dlg.actions == ["dismiss"]

    # beforeunload mirrors Playwright's accept default
    dlg2 = _Dialog(_Page("https://mine.example/"), dtype="beforeunload")
    worker._handle_shared_attach_dialog(dlg2)
    assert dlg2.actions == ["accept"]

    # An agent-registered handler means Playwright calls it; we do nothing.
    page.on("dialog", lambda _d: None)
    dlg3 = _Dialog(page)
    worker._handle_shared_attach_dialog(dlg3)
    assert dlg3.actions == []


def test_shared_attach_handler_installed_only_for_attach_cdp():
    from types import SimpleNamespace

    from browserwright._executor.process import _Worker

    for record, expected in (
        ({"backend": "cdp", "owner": "attach"}, 1),
        ({"backend": "cdp", "owner": "create"}, 0),
        ({"backend": "extension", "owner": "attach"}, 0),
    ):
        worker = _Worker("s-install")
        ctx = _Context()
        worker._context = ctx
        sess = SimpleNamespace(session_record=record)
        worker._install_shared_attach_dialog_handler(sess)
        assert len(ctx.listeners("dialog")) == expected, record
