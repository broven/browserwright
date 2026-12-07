"""Handoff ids are CLI positional arguments: they must never look like a flag.

`secrets.token_urlsafe` can start with '-', and `browserwright handoff wait
-xV6I...` then fails as an unknown flag (seen in E2E, about 1 in 64).
"""
from __future__ import annotations

import secrets

from browserwright.daemon.server.handoff import HandoffRegistry


def test_handoff_ids_never_start_with_a_dash(monkeypatch):
    # Force the token source to produce a leading '-' every time.
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=16: "-abcDEF0123456789_xyz")
    registry = HandoffRegistry()
    h, _created, _gen = registry.start("s1", "name", "reason", timeout_s=60)
    assert not h.id.startswith("-"), h.id
    assert h.id[0].isalnum()


def test_handoff_ids_are_unique_and_url_safe():
    registry = HandoffRegistry()
    ids = set()
    for i in range(200):
        h, _c, _g = registry.start(f"s{i}", "n", "r", timeout_s=60)
        assert h.id[0].isalnum() and all(c.isalnum() or c in "-_" for c in h.id)
        ids.add(h.id)
    assert len(ids) == 200
