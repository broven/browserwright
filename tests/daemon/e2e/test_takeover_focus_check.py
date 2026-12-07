"""FOCUS_CHECK_JS in a real Chrome: identity of the tapped editable vs focus.

The daemon trusts this script to decide whether typed text may follow a tap,
so its cases run against Chromium's own hit-testing and focus model.
"""
from __future__ import annotations

import pytest
from playwright.sync_api import sync_playwright

from browserwright.daemon.server.live_view import FOCUS_CHECK_JS

from .conftest import _find_cft_binary

PAGES = {
    # B cancels mousedown and hides itself on click: the point then hits body.
    "hidden_after_click": (
        "<input id=a style='position:absolute;left:10px;top:10px'>"
        "<input id=b style='position:absolute;left:10px;top:100px'"
        " onmousedown='event.preventDefault()' onclick='this.style.display=\"none\"'>"
    ),
    "shadow_siblings": (
        "<div id=host></div><script>const r=document.getElementById('host')"
        ".attachShadow({mode:'open'});r.innerHTML="
        "\"<input id=a style='position:absolute;left:10px;top:10px'>"
        "<input id=b style='position:absolute;left:10px;top:100px'>\";</script>"
    ),
    "same_origin_iframe": (
        "<iframe id=f style='position:absolute;left:0;top:0;width:400px;height:300px;border:0'"
        " srcdoc=\"<input id=a style='position:absolute;left:10px;top:10px'>"
        "<input id=b style='position:absolute;left:10px;top:100px'>\"></iframe>"
    ),
    "body_editor": "<body contenteditable><p id=p style='margin:20px'>hello world</p></body>",
    "label": (
        "<label id=l style='position:absolute;left:10px;top:100px'>Name"
        "<input id=a></label>"
    ),
}


def _check(page, x, y) -> bool:
    return page.evaluate(FOCUS_CHECK_JS.replace("%X%", repr(float(x))).replace("%Y%", repr(float(y))))


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=str(_find_cft_binary()), headless=True)
        try:
            yield b
        finally:
            b.close()


def _page(browser, name):
    page = browser.new_page()
    page.set_content("<!doctype html>" + PAGES[name])
    return page


def test_hidden_after_click_with_focus_left_on_a_is_not_b(browser):
    page = _page(browser, "hidden_after_click")
    page.focus("#a")
    page.mouse.click(20, 110)  # click B: mousedown cancelled, B hides
    assert page.evaluate("document.activeElement.id") == "a"
    assert _check(page, 20, 110) is False


def test_shadow_sibling_focus_mismatch_is_detected(browser):
    page = _page(browser, "shadow_siblings")
    page.evaluate("document.getElementById('host').shadowRoot.getElementById('a').focus()")
    assert _check(page, 20, 110) is False   # tapped B, focus on A
    page.evaluate("document.getElementById('host').shadowRoot.getElementById('b').focus()")
    assert _check(page, 20, 110) is True


def test_same_origin_iframe_focus_mismatch_is_detected(browser):
    page = _page(browser, "same_origin_iframe")
    page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    page.evaluate("document.getElementById('f').contentDocument.getElementById('a').focus()")
    assert _check(page, 20, 110) is False
    page.evaluate("document.getElementById('f').contentDocument.getElementById('b').focus()")
    assert _check(page, 20, 110) is True


def test_whole_page_editor_is_accepted(browser):
    page = _page(browser, "body_editor")
    page.mouse.click(40, 30)
    assert _check(page, 40, 30) is True


def test_label_tap_counts_for_its_control(browser):
    page = _page(browser, "label")
    page.mouse.click(15, 105)
    assert page.evaluate("document.activeElement.id") == "a"
    assert _check(page, 15, 105) is True
