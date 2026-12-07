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
    "input_in_editor": (
        "<div id=ed contenteditable style='position:absolute;left:0;top:0;width:500px;height:300px'>"
        "text <input id=inner style='position:absolute;left:10px;top:100px'></div>"
    ),
    "scaled_iframe": (
        "<iframe id=f style='position:absolute;left:0;top:0;width:200px;height:200px;border:0;"
        "transform:scale(2);transform-origin:0 0'"
        " srcdoc=\"<body style='margin:0'><input id=a style='position:absolute;left:0;top:10px;width:40px'>"
        "<input id=b style='position:absolute;left:0;top:60px;width:40px'></body>\"></iframe>"
    ),
    "nested_iframes": (
        "<iframe id=f1 style='position:absolute;left:0;top:0;width:400px;height:300px;border:0'"
        " srcdoc=\"<iframe id=f2 style='position:absolute;left:0;top:0;width:380px;height:280px;border:0'"
        " srcdoc='<input id=a style=position:absolute;left:10px;top:10px>"
        "<input id=b style=position:absolute;left:10px;top:100px>'></iframe>\"></iframe>"
    ),
    "shadowed_form": (
        "<input id=outside style='position:absolute;left:300px;top:10px'>"
        "<form id=frm><input name=getAttribute id=a"
        " style='position:absolute;left:10px;top:10px'>"
        "<span id=s style='position:absolute;left:10px;top:100px'>not a field</span></form>"
    ),
    "deep_shadow": (
        "<div id=ed contenteditable style='position:absolute;left:0;top:0;width:500px;height:400px'>"
        "<div id=host></div></div><script>let h=document.getElementById('host');"
        "for(let i=0;i<18;i++){const r=h.attachShadow({mode:'open'});"
        "r.innerHTML=(i<17)?'<div class=h></div>':\"<input id=deep onmousedown='event.preventDefault()'"
        " style='position:absolute;left:10px;top:100px'>\";h=r.querySelector('.h')||h;}</script>"
    ),
    "iframe_editor": (
        "<iframe id=f style='position:absolute;left:0;top:0;width:400px;height:300px;border:0'"
        " srcdoc=\"<div id=ed contenteditable style='position:absolute;left:10px;top:10px;"
        "width:200px;height:80px'>edit me</div>\"></iframe>"
    ),
    "textbox_span": (
        "<div id=ed contenteditable style='position:absolute;left:0;top:0;width:400px;height:200px'>"
        "<span role=textbox id=sp style='position:absolute;left:10px;top:50px'>inline</span></div>"
    ),
    "fractional_iframe": (
        "<iframe id=f style='position:absolute;left:0;top:0;width:200.4px;height:100px;border:0'"
        " srcdoc=\"<body style='margin:0'><input id=a style='position:absolute;left:0;top:10px;"
        "width:100px;box-sizing:border-box'><input id=b style='position:absolute;left:100px;"
        "top:10px;width:100px;box-sizing:border-box'></body>\"></iframe>"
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


def test_native_input_inside_an_editor_keeps_its_own_identity(browser):
    page = _page(browser, "input_in_editor")
    page.focus("#inner")
    assert _check(page, 20, 110) is True    # tapped the input, it has focus
    page.focus("#ed")
    assert _check(page, 20, 110) is False   # tapped the input, editor kept focus


def test_scaled_iframe_maps_the_point_into_the_frame(browser):
    page = _page(browser, "scaled_iframe")
    page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    frame = "document.getElementById('f').contentDocument"
    # B is at frame (0..40, 60..) -> top-level (0..80, 120..) at scale 2.
    page.evaluate(f"{frame}.getElementById('b').focus()")
    assert _check(page, 20, 130) is True
    page.evaluate(f"{frame}.getElementById('a').focus()")
    assert _check(page, 20, 130) is False


def test_nested_same_origin_frames_are_followed(browser):
    page = _page(browser, "nested_iframes")
    inner = ("document.getElementById('f1').contentDocument"
             ".getElementById('f2').contentDocument")
    page.wait_for_function(f"{inner} && {inner}.getElementById('b')")
    page.evaluate(f"{inner}.getElementById('b').focus()")
    assert _check(page, 20, 110) is True
    page.evaluate(f"{inner}.getElementById('a').focus()")
    assert _check(page, 20, 110) is False


def test_shadowed_dom_methods_never_throw(browser):
    # Walking up from the span reaches the form, whose `getAttribute` is
    # shadowed by the control named "getAttribute".
    page = _page(browser, "shadowed_form")
    page.focus("#outside")
    assert _check(page, 20, 105) is False
    page.focus("#a")
    assert _check(page, 20, 20) is True


def test_exhausted_shadow_descent_is_never_a_pass(browser):
    page = _page(browser, "deep_shadow")
    page.focus("#ed")
    page.mouse.click(20, 110)   # the deep input cancels mousedown; editor keeps focus
    assert _check(page, 20, 110) is False


def test_contenteditable_inside_a_same_origin_frame_is_accepted(browser):
    page = _page(browser, "iframe_editor")
    page.wait_for_function("document.getElementById('f').contentDocument.getElementById('ed')")
    page.mouse.click(40, 30)
    assert page.evaluate(
        "document.getElementById('f').contentDocument.activeElement.id") == "ed"
    assert _check(page, 40, 30) is True


def test_role_textbox_span_inside_an_editor_follows_the_focused_editor(browser):
    page = _page(browser, "textbox_span")
    page.mouse.click(20, 55)
    assert page.evaluate("document.activeElement.id") == "ed"
    assert _check(page, 20, 55) is True


def test_fractional_frame_width_is_not_mistaken_for_a_transform(browser):
    page = _page(browser, "fractional_iframe")
    page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    page.mouse.click(179.2, 20)
    assert page.evaluate(
        "document.getElementById('f').contentDocument.activeElement.id") == "b"
    assert _check(page, 179.2, 20) is True
