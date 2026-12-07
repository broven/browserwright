"""Executor-side read-allowlist guard enforced while a handoff is pending (ADR-0018).

Authority & state model:
  - The daemon is the authority: ``exec_relay._ws_to_executor`` stamps every
    ``ExecuteRequest`` with ``handoff = {"id": <pending id | None>, "gen": <int>}``
    where ``gen`` increments on every handoff state change of that session.
  - Guard state lives in plain **module globals** (one executor worker thread),
    NOT in a ``ContextVar``: Playwright's greenlet-run event handlers would
    otherwise see a ``ContextVar``'s default and run unguarded.
  - Updates are **sticky**: only a strictly newer ``gen`` (or ``handoff()``
    returning inside a request with the new ``gen``) updates the guard. A
    request queued before ``handoff()`` ran carries an older ``gen`` and stays
    guarded.
  - Only the temporary **suspension** used by built-in views (``snapshot()``,
    ``read_markdown()``, ``tabs()``) and internal executor plumbing is scoped
    via a ``ContextVar``.

Enforcement is **default-deny**:
  - Every public attribute of every ``SyncBase`` subclass in
    ``playwright.sync_api`` NOT in :data:`ALLOWED_PLAYWRIGHT_ATTRS` is wrapped
    at class level to raise :class:`~browserwright.errors.HandoffActive` before
    sending any CDP traffic.
  - ``browserwright.cdp.CDPSession.send`` and ``.attach`` on the control
    connection are likewise wrapped (raw CDP is blocked while guarded).
  - :data:`BLOCKED_PLAYWRIGHT_ATTRS` enumerates every known blocked attribute
    so a unit test fails whenever a Playwright upgrade adds an unclassified
    API, forcing a deliberate allow-vs-block review.

Allowlist edges (convention per revision Q29, not a security boundary):
  - ``Locator.screenshot`` and ``ElementHandle.screenshot`` may scroll the
    element into view when capturing; kept allowed so agents can still inspect
    elements visually during handoff.
  - Reads stay allowed on purpose; secrecy relies on never logging or writing
    secrets rather than isolating a same-machine agent from page DOM reads.
"""
from __future__ import annotations

import contextvars
import functools
from contextlib import contextmanager
from typing import Any, Iterator

from ..errors import HandoffActive

# Plain module globals (NOT ContextVar): greenlet callbacks must see the active
# handoff guard.
_active_handoff_id: str | None = None
_active_gen: int = -1
_installed: bool = False
_guard_change_hook: Any = None

# Only the suspension for built-in views / internal executor plumbing is scoped.
_suspend_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "bw_handoff_guard_suspend_depth", default=0
)


def set_guard_change_hook(callback: Any) -> None:
    """Register an executor hook invoked when the handoff guard toggles on/off."""
    global _guard_change_hook
    _guard_change_hook = callback


def apply_stamp(handoff_id: str | None, gen: int) -> bool:
    """Sticky guard state update from daemon authority stamp or ``handoff()``.

    Ignores stamps whose ``gen`` is not strictly greater than the last applied
    ``gen`` so requests queued before ``handoff()`` cannot un-guard the session.
    """
    global _active_handoff_id, _active_gen
    if not isinstance(gen, int) or isinstance(gen, bool):
        return False
    if gen <= _active_gen:
        return False
    was_guarded = _active_handoff_id is not None
    _active_gen = gen
    _active_handoff_id = handoff_id if isinstance(handoff_id, str) and handoff_id else None
    now_guarded = _active_handoff_id is not None
    if was_guarded != now_guarded and callable(_guard_change_hook):
        try:
            _guard_change_hook(now_guarded)
        except Exception:  # noqa: BLE001 - hook must not break stamp updates
            pass
    return True


def current_handoff_id() -> str | None:
    return _active_handoff_id


def current_gen() -> int:
    return _active_gen


def is_guarded() -> bool:
    return _active_handoff_id is not None and _suspend_depth.get() == 0


def check_guard(action: str = "") -> None:
    """Raise ``HandoffActive`` immediately if the session is currently guarded."""
    if is_guarded():
        raise HandoffActive(handoff_id=_active_handoff_id or "", action=action)


@contextmanager
def suspend_handoff_guard() -> Iterator[None]:
    """Temporarily suspend guard checks for built-in read views and internal
    executor plumbing (``snapshot()``, ``read_markdown()``, ``tabs()``,
    cold-start / rebind)."""
    token = _suspend_depth.set(_suspend_depth.get() + 1)
    try:
        yield
    finally:
        _suspend_depth.reset(token)


def reset_guard_for_tests() -> None:
    """Reset sticky guard state between unit tests."""
    global _active_handoff_id, _active_gen, _guard_change_hook
    _active_handoff_id = None
    _active_gen = -1
    _guard_change_hook = None


# ---------------------------------------------------------------------------
# Single reviewed read-allowlist and explicit-block decision tables
# ---------------------------------------------------------------------------

#: ``(ClassName, attr_name)`` pairs ALLOWED while a handoff is pending.
#: Everything NOT in this set is blocked at runtime (default-deny).
ALLOWED_PLAYWRIGHT_ATTRS: frozenset[tuple[str, str]] = frozenset({
    # Browser (read-only metadata & listener registration)
    ("Browser", "browser_type"),
    ("Browser", "contexts"),
    ("Browser", "is_connected"),
    ("Browser", "on"),
    ("Browser", "once"),
    ("Browser", "version"),
    # BrowserContext (read-only inspection & listeners; new_cdp_session/route/new_page blocked)
    ("BrowserContext", "background_pages"),
    ("BrowserContext", "browser"),
    ("BrowserContext", "cookies"),
    ("BrowserContext", "is_closed"),
    ("BrowserContext", "on"),
    ("BrowserContext", "once"),
    ("BrowserContext", "pages"),
    ("BrowserContext", "service_workers"),
    # Page (read-only inspection, locator builders, passive waits, screenshots, listeners)
    # Note: Page.evaluate*, eval_on_selector*, add_init_script, expose_*, route*, goto, click, etc. are BLOCKED.
    ("Page", "aria_snapshot"),
    ("Page", "console_messages"),
    ("Page", "content"),
    ("Page", "context"),
    ("Page", "frame"),
    ("Page", "frame_locator"),
    ("Page", "frames"),
    ("Page", "get_attribute"),
    ("Page", "get_by_alt_text"),
    ("Page", "get_by_label"),
    ("Page", "get_by_placeholder"),
    ("Page", "get_by_ref"),
    ("Page", "get_by_role"),
    ("Page", "get_by_test_id"),
    ("Page", "get_by_text"),
    ("Page", "get_by_title"),
    ("Page", "inner_html"),
    ("Page", "inner_text"),
    ("Page", "input_value"),
    ("Page", "is_checked"),
    ("Page", "is_closed"),
    ("Page", "is_disabled"),
    ("Page", "is_editable"),
    ("Page", "is_enabled"),
    ("Page", "is_hidden"),
    ("Page", "is_visible"),
    ("Page", "locator"),
    ("Page", "main_frame"),
    ("Page", "on"),
    ("Page", "once"),
    ("Page", "opener"),
    ("Page", "page_errors"),
    ("Page", "query_selector"),
    ("Page", "query_selector_all"),
    ("Page", "requests"),
    ("Page", "screenshot"),
    ("Page", "text_content"),
    ("Page", "title"),
    ("Page", "url"),
    ("Page", "viewport_size"),
    ("Page", "wait_for_load_state"),
    ("Page", "wait_for_selector"),
    ("Page", "wait_for_timeout"),
    ("Page", "wait_for_url"),
    ("Page", "workers"),
    # Frame (same read-only surface as Page; evaluate*/goto/click/etc. blocked)
    ("Frame", "child_frames"),
    ("Frame", "content"),
    ("Frame", "frame_element"),
    ("Frame", "frame_locator"),
    ("Frame", "get_attribute"),
    ("Frame", "get_by_alt_text"),
    ("Frame", "get_by_label"),
    ("Frame", "get_by_placeholder"),
    ("Frame", "get_by_role"),
    ("Frame", "get_by_test_id"),
    ("Frame", "get_by_text"),
    ("Frame", "get_by_title"),
    ("Frame", "inner_html"),
    ("Frame", "inner_text"),
    ("Frame", "input_value"),
    ("Frame", "is_checked"),
    ("Frame", "is_detached"),
    ("Frame", "is_disabled"),
    ("Frame", "is_editable"),
    ("Frame", "is_enabled"),
    ("Frame", "is_hidden"),
    ("Frame", "is_visible"),
    ("Frame", "locator"),
    ("Frame", "name"),
    ("Frame", "page"),
    ("Frame", "parent_frame"),
    ("Frame", "query_selector"),
    ("Frame", "query_selector_all"),
    ("Frame", "text_content"),
    ("Frame", "title"),
    ("Frame", "url"),
    ("Frame", "wait_for_load_state"),
    ("Frame", "wait_for_selector"),
    ("Frame", "wait_for_timeout"),
    ("Frame", "wait_for_url"),
    # FrameLocator (pure query builder)
    ("FrameLocator", "first"),
    ("FrameLocator", "frame_locator"),
    ("FrameLocator", "get_by_alt_text"),
    ("FrameLocator", "get_by_label"),
    ("FrameLocator", "get_by_placeholder"),
    ("FrameLocator", "get_by_role"),
    ("FrameLocator", "get_by_test_id"),
    ("FrameLocator", "get_by_text"),
    ("FrameLocator", "get_by_title"),
    ("FrameLocator", "last"),
    ("FrameLocator", "locator"),
    ("FrameLocator", "nth"),
    ("FrameLocator", "owner"),
    # Locator (read-only queries & chaining; edge note: Locator.screenshot may
    # scroll the element into view — accepted convention per Q29)
    ("Locator", "all"),
    ("Locator", "all_inner_texts"),
    ("Locator", "all_text_contents"),
    ("Locator", "and_"),
    ("Locator", "aria_snapshot"),
    ("Locator", "bounding_box"),
    ("Locator", "content_frame"),
    ("Locator", "count"),
    ("Locator", "describe"),
    ("Locator", "description"),
    ("Locator", "element_handle"),
    ("Locator", "element_handles"),
    ("Locator", "filter"),
    ("Locator", "first"),
    ("Locator", "frame_locator"),
    ("Locator", "get_attribute"),
    ("Locator", "get_by_alt_text"),
    ("Locator", "get_by_label"),
    ("Locator", "get_by_placeholder"),
    ("Locator", "get_by_role"),
    ("Locator", "get_by_test_id"),
    ("Locator", "get_by_text"),
    ("Locator", "get_by_title"),
    ("Locator", "inner_html"),
    ("Locator", "inner_text"),
    ("Locator", "input_value"),
    ("Locator", "is_checked"),
    ("Locator", "is_disabled"),
    ("Locator", "is_editable"),
    ("Locator", "is_enabled"),
    ("Locator", "is_hidden"),
    ("Locator", "is_visible"),
    ("Locator", "last"),
    ("Locator", "locator"),
    ("Locator", "normalize"),
    ("Locator", "nth"),
    ("Locator", "or_"),
    ("Locator", "page"),
    ("Locator", "screenshot"),
    ("Locator", "text_content"),
    ("Locator", "visible"),
    ("Locator", "wait_for"),
    ("Locator", "within"),
    # ElementHandle (read-only queries; edge note: ElementHandle.screenshot may scroll)
    ("ElementHandle", "bounding_box"),
    ("ElementHandle", "content_frame"),
    ("ElementHandle", "get_attribute"),
    ("ElementHandle", "inner_html"),
    ("ElementHandle", "inner_text"),
    ("ElementHandle", "input_value"),
    ("ElementHandle", "is_checked"),
    ("ElementHandle", "is_disabled"),
    ("ElementHandle", "is_editable"),
    ("ElementHandle", "is_enabled"),
    ("ElementHandle", "is_hidden"),
    ("ElementHandle", "is_visible"),
    ("ElementHandle", "owner_frame"),
    ("ElementHandle", "query_selector"),
    ("ElementHandle", "query_selector_all"),
    ("ElementHandle", "screenshot"),
    ("ElementHandle", "text_content"),
    ("ElementHandle", "wait_for_element_state"),
    ("ElementHandle", "wait_for_selector"),
    # JSHandle (read-only property inspection; evaluate*/dispose blocked)
    ("JSHandle", "as_element"),
    ("JSHandle", "get_properties"),
    ("JSHandle", "get_property"),
    ("JSHandle", "json_value"),
    # CDPSession (send/detach BLOCKED; listener registration harmless)
    ("CDPSession", "on"),
    ("CDPSession", "once"),
    # Event payload objects (read-only metadata; mutating actions blocked)
    ("ConsoleMessage", "args"),
    ("ConsoleMessage", "location"),
    ("ConsoleMessage", "page"),
    ("ConsoleMessage", "text"),
    ("ConsoleMessage", "timestamp"),
    ("ConsoleMessage", "type"),
    ("ConsoleMessage", "worker"),
    ("Dialog", "default_value"),
    ("Dialog", "message"),
    ("Dialog", "page"),
    ("Dialog", "type"),
    ("Download", "failure"),
    ("Download", "page"),
    ("Download", "path"),
    ("Download", "suggested_filename"),
    ("Download", "url"),
    ("FileChooser", "element"),
    ("FileChooser", "is_multiple"),
    ("FileChooser", "page"),
    ("Request", "all_headers"),
    ("Request", "existing_response"),
    ("Request", "failure"),
    ("Request", "frame"),
    ("Request", "header_value"),
    ("Request", "headers"),
    ("Request", "headers_array"),
    ("Request", "is_navigation_request"),
    ("Request", "method"),
    ("Request", "post_data"),
    ("Request", "post_data_buffer"),
    ("Request", "post_data_json"),
    ("Request", "redirected_from"),
    ("Request", "redirected_to"),
    ("Request", "resource_type"),
    ("Request", "response"),
    ("Request", "service_worker"),
    ("Request", "sizes"),
    ("Request", "timing"),
    ("Request", "url"),
    ("Response", "all_headers"),
    ("Response", "body"),
    ("Response", "finished"),
    ("Response", "frame"),
    ("Response", "from_service_worker"),
    ("Response", "header_value"),
    ("Response", "header_values"),
    ("Response", "headers"),
    ("Response", "headers_array"),
    ("Response", "http_version"),
    ("Response", "json"),
    ("Response", "ok"),
    ("Response", "request"),
    ("Response", "security_details"),
    ("Response", "server_addr"),
    ("Response", "status"),
    ("Response", "status_text"),
    ("Response", "text"),
    ("Response", "url"),
    ("WebError", "error"),
    ("WebError", "location"),
    ("WebError", "page"),
    ("WebSocket", "is_closed"),
    ("WebSocket", "on"),
    ("WebSocket", "once"),
    ("WebSocket", "url"),
    ("Worker", "on"),
    ("Worker", "once"),
    ("Worker", "url"),
    # SyncBase common listener methods
    ("SyncBase", "on"),
    ("SyncBase", "once"),
    ("SyncBase", "remove_listener"),
})

#: Explicitly reviewed BLOCKED ``(ClassName, attr_name)`` pairs.
#: At runtime, default-deny blocks EVERYTHING outside ``ALLOWED_PLAYWRIGHT_ATTRS``
#: regardless of this table; this table exists so the unit test flags any newly
#: introduced Playwright API for explicit review.
BLOCKED_PLAYWRIGHT_ATTRS: frozenset[tuple[str, str]] = frozenset({
    # APIRequest / APIRequestContext / APIResponse / APIResponseAssertions
    ("APIRequest", "new_context"),
    ("APIRequestContext", "add_cookies"),
    ("APIRequestContext", "clear_cookies"),
    ("APIRequestContext", "cookies"),
    ("APIRequestContext", "delete"),
    ("APIRequestContext", "dispose"),
    ("APIRequestContext", "fetch"),
    ("APIRequestContext", "get"),
    ("APIRequestContext", "head"),
    ("APIRequestContext", "patch"),
    ("APIRequestContext", "post"),
    ("APIRequestContext", "put"),
    ("APIRequestContext", "storage_state"),
    ("APIRequestContext", "tracing"),
    ("APIResponse", "body"),
    ("APIResponse", "dispose"),
    ("APIResponse", "headers"),
    ("APIResponse", "headers_array"),
    ("APIResponse", "json"),
    ("APIResponse", "ok"),
    ("APIResponse", "security_details"),
    ("APIResponse", "server_addr"),
    ("APIResponse", "status"),
    ("APIResponse", "status_text"),
    ("APIResponse", "text"),
    ("APIResponse", "timing"),
    ("APIResponse", "url"),
    ("APIResponseAssertions", "not_to_be_ok"),
    ("APIResponseAssertions", "to_be_ok"),
    # Browser
    ("Browser", "bind"),
    ("Browser", "close"),
    ("Browser", "new_browser_cdp_session"),
    ("Browser", "new_context"),
    ("Browser", "new_page"),
    ("Browser", "start_tracing"),
    ("Browser", "stop_tracing"),
    ("Browser", "unbind"),
    # BrowserContext
    ("BrowserContext", "add_cookies"),
    ("BrowserContext", "add_init_script"),
    ("BrowserContext", "clear_cookies"),
    ("BrowserContext", "clear_permissions"),
    ("BrowserContext", "clock"),
    ("BrowserContext", "close"),
    ("BrowserContext", "credentials"),
    ("BrowserContext", "debugger"),
    ("BrowserContext", "expect_console_message"),
    ("BrowserContext", "expect_event"),
    ("BrowserContext", "expect_page"),
    ("BrowserContext", "expose_binding"),
    ("BrowserContext", "expose_function"),
    ("BrowserContext", "grant_permissions"),
    ("BrowserContext", "new_cdp_session"),
    ("BrowserContext", "new_page"),
    ("BrowserContext", "request"),
    ("BrowserContext", "route"),
    ("BrowserContext", "route_from_har"),
    ("BrowserContext", "route_web_socket"),
    ("BrowserContext", "set_default_navigation_timeout"),
    ("BrowserContext", "set_default_timeout"),
    ("BrowserContext", "set_extra_http_headers"),
    ("BrowserContext", "set_geolocation"),
    ("BrowserContext", "set_offline"),
    ("BrowserContext", "set_storage_state"),
    ("BrowserContext", "storage_state"),
    ("BrowserContext", "tracing"),
    ("BrowserContext", "unroute"),
    ("BrowserContext", "unroute_all"),
    ("BrowserContext", "wait_for_event"),
    # BrowserType
    ("BrowserType", "connect"),
    ("BrowserType", "connect_over_cdp"),
    ("BrowserType", "executable_path"),
    ("BrowserType", "launch"),
    ("BrowserType", "launch_persistent_context"),
    ("BrowserType", "name"),
    # CDPSession (raw CDP)
    ("CDPSession", "detach"),
    ("CDPSession", "send"),
    # Clock
    ("Clock", "fast_forward"),
    ("Clock", "install"),
    ("Clock", "pause_at"),
    ("Clock", "resume"),
    ("Clock", "run_for"),
    ("Clock", "set_fixed_time"),
    ("Clock", "set_system_time"),
    # Credentials
    ("Credentials", "create"),
    ("Credentials", "delete"),
    ("Credentials", "get"),
    ("Credentials", "install"),
    # Debugger
    ("Debugger", "next"),
    ("Debugger", "on"),
    ("Debugger", "once"),
    ("Debugger", "paused_details"),
    ("Debugger", "request_pause"),
    ("Debugger", "resume"),
    ("Debugger", "run_to"),
    # Dialog / Disposable / Download / FileChooser
    ("Dialog", "accept"),
    ("Dialog", "dismiss"),
    ("Disposable", "close"),
    ("Disposable", "dispose"),
    ("Download", "cancel"),
    ("Download", "delete"),
    ("Download", "save_as"),
    ("FileChooser", "set_files"),
    # ElementHandle
    ("ElementHandle", "check"),
    ("ElementHandle", "click"),
    ("ElementHandle", "dblclick"),
    ("ElementHandle", "dispatch_event"),
    ("ElementHandle", "eval_on_selector"),
    ("ElementHandle", "eval_on_selector_all"),
    ("ElementHandle", "fill"),
    ("ElementHandle", "focus"),
    ("ElementHandle", "hover"),
    ("ElementHandle", "press"),
    ("ElementHandle", "scroll_into_view_if_needed"),
    ("ElementHandle", "select_option"),
    ("ElementHandle", "select_text"),
    ("ElementHandle", "set_checked"),
    ("ElementHandle", "set_input_files"),
    ("ElementHandle", "tap"),
    ("ElementHandle", "type"),
    ("ElementHandle", "uncheck"),
    # Frame
    ("Frame", "add_script_tag"),
    ("Frame", "add_style_tag"),
    ("Frame", "check"),
    ("Frame", "click"),
    ("Frame", "dblclick"),
    ("Frame", "dispatch_event"),
    ("Frame", "drag_and_drop"),
    ("Frame", "eval_on_selector"),
    ("Frame", "eval_on_selector_all"),
    ("Frame", "evaluate"),
    ("Frame", "evaluate_handle"),
    ("Frame", "expect_navigation"),
    ("Frame", "fill"),
    ("Frame", "focus"),
    ("Frame", "goto"),
    ("Frame", "hover"),
    ("Frame", "press"),
    ("Frame", "select_option"),
    ("Frame", "set_checked"),
    ("Frame", "set_content"),
    ("Frame", "set_input_files"),
    ("Frame", "tap"),
    ("Frame", "type"),
    ("Frame", "uncheck"),
    ("Frame", "wait_for_function"),
    ("Frame", "webmcp"),
    # JSHandle
    ("JSHandle", "dispose"),
    ("JSHandle", "evaluate"),
    ("JSHandle", "evaluate_handle"),
    # Keyboard / Mouse / Touchscreen
    ("Keyboard", "down"),
    ("Keyboard", "insert_text"),
    ("Keyboard", "press"),
    ("Keyboard", "type"),
    ("Keyboard", "up"),
    ("Mouse", "click"),
    ("Mouse", "dblclick"),
    ("Mouse", "down"),
    ("Mouse", "move"),
    ("Mouse", "up"),
    ("Mouse", "wheel"),
    ("Touchscreen", "tap"),
    # Locator
    ("Locator", "blur"),
    ("Locator", "check"),
    ("Locator", "clear"),
    ("Locator", "click"),
    ("Locator", "dblclick"),
    ("Locator", "dispatch_event"),
    ("Locator", "drag_to"),
    ("Locator", "drop"),
    ("Locator", "evaluate"),
    ("Locator", "evaluate_all"),
    ("Locator", "evaluate_handle"),
    ("Locator", "fill"),
    ("Locator", "focus"),
    ("Locator", "hide_highlight"),
    ("Locator", "highlight"),
    ("Locator", "hover"),
    ("Locator", "press"),
    ("Locator", "press_sequentially"),
    ("Locator", "scroll_into_view_if_needed"),
    ("Locator", "select_option"),
    ("Locator", "select_text"),
    ("Locator", "set_checked"),
    ("Locator", "set_input_files"),
    ("Locator", "tap"),
    ("Locator", "type"),
    ("Locator", "uncheck"),
    ("Locator", "wait_for_function"),
    # LocatorAssertions / PageAssertions
    ("LocatorAssertions", "not_to_be_attached"),
    ("LocatorAssertions", "not_to_be_checked"),
    ("LocatorAssertions", "not_to_be_disabled"),
    ("LocatorAssertions", "not_to_be_editable"),
    ("LocatorAssertions", "not_to_be_empty"),
    ("LocatorAssertions", "not_to_be_enabled"),
    ("LocatorAssertions", "not_to_be_focused"),
    ("LocatorAssertions", "not_to_be_hidden"),
    ("LocatorAssertions", "not_to_be_in_viewport"),
    ("LocatorAssertions", "not_to_be_visible"),
    ("LocatorAssertions", "not_to_contain_class"),
    ("LocatorAssertions", "not_to_contain_text"),
    ("LocatorAssertions", "not_to_have_accessible_description"),
    ("LocatorAssertions", "not_to_have_accessible_error_message"),
    ("LocatorAssertions", "not_to_have_accessible_name"),
    ("LocatorAssertions", "not_to_have_attribute"),
    ("LocatorAssertions", "not_to_have_class"),
    ("LocatorAssertions", "not_to_have_count"),
    ("LocatorAssertions", "not_to_have_css"),
    ("LocatorAssertions", "not_to_have_id"),
    ("LocatorAssertions", "not_to_have_js_property"),
    ("LocatorAssertions", "not_to_have_role"),
    ("LocatorAssertions", "not_to_have_text"),
    ("LocatorAssertions", "not_to_have_value"),
    ("LocatorAssertions", "not_to_have_values"),
    ("LocatorAssertions", "not_to_match_aria_snapshot"),
    ("LocatorAssertions", "to_be_attached"),
    ("LocatorAssertions", "to_be_checked"),
    ("LocatorAssertions", "to_be_disabled"),
    ("LocatorAssertions", "to_be_editable"),
    ("LocatorAssertions", "to_be_empty"),
    ("LocatorAssertions", "to_be_enabled"),
    ("LocatorAssertions", "to_be_focused"),
    ("LocatorAssertions", "to_be_hidden"),
    ("LocatorAssertions", "to_be_in_viewport"),
    ("LocatorAssertions", "to_be_visible"),
    ("LocatorAssertions", "to_contain_class"),
    ("LocatorAssertions", "to_contain_text"),
    ("LocatorAssertions", "to_have_accessible_description"),
    ("LocatorAssertions", "to_have_accessible_error_message"),
    ("LocatorAssertions", "to_have_accessible_name"),
    ("LocatorAssertions", "to_have_attribute"),
    ("LocatorAssertions", "to_have_class"),
    ("LocatorAssertions", "to_have_count"),
    ("LocatorAssertions", "to_have_css"),
    ("LocatorAssertions", "to_have_id"),
    ("LocatorAssertions", "to_have_js_property"),
    ("LocatorAssertions", "to_have_role"),
    ("LocatorAssertions", "to_have_text"),
    ("LocatorAssertions", "to_have_value"),
    ("LocatorAssertions", "to_have_values"),
    ("LocatorAssertions", "to_match_aria_snapshot"),
    ("PageAssertions", "not_to_have_title"),
    ("PageAssertions", "not_to_have_url"),
    ("PageAssertions", "not_to_match_aria_snapshot"),
    ("PageAssertions", "to_have_title"),
    ("PageAssertions", "to_have_url"),
    ("PageAssertions", "to_match_aria_snapshot"),
    # Page
    ("Page", "add_init_script"),
    ("Page", "add_locator_handler"),
    ("Page", "add_script_tag"),
    ("Page", "add_style_tag"),
    ("Page", "bring_to_front"),
    ("Page", "cancel_pick_locator"),
    ("Page", "check"),
    ("Page", "clear_console_messages"),
    ("Page", "clear_page_errors"),
    ("Page", "click"),
    ("Page", "clock"),
    ("Page", "close"),
    ("Page", "dblclick"),
    ("Page", "dispatch_event"),
    ("Page", "drag_and_drop"),
    ("Page", "emulate_media"),
    ("Page", "eval_on_selector"),
    ("Page", "eval_on_selector_all"),
    ("Page", "evaluate"),
    ("Page", "evaluate_handle"),
    ("Page", "expect_console_message"),
    ("Page", "expect_download"),
    ("Page", "expect_event"),
    ("Page", "expect_file_chooser"),
    ("Page", "expect_navigation"),
    ("Page", "expect_popup"),
    ("Page", "expect_request"),
    ("Page", "expect_request_finished"),
    ("Page", "expect_response"),
    ("Page", "expect_websocket"),
    ("Page", "expect_worker"),
    ("Page", "expose_binding"),
    ("Page", "expose_function"),
    ("Page", "fill"),
    ("Page", "focus"),
    ("Page", "go_back"),
    ("Page", "go_forward"),
    ("Page", "goto"),
    ("Page", "hide_highlight"),
    ("Page", "hover"),
    ("Page", "keyboard"),
    ("Page", "local_storage"),
    ("Page", "mouse"),
    ("Page", "pause"),
    ("Page", "pdf"),
    ("Page", "pick_locator"),
    ("Page", "press"),
    ("Page", "reload"),
    ("Page", "remove_locator_handler"),
    ("Page", "request"),
    ("Page", "request_gc"),
    ("Page", "route"),
    ("Page", "route_from_har"),
    ("Page", "route_web_socket"),
    ("Page", "screencast"),
    ("Page", "select_option"),
    ("Page", "session_storage"),
    ("Page", "set_checked"),
    ("Page", "set_content"),
    ("Page", "set_default_navigation_timeout"),
    ("Page", "set_default_timeout"),
    ("Page", "set_extra_http_headers"),
    ("Page", "set_input_files"),
    ("Page", "set_viewport_size"),
    ("Page", "tap"),
    ("Page", "touchscreen"),
    ("Page", "type"),
    ("Page", "uncheck"),
    ("Page", "unroute"),
    ("Page", "unroute_all"),
    ("Page", "video"),
    ("Page", "wait_for_event"),
    ("Page", "wait_for_function"),
    ("Page", "webmcp"),
    # Playwright / Route / Screencast / Selectors / SyncContextManager / Tracing / Video / WebMCP / WebSocket / WebSocketRoute / WebStorage / Worker
    ("Playwright", "chromium"),
    ("Playwright", "devices"),
    ("Playwright", "firefox"),
    ("Playwright", "request"),
    ("Playwright", "selectors"),
    ("Playwright", "stop"),
    ("Playwright", "webkit"),
    ("Route", "abort"),
    ("Route", "continue_"),
    ("Route", "fallback"),
    ("Route", "fetch"),
    ("Route", "fulfill"),
    ("Route", "request"),
    ("Screencast", "hide_actions"),
    ("Screencast", "hide_overlays"),
    ("Screencast", "show_actions"),
    ("Screencast", "show_chapter"),
    ("Screencast", "show_overlay"),
    ("Screencast", "show_overlays"),
    ("Screencast", "start"),
    ("Screencast", "stop"),
    ("Selectors", "register"),
    ("Selectors", "set_test_id_attribute"),
    ("SyncContextManager", "close"),
    ("Tracing", "group"),
    ("Tracing", "group_end"),
    ("Tracing", "start"),
    ("Tracing", "start_chunk"),
    ("Tracing", "start_har"),
    ("Tracing", "stop"),
    ("Tracing", "stop_chunk"),
    ("Tracing", "stop_har"),
    ("Video", "delete"),
    ("Video", "path"),
    ("Video", "save_as"),
    ("WebMCP", "call_tool"),
    ("WebMCP", "tools"),
    ("WebSocket", "expect_event"),
    ("WebSocket", "wait_for_event"),
    ("WebSocketRoute", "close"),
    ("WebSocketRoute", "connect_to_server"),
    ("WebSocketRoute", "on_close"),
    ("WebSocketRoute", "on_message"),
    ("WebSocketRoute", "protocols"),
    ("WebSocketRoute", "send"),
    ("WebSocketRoute", "url"),
    ("WebStorage", "clear"),
    ("WebStorage", "get_item"),
    ("WebStorage", "items"),
    ("WebStorage", "remove_item"),
    ("WebStorage", "set_item"),
    ("Worker", "evaluate"),
    ("Worker", "evaluate_handle"),
    ("Worker", "expect_event"),
})

#: Classification of every name in ``browserwright.EXPORTS`` during a handoff.
EXPORTS_HANDOFF_POLICY: dict[str, str] = {
    # Non-browser HTTP escape hatch
    "http_get": "read",
    # Session tab management
    "tabs": "read",
    "switch_tab": "blocked",
    # Handoff control (idempotent start)
    "handoff": "read",
    # Local disk memory / site skills (no browser mutation)
    "bootstrap_site": "read",
    "remember": "read",
    "remember_global": "read",
    "remember_preference": "read",
    "memory_read": "read",
    "list_site_skills": "read",
    "load_site_skill": "read",
    # Task execution drives the browser → blocked during handoff
    "run_task": "blocked",
    # Exported exception classes
    "BrowserwrightError": "error_type",
    "PageLoadFailed": "error_type",
    "ElementNotFound": "error_type",
    "AuthWall": "error_type",
    "Captcha": "error_type",
    "NetworkError": "error_type",
    "DaemonUnavailable": "error_type",
    "CDPError": "error_type",
    "NeedsUserConfirm": "error_type",
    "UnsupportedContentType": "error_type",
    "TabMatchError": "error_type",
    "OperationTimeout": "error_type",
    "HandoffActive": "error_type",
}


def iter_sync_base_subclasses(base_cls: type) -> list[type]:
    """Recursively enumerate every ``SyncBase`` subclass (deterministic order)."""
    seen: set[type] = set()

    def _walk(cls: type) -> None:
        for sub in cls.__subclasses__():
            if sub not in seen:
                seen.add(sub)
                _walk(sub)

    _walk(base_cls)
    return sorted(seen, key=lambda c: c.__name__)


def _wrap_callable(fn: Any, label: str) -> Any:
    @functools.wraps(fn)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        check_guard(label)
        return fn(*args, **kwargs)

    return guarded


def _wrap_property(prop: property, label: str) -> property:
    orig_fget = prop.fget

    def guarded_get(self: Any) -> Any:
        check_guard(label)
        if orig_fget is None:
            raise AttributeError(f"unreadable attribute {label}")
        return orig_fget(self)

    return property(guarded_get, prop.fset, prop.fdel, prop.__doc__)


def install_handoff_guard() -> None:
    """Install the default-deny class-level handoff guard once in the executor.

    Must run AFTER ``install_screenshot_defaults`` and ``install_human_input``
    so this wrapper is the **outermost** layer on every Playwright sync class.
    Also wraps ``browserwright.cdp.CDPSession.send`` / ``.attach`` (raw CDP on
    the control connection).
    """
    global _installed
    if _installed:
        return
    _installed = True

    import playwright.sync_api  # noqa: F401 - ensure all subclasses are imported
    from playwright._impl._sync_base import SyncBase

    for cls in iter_sync_base_subclasses(SyncBase):
        cls_name = cls.__name__
        for attr, member in list(cls.__dict__.items()):
            if attr.startswith("_"):
                continue
            if (cls_name, attr) in ALLOWED_PLAYWRIGHT_ATTRS:
                continue
            label = f"{cls_name}.{attr}"
            if isinstance(member, property):
                setattr(cls, attr, _wrap_property(member, label))
            elif isinstance(member, staticmethod):
                setattr(cls, attr, staticmethod(_wrap_callable(member.__func__, label)))
            elif isinstance(member, classmethod):
                setattr(cls, attr, classmethod(_wrap_callable(member.__func__, label)))
            elif callable(member):
                setattr(cls, attr, _wrap_callable(member, label))

    # Control-connection raw CDP counts as raw cdp(): block when guarded.
    from ..cdp import CDPSession as ControlCDPSession

    for meth in ("send", "attach"):
        native = getattr(ControlCDPSession, meth)
        setattr(
            ControlCDPSession,
            meth,
            _wrap_callable(native, f"ControlCDPSession.{meth}"),
        )
