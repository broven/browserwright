"""Secretary catalog and one-tap fills; plaintext has a memory-only channel.

No diagnostic from the secretary child is ever logged or exposed. The Unix
socket address/token travel on stdin, keeping the approved command argv stable.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from browserwright.memory.global_mem import home_dir

from ..service_common import resolve_secretary_bin

logger = logging.getLogger(__name__)
VALUE_ENV = "BROWSERWRIGHT_VAULT_VALUE"
FILL_TIMEOUT_S = 120.0
MAX_VALUE_BYTES = 1024 * 1024
MISSING_MESSAGE = "secretary (approved-secret) isn't installed or configured on this machine"
PENDING_MESSAGE = "Approve the latest card in Telegram and choose a time window (not 'once'), then tap Retry."
PASSWORD_FIELD = "password"
PLAINTEXT_CONFIRM_MESSAGE = (
    "This field will show the password in plain text. Fill anyway?"
)


def domain_keywords(url: str) -> str:
    """Search hints, not site matching or an authorization boundary.

    Common two-label country suffixes are stripped too; local/IP hosts remain
    useful without requiring a network/public-suffix dependency.
    """
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    host = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = [label for label in host.split(".") if label != "www"]
    if len(labels) < 2:
        return host
    if labels[-1] == "localhost":
        return labels[-2]
    suffix_size = 2 if len(labels[-1]) == 2 and labels[-2] in ("co", "com", "org", "net", "gov", "ac") else 1
    return labels[-suffix_size-1] if len(labels) > suffix_size else labels[0]


def fill_reason(item: str, field: str, domain: str) -> str:
    return f"browserwright handoff: fill {item}.{field} into {domain}"


def exit_status(code: int, field: str) -> dict:
    if code == 75:
        return {"state": "pending-approval", "message": PENDING_MESSAGE}
    if code == 0:
        return {"state": "filled", "message": f"Filled {field}"}
    return {"state": "error", "message": f"secretary exited with code {code}"}


class VaultError(Exception):
    """Only fixed, non-sensitive UI diagnostics cross this boundary."""


class ValueReceiver:
    """One authenticated connection in a private throwaway runtime directory."""

    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(32)
        self.directory: Path | None = None
        self.path: Path | None = None
        self.server: asyncio.Server | None = None
        self.value: asyncio.Future[bytearray] = asyncio.get_running_loop().create_future()
        self._claimed = False
        self._closed = False
        self._connections: set[asyncio.Task] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    async def __aenter__(self):
        root = Path(os.environ.get("XDG_RUNTIME_DIR") or home_dir())
        root.mkdir(parents=True, exist_ok=True)
        self.directory = Path(tempfile.mkdtemp(prefix="bw-vault-", dir=root))
        self.directory.chmod(0o700)
        self.path = self.directory / "value.sock"
        try:
            self.server = await asyncio.start_unix_server(self._accept, path=self.path, limit=256)
        except BaseException:
            shutil.rmtree(self.directory)
            raise
        return self

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Register synchronously, before any await: a deadline that fires in
        # this callback's first suspension must still see both the task and
        # the writer it owns.
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        self._writers.add(writer)
        if self._closed:
            # Accepted at/after the deadline: close before any read.
            writer.close()
            return
        buffer = bytearray()
        try:
            if self._claimed:
                return
            line = await asyncio.wait_for(reader.readline(), 2.0)
            if not hmac.compare_digest(line, (self.token + "\n").encode()) or self._claimed:
                return
            self._claimed = True
            assert self.server is not None
            self.server.close()
            while True:
                part = await reader.read(65536)
                if not part:
                    break
                buffer.extend(part)
                if len(buffer) > MAX_VALUE_BYTES:
                    raise VaultError("Vault value is too large")
            if not self.value.done():
                self.value.set_result(buffer)
                buffer = bytearray()  # ownership moves to the caller
        except (Exception, asyncio.CancelledError):
            if self._claimed and not self.value.done():
                self.value.set_result(bytearray())
        finally:
            buffer[:] = b"\0" * len(buffer)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            self._connections.discard(task)

    async def __aexit__(self, *_exc):
        # Deadline path, in this order: cancel connection tasks, close every
        # writer, close the listener, remove the directory. Never wait for the
        # peer: a client that holds the socket open must not extend the fill
        # deadline.
        self._closed = True
        for task in list(self._connections):
            task.cancel()
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        for writer in list(self._writers):
            writer.close()
        self._writers.clear()
        if self.server is not None:
            self.server.close()
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
        if self.value.done() and not self.value.cancelled():
            buffer = self.value.result()
            buffer[:] = b"\0" * len(buffer)
        else:
            self.value.cancel()


class VaultClient:
    def __init__(self, binary: str | None) -> None:
        self.binary = resolve_secretary_bin(binary)
        self.cwd = home_dir()  # stable grant repository, independent of daemon cwd

    async def _run(self, args: list[str], stdin: bytes | None = None) -> tuple[int, bytes]:
        if self.binary is None:
            raise VaultError(MISSING_MESSAGE)
        self.cwd.mkdir(parents=True, exist_ok=True)
        # A process group created by us is the only group we ever terminate.
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            self.binary, *args, cwd=self.cwd, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        ))
        proc = None
        try:
            # Retain ownership even if cancellation races process creation.
            proc = await asyncio.shield(launch)
            stdout, stderr = await proc.communicate(stdin)
            code = proc.returncode
            assert code is not None
            logger.debug("vault: secretary exit=%d", code)
            del stderr
            return code, stdout
        except OSError:
            raise VaultError(MISSING_MESSAGE) from None
        finally:
            if proc is None and not launch.cancelled():
                # Cancellation may land while process creation is in flight;
                # the process must still die with the handoff, so kill its
                # owned group as soon as the shield reports it.
                def _kill_late(t: asyncio.Task) -> None:
                    if not t.cancelled() and t.exception() is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(t.result().pid, signal.SIGKILL)

                launch.add_done_callback(_kill_late)
            if proc is not None:
                # Descendants can outlive the wrapper (including a child still
                # connected to our socket). Kill the whole owned group even if
                # its leader has exited, then reap the leader.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(asyncio.CancelledError):
                    await proc.wait()

    async def search(self, query: str) -> list[dict]:
        async with asyncio.timeout(15.0):
            code, stdout = await self._run(["list", "--json"])
        if code:
            raise VaultError(f"secretary exited with code {code}")
        try:
            raw_items = json.loads(stdout).get("items", [])
            items = []
            for item in raw_items:
                name, description, fields = item["name"], item.get("description", ""), item["fields"]
                if not isinstance(name, str) or not isinstance(description, str) or not isinstance(fields, list):
                    continue
                if query.casefold() in (name + " " + description).casefold():
                    items.append({"name": name, "description": description,
                                  "fields": [field for field in fields if isinstance(field, str)]})
            return items
        except (ValueError, TypeError, KeyError, AttributeError):
            raise VaultError("secretary returned an invalid catalog") from None

    async def fill(self, item: str, field: str, domain: str) -> tuple[int, bytearray]:
        async with asyncio.timeout(FILL_TIMEOUT_S), ValueReceiver() as receiver:
            assert receiver.path is not None
            code, stdout = await self._run([
                "exec", "--reason", fill_reason(item, field, domain), "--item", item,
                f"{field}={VALUE_ENV}", "--", sys.executable, "-I", "-m", "browserwright.daemon.vault_child",
            ], f"{receiver.path}\t{receiver.token}\n".encode())
            del stdout  # never parsed or logged
            if code:
                return code, bytearray()
            # Child closes the socket before exiting, so this should be ready;
            # the overall fill deadline also covers malformed/no-value children.
            value = await receiver.value
            result = bytearray(value)
            return code, result
