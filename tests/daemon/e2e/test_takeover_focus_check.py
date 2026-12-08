"""The tap focus verdict in a real Chrome.

The daemon only lets typed text follow a tap when ``focus_verdict`` says
"match", and only offers the Keyboard fallback on "unknown". These cases run
the production function over a real CDP session: Chromium does the hit test
(frames, transforms, shadow DOM) and the focus bookkeeping. Every structure a
review found is here as a "right focus / left-behind focus" pair.
"""
from __future__ import annotations

import pytest
from playwright.async_api import async_playwright

from browserwright.daemon.server.live_view import FOCUS_WATCH_JS, focus_verdict, focus_watch_call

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
    "slightly_scaled_iframe": (
        "<iframe id=f style='position:absolute;left:0;top:0;width:1000px;height:100px;border:0;"
        "transform:scale(1.008);transform-origin:0 0'"
        " srcdoc=\"<body style='margin:0'><input id=a style='position:absolute;left:0;top:10px;"
        "width:500px;box-sizing:border-box'><input id=b style='position:absolute;left:500px;"
        "top:10px;width:500px;box-sizing:border-box'></body>\"></iframe>"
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
        "<input name=closest id=c style='position:absolute;left:10px;top:150px'>"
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
    "nested_editors": (
        "<div id=outer contenteditable style='position:absolute;left:0;top:0;width:500px;height:300px'>"
        "Outer editor<div contenteditable=false style='position:absolute;left:10px;top:100px'>"
        "<div id=inner contenteditable onmousedown='event.preventDefault()'"
        " style='width:200px;height:40px'>Inner</div></div></div>"
    ),
    "label_wraps_other_input": (
        "<input id=a style='position:absolute;left:300px;top:10px'>"
        "<label for=a style='position:absolute;left:10px;top:100px'>"
        "<input id=b onmousedown='event.preventDefault()'></label>"
    ),
    "scrolled": (
        "<body style='height:3000px;margin:0'>"
        "<input id=hi style='position:absolute;top:50px;left:10px'>"
        "<input id=lo style='position:absolute;top:950px;left:10px'></body>"
    ),
    "frame_in_shadow": (
        "<div id=host></div><script>"
        "const r = document.getElementById('host').attachShadow({mode: 'open'});"
        "const f = document.createElement('iframe'); f.id = 'f';"
        "f.style.cssText = 'position:absolute;left:0;top:0;width:400px;height:300px;border:0';"
        "f.srcdoc = '<input id=a style=\"position:absolute;left:10px;top:10px\">'"
        " + '<input id=b style=\"position:absolute;left:10px;top:100px\">';"
        "r.appendChild(f);</script>"
    ),
    "plain_pair": (
        "<input id=a style='position:absolute;left:10px;top:10px'>"
        "<input id=b onmousedown='event.preventDefault()' style='position:absolute;left:10px;top:100px'>"
    ),
}


@pytest.fixture
async def browser():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=str(_find_cft_binary()), headless=True)
        try:
            yield b
        finally:
            await b.close()


async def _page(browser, name):
    page = await browser.new_page()
    await page.set_content("<!doctype html>" + PAGES[name])
    cdp = await page.context.new_cdp_session(page)

    async def send(method, params):
        return await cdp.send(method, params)

    async def verdict(x, y):
        return await focus_verdict(send, x, y)

    return page, verdict


async def test_hidden_after_click_with_focus_left_on_a_is_not_b(browser):
    page, verdict = await _page(browser, "hidden_after_click")
    await page.focus("#a")
    await page.mouse.click(20, 110)
    assert await page.evaluate("document.activeElement.id") == "a"
    assert await verdict(20, 110) == "mismatch"


async def test_shadow_siblings(browser):
    page, verdict = await _page(browser, "shadow_siblings")
    await page.evaluate("document.getElementById('host').shadowRoot.getElementById('a').focus()")
    assert await verdict(20, 110) == "mismatch"
    await page.evaluate("document.getElementById('host').shadowRoot.getElementById('b').focus()")
    assert await verdict(20, 110) == "match"


async def test_same_origin_iframe(browser):
    page, verdict = await _page(browser, "same_origin_iframe")
    await page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    await page.evaluate("document.getElementById('f').contentDocument.getElementById('a').focus()")
    assert await verdict(20, 110) == "mismatch"
    await page.evaluate("document.getElementById('f').contentDocument.getElementById('b').focus()")
    assert await verdict(20, 110) == "match"


async def test_whole_page_editor(browser):
    page, verdict = await _page(browser, "body_editor")
    await page.mouse.click(40, 30)
    assert await verdict(40, 30) == "match"


async def test_label_tap_counts_for_its_control(browser):
    page, verdict = await _page(browser, "label")
    await page.mouse.click(15, 105)
    assert await page.evaluate("document.activeElement.id") == "a"
    assert await verdict(15, 105) == "match"


async def test_native_input_inside_an_editor_keeps_its_own_identity(browser):
    page, verdict = await _page(browser, "input_in_editor")
    await page.focus("#inner")
    assert await verdict(20, 110) == "match"
    await page.focus("#ed")
    assert await verdict(20, 110) == "mismatch"


async def test_scaled_iframe(browser):
    page, verdict = await _page(browser, "scaled_iframe")
    await page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    frame = "document.getElementById('f').contentDocument"
    await page.evaluate(f"{frame}.getElementById('b').focus()")
    assert await verdict(20, 130) == "match"
    await page.evaluate(f"{frame}.getElementById('a').focus()")
    assert await verdict(20, 130) == "mismatch"


async def test_slightly_scaled_iframe_uses_the_browsers_own_hit_test(browser):
    page, verdict = await _page(browser, "slightly_scaled_iframe")
    await page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    await page.evaluate("document.getElementById('f').contentDocument.getElementById('a').focus()")
    await page.mouse.click(506, 20)  # 506 / 1.008 ≈ 502 inside the frame: B
    assert await page.evaluate(
        "document.getElementById('f').contentDocument.activeElement.id") == "b"
    assert await verdict(506, 20) == "match"
    await page.evaluate("document.getElementById('f').contentDocument.getElementById('a').focus()")
    assert await verdict(506, 20) == "mismatch"


async def test_nested_same_origin_frames(browser):
    page, verdict = await _page(browser, "nested_iframes")
    inner = ("document.getElementById('f1').contentDocument"
             ".getElementById('f2').contentDocument")
    await page.wait_for_function(f"{inner} && {inner}.getElementById('b')")
    await page.evaluate(f"{inner}.getElementById('b').focus()")
    assert await verdict(20, 110) == "match"
    await page.evaluate(f"{inner}.getElementById('a').focus()")
    assert await verdict(20, 110) == "mismatch"


async def test_shadowed_dom_names_never_throw(browser):
    page, verdict = await _page(browser, "shadowed_form")
    await page.focus("#outside")
    assert await verdict(20, 105) == "mismatch"
    await page.focus("#a")
    assert await verdict(20, 20) == "match"


async def test_exhausted_shadow_depth_is_never_a_pass(browser):
    page, verdict = await _page(browser, "deep_shadow")
    await page.focus("#ed")
    await page.mouse.click(20, 110)
    assert await verdict(20, 110) != "match"


async def test_contenteditable_inside_a_same_origin_frame(browser):
    page, verdict = await _page(browser, "iframe_editor")
    await page.wait_for_function("document.getElementById('f').contentDocument.getElementById('ed')")
    await page.mouse.click(40, 30)
    assert await verdict(40, 30) == "match"


async def test_role_textbox_span_inside_an_editor(browser):
    page, verdict = await _page(browser, "textbox_span")
    await page.mouse.click(20, 55)
    assert await page.evaluate("document.activeElement.id") == "ed"
    assert await verdict(20, 55) == "match"


async def test_fractional_frame_width(browser):
    page, verdict = await _page(browser, "fractional_iframe")
    await page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
    await page.mouse.click(179.2, 20)
    assert await verdict(179.2, 20) == "match"


async def test_nested_editor_left_behind_on_the_outer_one(browser):
    page, verdict = await _page(browser, "nested_editors")
    await page.focus("#outer")
    await page.mouse.click(30, 115)  # inner cancels mousedown: outer keeps focus
    assert await page.evaluate("document.activeElement.id") == "outer"
    assert await verdict(30, 115) == "mismatch"


async def test_label_for_a_wrapping_input_b(browser):
    page, verdict = await _page(browser, "label_wraps_other_input")
    await page.focus("#a")
    await page.mouse.click(20, 110)  # B cancels mousedown: A keeps focus
    assert await page.evaluate("document.activeElement.id") == "a"
    assert await verdict(20, 110) == "mismatch"


async def test_plain_mismatch_is_mismatch_not_unknown(browser):
    page, verdict = await _page(browser, "plain_pair")
    await page.focus("#a")
    await page.mouse.click(20, 110)
    assert await verdict(20, 110) == "mismatch"


async def test_scrolled_page_maps_viewport_taps_to_document_coordinates(browser):
    page, verdict = await _page(browser, "scrolled")
    await page.evaluate("window.scrollTo(0, 900)")
    await page.evaluate("document.getElementById('lo').focus({preventScroll: true})")
    assert await verdict(20, 60) == "match"     # #lo sits at viewport y = 50 now
    await page.evaluate("document.getElementById('hi').focus({preventScroll: true})")
    assert await page.evaluate("scrollY") == 900
    assert await verdict(20, 60) == "mismatch"  # focus is on #hi, out of view


async def _watch(page, op):
    await page.evaluate(FOCUS_WATCH_JS)
    return await page.evaluate(focus_watch_call(op, 7))


@pytest.mark.parametrize("where", ["frame", "shadow", "frame_in_shadow"])
async def test_focus_watch_sees_moves_inside_frames_and_shadow_roots(browser, where):
    page_name = {"frame": "same_origin_iframe", "shadow": "shadow_siblings",
                 "frame_in_shadow": "frame_in_shadow"}[where]
    page, _verdict = await _page(browser, page_name)
    if where == "frame":
        await page.wait_for_function("document.getElementById('f').contentDocument.getElementById('b')")
        root = "document.getElementById('f').contentDocument"
    elif where == "shadow":
        root = "document.getElementById('host').shadowRoot"
    else:
        root = ("document.getElementById('host').shadowRoot"
                ".getElementById('f').contentDocument")
        await page.wait_for_function(f"{root} && {root}.getElementById('b')")
    await page.evaluate(f"{root}.getElementById('a').focus()")
    assert await _watch(page, "capture") is True
    assert await _watch(page, "check") is True           # still on A; marks input
    await page.wait_for_timeout(1200)                     # outside the follow window
    await page.evaluate(f"{root}.getElementById('b').focus()")   # someone else moves focus
    assert await _watch(page, "check") is False
    # Our own input moving focus right away is followed.
    await page.evaluate(f"{root}.getElementById('a').focus()")
    assert await _watch(page, "capture") is True
    assert await _watch(page, "check") is True
    await page.evaluate(f"{root}.getElementById('b').focus()")
    assert await _watch(page, "check") is True
