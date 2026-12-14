"""Integration tests for Issue #162: multi-daemon safe orphan Chrome sweep,
profile-dir collision fallback, and skipping redundant ``resolve()`` on launch.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from browserwright.daemon.config import Config
from browserwright.daemon.server import listener as listener_mod
from browserwright.daemon.server.upstream import (
    OWNED_PROFILE_PREFIX,
    CdpUpstream,
    acquire_profile_owner_lock,
    profile_owner_lock_path,
    release_profile_owner_lock,
    try_claim_orphan_profile_lock,
)


def _spawn_lock_holder(profile_dir: Path) -> subprocess.Popen:
    """Spawn a real child Python process holding the profile owner flock."""
    code = (
        "import sys, time; "
        "from browserwright.daemon.server.upstream import acquire_profile_owner_lock; "
        f"fd = acquire_profile_owner_lock({str(profile_dir)!r}, session_id='1'); "
        "assert fd is not None, 'failed to acquire lock'; "
        "print('LOCKED', flush=True); "
        "time.sleep(60)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline().strip()
    assert line == "LOCKED", f"lock holder failed: {proc.stderr.read()}"
    return proc


def _spawn_dummy_chrome() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_orphan_sweep_spares_live_daemon_profile_and_reaps_after_sigkill(
    tmp_path, monkeypatch
):
    cache_root = tmp_path / "shared-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_root))
    profile_dir = cache_root / "browserwright-daemon" / "profiles" / f"{OWNED_PROFILE_PREFIX}1"
    profile_dir.mkdir(parents=True, exist_ok=True)

    holder = _spawn_lock_holder(profile_dir)
    fake_chrome = _spawn_dummy_chrome()
    try:
        (profile_dir / "SingletonLock").symlink_to(f"host-{fake_chrome.pid}")

        # While another daemon holds the owner lock, orphan sweep must NOT
        # SIGTERM its Chrome or remove its profile dir.
        listener_mod._cleanup_orphan_cdp_chrome()
        time.sleep(0.05)
        assert fake_chrome.poll() is None, "sweep killed another live daemon's Chrome"
        assert profile_dir.is_dir(), "sweep deleted another live daemon's profile dir"
        assert profile_owner_lock_path(profile_dir).is_file()

        # Simulate daemon crash (SIGKILL): kernel releases the flock atomically,
        # while the orphan Chrome remains running.
        holder.kill()
        holder.wait(timeout=5)
        assert fake_chrome.poll() is None

        # A newly starting daemon now proves nobody owns the profile and reaps
        # both the stray Chrome process and the stale profile directory.
        listener_mod._cleanup_orphan_cdp_chrome()
        fake_chrome.wait(timeout=5)
        assert not _pid_alive(fake_chrome.pid)
        assert not profile_dir.exists()
        # The stable lock file lives outside the deleted profile dir so future
        # launchers and sweepers always share the same inode.
        assert profile_owner_lock_path(profile_dir).is_file()
    finally:
        for proc in (fake_chrome, holder):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_lock_inode_survives_sweep_interleaving_between_open_and_flock(
    tmp_path, monkeypatch
):
    """Regression (#162 review): if launcher opens the lock file before a
    concurrent sweeper rmtrees the profile dir, the launcher's subsequent flock
    still guards the exact same inode so a later sweeper cannot claim it.
    """
    cache_root = tmp_path / "shared-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_root))
    profile_dir = cache_root / "browserwright-daemon" / "profiles" / f"{OWNED_PROFILE_PREFIX}1"
    profile_dir.mkdir(parents=True, exist_ok=True)

    lock_path = profile_owner_lock_path(profile_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Launcher opens the lock path BEFORE sweeper runs.
    preopened_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    holder = None
    try:
        # Sweeper claims the profile, removes profile_dir, and releases lock.
        listener_mod._cleanup_orphan_cdp_chrome()
        assert not profile_dir.exists()

        # The pre-opened FD still refers to the live lock file's inode!
        assert os.fstat(preopened_fd).st_ino == os.stat(lock_path).st_ino

        # Now launcher acquires the lock in a child process and recreates the
        # profile dir (as Chrome does on launch).
        holder = _spawn_lock_holder(profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)

        # A subsequent sweeper MUST see the lock held on the same inode.
        claimed, fd = try_claim_orphan_profile_lock(profile_dir)
        assert claimed is False and fd is None
        assert acquire_profile_owner_lock(profile_dir, session_id="1") is None
    finally:
        release_profile_owner_lock(preopened_fd)
        if holder is not None and holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


@pytest.mark.asyncio
async def test_cdp_launch_falls_back_to_scoped_profile_when_base_locked_and_skips_redundant_resolve(
    tmp_path, monkeypatch
):
    cache_root = tmp_path / "shared-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_root))
    busy_dir = cache_root / "browserwright-daemon" / "profiles" / f"{OWNED_PROFILE_PREFIX}1"
    busy_dir.mkdir(parents=True, exist_ok=True)
    holder = _spawn_lock_holder(busy_dir)

    launched_profiles: list[str] = []
    resolve_calls = 0

    async def fake_launch_chrome(cfg, *, profile, persistent, port, timeout):
        launched_profiles.append(profile)
        return {
            "ws_url": f"ws://127.0.0.1:{port}/devtools/browser/fake-id",
            "extras": {"pid": 999999, "profile_path": str(cache_root / profile)},
        }

    async def unexpected_resolve(_cfg):
        nonlocal resolve_calls
        resolve_calls += 1
        raise AssertionError("resolve() should be skipped when launch_chrome returns ws_url")

    class _FakeWs:
        async def send(self, _data):
            pass

        async def close(self):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    async def fake_connect(ws_url, **_kwargs):
        assert ws_url.endswith("/devtools/browser/fake-id")
        return _FakeWs()

    async def _noop(*_args, **_kwargs):
        return None

    real_kill = os.kill

    def _safe_kill(pid, sig):
        if pid == 999999:
            return None
        return real_kill(pid, sig)

    monkeypatch.setattr("browserwright.daemon.launch_chrome.launch_chrome", fake_launch_chrome)
    monkeypatch.setattr("browserwright.daemon.resolver.resolve", unexpected_resolve)
    monkeypatch.setattr("browserwright.daemon.server.upstream.websockets.connect", fake_connect)
    monkeypatch.setattr("browserwright.daemon.server.upstream.keep_alive", _noop)
    monkeypatch.setattr("browserwright.daemon.server.upstream.os.kill", _safe_kill)

    cfg = Config(backend="cdp")
    cfg.backends.cdp.port = 0
    up = CdpUpstream(_noop, _noop, cfg=cfg, session_id="1", owns_browser=True)
    try:
        # Stub send_command so setDiscoverTargets doesn't wait on _FakeWs.
        monkeypatch.setattr(up, "send_command", _noop)
        await up.open()
        assert len(launched_profiles) == 1
        assert launched_profiles[0].startswith(f"{OWNED_PROFILE_PREFIX}1-")
        assert launched_profiles[0] != f"{OWNED_PROFILE_PREFIX}1"
        assert resolve_calls == 0
        await up.close()
        assert up._profile_lock_fd is None
    finally:
        holder.kill()
        holder.wait(timeout=5)
