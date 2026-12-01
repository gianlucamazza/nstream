"""Client side of the session owner's control socket (ADR 0064).

`connect()` reaches the owner, starting it when none runs. There is no in-process
fallback: when the owner cannot be reached the caller gets `OwnerUnavailable`.

Foundation tier: `session_proto`, `util`, `log` and stdlib.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator

from . import log, session_proto

_log = log.get_logger("session_client")

_START_TIMEOUT_S = 5.0
_REQUEST_TIMEOUT_S = 5.0
_UNIT = "nstream-sessiond"


class OwnerUnavailable(Exception):
    """The owner could not be reached or stopped answering."""


class OwnerIncompatible(Exception):
    """An owner of another protocol major is running (it restarts when idle)."""


class Client:
    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._decoder = session_proto.Decoder()
        self._pending: list[dict] = []
        self._next_id = 0
        self.info: dict = {}

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _receive(self, timeout: float | None) -> dict | None:
        """The next message, or None when `timeout` passes without one."""
        if self._pending:
            return self._pending.pop(0)
        self._sock.settimeout(timeout)
        while True:
            try:
                data = self._sock.recv(65536)
            except TimeoutError:
                return None
            except OSError:
                raise OwnerUnavailable("owner connection lost") from None
            if not data:
                raise OwnerUnavailable("owner closed the connection")
            try:
                self._pending.extend(self._decoder.feed(data))
            except session_proto.ProtocolError:
                raise OwnerUnavailable("owner sent an invalid frame") from None
            if self._pending:
                return self._pending.pop(0)

    def request(self, op: str, *, timeout: float = _REQUEST_TIMEOUT_S, **args) -> dict:
        """Send `op` and return its reply. Events arriving meanwhile are kept for
        `events()`."""
        self._next_id += 1
        ident = self._next_id
        try:
            self._sock.sendall(session_proto.encode({"id": ident, "op": op, **args}))
        except OSError:
            raise OwnerUnavailable("owner connection lost") from None
        deadline = time.monotonic() + timeout
        held: list[dict] = []
        try:
            while True:
                message = self._receive(max(0.0, deadline - time.monotonic()))
                if message is None:
                    raise OwnerUnavailable("owner did not answer")
                if "event" not in message and message.get("id") == ident:
                    return message
                held.append(message)
        finally:
            self._pending = held + self._pending

    def events(self, timeout: float | None = None) -> Iterator[dict]:
        """Owner-initiated messages, until `timeout` passes without one."""
        while True:
            message = self._receive(timeout)
            if message is None:
                return
            if "event" in message:
                yield message


def _open() -> socket.socket | None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(1.0)
        sock.connect(str(session_proto.socket_path()))
        return sock
    except OSError:
        sock.close()
        return None


def _spawn() -> None:
    """Start the owner outside the caller's lifecycle domain: a transient user unit on
    systemd hosts (a plain child dies with the terminal's scope), else a detached child."""
    argv = [sys.executable, "-m", "nstream.sessiond"]
    try:
        rc = subprocess.run(
            ["systemd-run", "--user", "--collect", "--quiet", f"--unit={_UNIT}", "--", *argv],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10,
        ).returncode  # fmt: skip
        if rc == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )  # fmt: skip


def _ensure_owner(timeout: float) -> socket.socket | None:
    sock = _open()
    if sock is not None:
        return sock
    try:
        os.makedirs(session_proto.control_dir(), mode=0o700, exist_ok=True)
        lock = os.open(session_proto.lock_path(), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sock = _open()  # another client may have started it while we waited
        if sock is not None:
            return sock
        try:
            _spawn()
        except (OSError, subprocess.SubprocessError) as e:
            _log.warning("impossibile avviare nstream.sessiond: %s", type(e).__name__)
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock = _open()
            if sock is not None:
                return sock
            time.sleep(0.05)
        return None
    finally:
        os.close(lock)


def connect(*, spawn: bool = True, timeout: float = _START_TIMEOUT_S) -> Client:
    """A greeted connection to the owner. `spawn=False` never starts one (diagnostics)."""
    sock = _ensure_owner(timeout) if spawn else _open()
    if sock is None:
        raise OwnerUnavailable("session owner not running")
    client = Client(sock)
    try:
        hello = client.request("hello", version=list(session_proto.VERSION))
    except OwnerUnavailable:
        client.close()
        raise
    if not hello.get("ok"):
        client.close()
        raise OwnerIncompatible(str(hello.get("error") or "owner_incompatible"))
    client.info = hello
    return client


def peek() -> dict | None:
    """The running owner's greeting plus its session snapshot, or None when none runs.
    Never starts an owner."""
    try:
        with connect(spawn=False) as client:
            return {**client.info, **client.request("snapshot")}
    except (OwnerUnavailable, OwnerIncompatible):
        return None
