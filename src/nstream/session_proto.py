"""Wire format of the session owner's control socket (ADR 0064).

Private to nstream: the public contract is `nstream --json`. Newline-delimited JSON
objects over a Unix socket in a 0700 directory. A client opens with `hello`; a request
carries an `id` the reply echoes; an owner-initiated message carries `event` instead.
Frames are bounded so a broken or hostile peer cannot grow a buffer without limit.

Bottom tier: stdlib and `util` only.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import util

# (major, minor). A different major cannot talk; minors are additive.
VERSION = (1, 0)
MAX_FRAME = 64 * 1024


class ProtocolError(Exception):
    """The peer sent something that is not a bounded JSON object per line."""


def control_dir() -> Path:
    return util.runtime_dir() / "nstream"


def socket_path() -> Path:
    return control_dir() / "control.sock"


def lock_path() -> Path:
    return control_dir() / "control.lock"


def encode(message: dict) -> bytes:
    data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > MAX_FRAME:
        raise ProtocolError("frame too large")
    return data


def compatible(version: object) -> bool:
    """Whether a peer announcing `version` speaks this protocol (same major)."""
    return (
        isinstance(version, list | tuple)
        and len(version) == 2
        and all(isinstance(part, int) and not isinstance(part, bool) for part in version)
        and version[0] == VERSION[0]
    )


class Decoder:
    """Incremental line decoder. `feed` returns the complete messages in `data`."""

    def __init__(self) -> None:
        self._buffer = b""

    def feed(self, data: bytes) -> list[dict]:
        self._buffer += data
        messages: list[dict] = []
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if len(line) > MAX_FRAME:
                raise ProtocolError("frame too large")
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                raise ProtocolError("invalid json") from None
            if not isinstance(message, dict):
                raise ProtocolError("not an object")
            messages.append(message)
        if len(self._buffer) > MAX_FRAME:
            raise ProtocolError("frame too large")
        return messages
