"""`--print-skill` is how every harness learns handoff (#149 user story 14).

The primitive line comes from EXPORTS; the *how* (tell the user in one line,
the re-runnable wait loop, the exit codes, never ask for secrets in chat) only
exists in skill_runtime.md prose, so this pins it.
"""
from __future__ import annotations

from browserwright.skill_doc import render


def test_print_skill_teaches_the_handoff_loop_and_exit_codes():
    doc = render()
    assert "handoff(reason" in doc
    assert "browserwright handoff wait <id>" in doc
    assert "never ask for a password or code in chat" in doc
    assert "in ONE line" in doc
    lines = doc.splitlines()
    for code, meaning in (("**0**", "handed back"), ("**75**", "still pending"),
                          ("**4**", "declined"), ("**3**", "expired or cancelled"),
                          ("**1**", "unknown handoff id")):
        # The code and its meaning on the same bullet, so a swap fails.
        assert any(line.startswith(f"- {code}") and meaning in line for line in lines), (code, meaning)
    assert "HandoffActive" in doc
    assert "Known limitations on the extension backend (E1–E8)" in doc
    assert "native browser UI" in doc


def test_print_skill_explains_vault_fills_to_the_agent():
    doc = render()
    # The value isn't returned, the agent must not fetch it itself, and the
    # secrecy is a convention (Q29), not a promise that the agent can't see it.
    assert "Vault" in doc and "approved-secret" in doc
    assert "It is not returned to you" in doc
    assert "This is a convention, not a guarantee" in doc
    assert "never sees the value" not in doc
    # What the user will run into, so the agent's one-line message can warn them.
    assert "per vault item and field" in doc and "not tied to the site" in doc
    assert "Retry" in doc
    assert "secretary isn't installed" in doc
