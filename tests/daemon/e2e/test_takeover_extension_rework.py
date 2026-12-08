"""#156 review regressions at the real extension and production phone-JS seams.

JPEG receipt and native image decode are gated independently on the test phone.
The hidden control notice is synthetic because captured Xvfb tabs report visible;
frames, the image loader, the extension relay and takeover.js are all real.
"""
from __future__ import annotations

import json

import pytest

from .test_takeover_extension import extension_workspace, interactive_site  # noqa: F401 - fixtures
from .test_takeover_extension import _cli, _new_session, _start_handoff, _wait_until
from .test_takeover_extension import kb_site  # noqa: F401 - shared fixture
from .test_human_input_no_focus import _Worker
from .test_l2_multisession import _extension_id_from_path


def _phone_with_socket(pool, url):
    phone = pool("about:blank")
    phone.page.add_init_script("""(() => {
        const Original = WebSocket;
        window.WebSocket = class extends Original {
            constructor(...args) { super(...args); window.__testSocket = this; }
        };
    })()""")
    phone.open(url)
    return phone


@pytest.mark.parametrize("gap", ["hidden", "gone"])
def test_pre_gap_jpeg_decode_cannot_clear_the_hidden_hint(
    extension_workspace, interactive_site, takeover_phone, e2e_artifacts_dir, gap,
):
    runtime = extension_workspace
    sid = _new_session(runtime, interactive_site.base_url + "/stage", "gap-decode-review")
    phone = None
    try:
        handoff = _start_handoff(sid, runtime, "Gate receipt, gap and decode separately")
        phone = _phone_with_socket(takeover_phone, handoff["url"])
        phone.wait_for_frames(3)
        phone.page.evaluate("""() => {
            const socket = __testSocket;
            const receive = socket.onmessage;
            window.__realReceive = receive;
            let receivedBinary = false;
            socket.onmessage = function(event) {
                if (typeof event.data !== 'string') {
                    if (receivedBinary) return;
                    receivedBinary = true;
                } else if (receivedBinary && JSON.parse(event.data).type === 'frame') return;
                return receive.call(this, event);
            };
            const image = document.getElementById('live-frame');
            let proto = image, descriptor;
            while (proto && !(descriptor = Object.getOwnPropertyDescriptor(proto, 'onload')))
                proto = Object.getPrototypeOf(proto);
            if (!descriptor || !descriptor.set) throw Error('native image onload setter missing');
            window.__heldDecodes = [];
            Object.defineProperty(image, 'onload', {configurable:true,
                get() { return descriptor.get.call(image); },
                set(fn) { descriptor.set.call(image, event => __heldDecodes.push({fn,event})); }
            });
        }""")
        phone.page.wait_for_function("() => __heldDecodes.length === 1")
        notice = {"type": "tab", "gone": True} if gap == "gone" else {
            "type": "stream", "active": False, "reason": "hidden"}
        outcome = phone.page.evaluate("""notice => {
            const image = document.getElementById('live-frame');
            const hint = document.getElementById('no-frames-hint');
            const before = __bwTakeover.frames;
            __realReceive.call(__testSocket, new MessageEvent('message', {data:
                JSON.stringify(notice)}));
            const shownAtGap = !hint.hidden;
            const held = __heldDecodes.shift();
            held.fn.call(image, held.event); // actual pre-gap JPEG's delayed onload
            return {shownAtGap, shownAfterOldDecode:!hint.hidden,
                framesBeforeOldDecode:before, framesAfterOldDecode:__bwTakeover.frames,
                imageHiddenAfterOldDecode:image.hidden, targetAfterOldDecode:__bwTakeover.lastFrameTargetId};
        }""", notice)
        assert outcome["shownAtGap"] is True
        assert outcome["shownAfterOldDecode"] is True, outcome
        assert outcome["framesAfterOldDecode"] == outcome["framesBeforeOldDecode"], outcome
        if gap == "gone":
            assert outcome["imageHiddenAfterOldDecode"] is True, outcome
            assert outcome["targetAfterOldDecode"] == "", outcome
        phone.page.wait_for_timeout(300)
        assert phone.page.locator("#no-frames-hint").is_visible()
        phone.screenshot(e2e_artifacts_dir / f"takeover-extension-gap-{gap}-phone.png")
        (e2e_artifacts_dir / f"extension-gap-decode-{gap}.json").write_text(json.dumps(outcome, indent=2) + "\n")
        phone.page.evaluate("""() => {
            delete document.getElementById('live-frame').onload;
            __testSocket.onmessage = __realReceive;
        }""")
        phone.wait_for_frames(phone.frame_count() + 2)
        assert not phone.page.locator("#no-frames-hint").is_visible()
        phone.hand_back()
        phone.wait_for_ws_closed()
    finally:
        if phone is not None:
            phone.close()
        _cli(["session", "end", sid], runtime)


def test_renamed_group_rejects_the_phones_still_valid_insert_binding(
    extension_workspace, e2e_chrome, patched_ext_dir, kb_site, takeover_phone,
    e2e_artifacts_dir,
):
    runtime = extension_workspace
    sid = _new_session(runtime, kb_site.base_url + "/stage", "rename-dispatch-review")
    worker = _Worker(e2e_chrome, _extension_id_from_path(patched_ext_dir))
    phone = None
    group = None
    try:
        handoff = _start_handoff(sid, runtime, "Rename removes dispatch authority")
        phone = _phone_with_socket(takeover_phone, handoff["url"])
        phone.wait_for_frames(2)
        phone.capture_input_wire()
        phone.tap_editable(autocomplete="username")
        binding = phone.wait_for_proxy(lambda s: s.get("bindingId", 0) > 0)
        phone.type_text("before")
        tab_id = int(binding["targetId"].removeprefix("ext-tab-"))

        def value():
            return worker.eval(f"chrome.debugger.sendCommand({{tabId:{tab_id}}}, 'Runtime.evaluate', "
                "{expression:documentValue, returnByValue:true}).then(r => r.result.value)".replace(
                    "documentValue", json.dumps("document.getElementById('text-field').value")))

        _wait_until(lambda: value() == "before")
        group_id = worker.eval(f"chrome.tabs.get({tab_id}).then(t => t.groupId)")
        group = worker.eval(f"chrome.tabGroups.get({group_id})")
        phone.page.evaluate("""() => {
            window.__renameErrors = [];
            __testSocket.addEventListener('message', e => {
                if (typeof e.data !== 'string') return;
                const m=JSON.parse(e.data);
                if (m.type==='error') __renameErrors.push(m.code);
            });
        }""")
        worker.eval(f"chrome.tabGroups.update({group_id}, {{title:'User renamed this group'}})")
        # Expire the explicitly accepted <=300ms membership cache window.
        phone.page.wait_for_timeout(350)
        phone.send_input_message({"type": "insert", "text": "must-not-land",
            "targetId": binding["targetId"], "focusGen": binding["focusGen"],
            "bindingId": binding["bindingId"]})
        _wait_until(lambda: phone.page.evaluate("() => __renameErrors.includes('focus_moved')"))
        assert value() == "before"
        (e2e_artifacts_dir / "extension-renamed-group.json").write_text(json.dumps({
            "targetId": binding["targetId"], "original_group_title": group["title"],
            "errors": phone.page.evaluate("() => __renameErrors"), "remote_value": value(),
        }, indent=2) + "\n")
        phone.decline()
        phone.wait_for_ws_closed()
    finally:
        if phone is not None:
            phone.close()
        if group is not None:
            worker.eval(f"chrome.tabGroups.update({group['id']}, {{title:{json.dumps(group['title'])}}})")
        worker.close()
        _cli(["session", "end", sid], runtime)


def test_switcher_includes_a_group_member_created_without_debugger_attachment(
    extension_workspace, e2e_chrome, patched_ext_dir, interactive_site, takeover_phone,
    e2e_artifacts_dir,
):
    runtime = extension_workspace
    url = interactive_site.base_url + "/manual-member"
    sid = _new_session(runtime, interactive_site.base_url + "/stage", "complete-group-review")
    worker = _Worker(e2e_chrome, _extension_id_from_path(patched_ext_dir))
    phone = None
    try:
        owner = worker.eval(f"chrome.tabs.query({{}}).then(ts => ts.find(t => t.url === "
                           f"{json.dumps(interactive_site.base_url + '/stage')}))")
        member = worker.eval(f"chrome.tabs.create({{windowId:{owner['windowId']}, active:false, "
                             f"url:{json.dumps(url)}}}).then(t => t.id)")
        worker.eval(f"chrome.tabs.group({{tabIds:[{member}], groupId:{owner['groupId']}}})")
        attached_before = worker.eval(f"chrome.debugger.getTargets().then(ts => "
                                     f"ts.find(t => t.tabId === {member}).attached)")
        assert attached_before is False, "this regression needs a real unattached member"
        handoff = _start_handoff(sid, runtime, "Show every member of this group")
        phone = _phone_with_socket(takeover_phone, handoff["url"])
        target = f"ext-tab-{member}"
        rows = phone.wait_for_tabs(lambda ts: any(t["targetId"] == target for t in ts))
        assert {t["targetId"] for t in rows} == {f"ext-tab-{owner['id']}", target}
        phone.switch_tab(target)
        _wait_until(lambda: phone.current_tab().get("targetId") == target)
        phone.wait_for_frames(phone.frame_count() + 2)
        phone.tap_remote(160, 95)
        _wait_until(lambda: worker.eval(f"chrome.debugger.sendCommand({{tabId:{member}}}, 'Runtime.evaluate', "
            "{expression:\"document.getElementById('status').textContent\", returnByValue:true})"
            ".then(r => r.result.value)") == "clicked:1")
        (e2e_artifacts_dir / "extension-unattached-member.json").write_text(json.dumps({
            "targetId": target, "attached_before_handoff": attached_before,
            "switcher_targets": [t["targetId"] for t in rows], "clicked": True,
        }, indent=2) + "\n")
        phone.hand_back()
        phone.wait_for_ws_closed()
        result = _cli(["handoff", "wait", handoff["id"], "--timeout", "5"], runtime)
        assert result.returncode == 0 and url in result.stdout, (result.stdout, result.stderr)
    finally:
        if phone is not None:
            phone.close()
        worker.close()
        _cli(["session", "end", sid], runtime)
