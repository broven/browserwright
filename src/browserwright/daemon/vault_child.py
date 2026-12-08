"""Constant-argv secretary child: stdin rendezvous, socket-only value output."""
from __future__ import annotations

import os
import socket
import sys


def main() -> int:
    value = os.environ.pop("BROWSERWRIGHT_VAULT_VALUE", None)
    if value is None:
        return 1
    try:
        line = sys.stdin.buffer.readline(4096)
        if not line.endswith(b"\n"):
            return 1
        path, token = line[:-1].decode().split("\t", 1)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5.0)
            client.connect(path)
            client.sendall(token.encode() + b"\n")
            client.sendall(value.encode())
        return 0
    except Exception:  # noqa: BLE001 - never print an exception or the value
        return 1
    finally:
        value = ""
        del value


if __name__ == "__main__":
    sys.exit(main())
