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

from . import __version__, log, session_proto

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

    def receive(self, timeout: float | None) -> dict | None:
        """The next message of any kind, or None when `timeout` passes without one."""
        return self._receive(timeout)

    def notify(self, op: str, **args) -> None:
        """Send `op` without waiting for a reply."""
        try:
            self._sock.sendall(session_proto.encode({"op": op, **args}))
        except (OSError, session_proto.ProtocolError):
            raise OwnerUnavailable("owner connection lost") from None

    def start(self, op: str, **args) -> int:
        """Send a request whose reply comes later; returns its id."""
        self._next_id += 1
        try:
            self._sock.sendall(session_proto.encode({"id": self._next_id, "op": op, **args}))
        except (OSError, session_proto.ProtocolError):
            raise OwnerUnavailable("owner connection lost") from None
        return self._next_id

    def request(self, op: str, *, timeout: float = _REQUEST_TIMEOUT_S, **args) -> dict:
        """Send `op` and return its reply. Events arriving meanwhile are kept for
        `events()`."""
        ident = self.start(op, **args)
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
            [
                "systemd-run", "--user", "--collect", "--quiet",
                # A unit name of its own per owner: helpers a previous owner left running
                # keep ITS unit loaded, and systemd refuses to start that name again.
                f"--unit={_UNIT}-{os.getpid()}-{int(time.time())}",
                # Only the owner itself is stopped with the unit: the media helpers it
                # starts (mpv, the detached `serve`, TorrServer) must outlive it.
                "--property=KillMode=process",
                # The owner starts players for this desktop session: give it this one's
                # environment (display, audio, PATH), not the bare user manager's.
                *(f"--setenv={name}" for name in os.environ if name.isidentifier()),
                "--", *argv,
            ],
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


def _current(client: Client) -> bool:
    """Whether the owner runs this release. One left running across an upgrade is asked to
    retire: it finishes its jobs and exits, and the next connection starts current code."""
    if client.info.get("release") == __version__:
        return True
    with contextlib.suppress(OwnerUnavailable):
        client.request("retire")
    return False


def run_job(
    job: dict,
    *,
    on_json,
    on_text,
    on_panel=None,
    answer=None,
    timeout: float = _START_TIMEOUT_S,
) -> int:
    """Run `job` (`jobs.describe`) in the owner and relay its output: `on_json(obj)`,
    `on_text(line)`, `on_panel(event)`; `answer(prompt) -> value` serves its prompts.
    Returns the job's exit code. Ctrl-C cancels the job and still waits for its result."""
    deadline = time.monotonic() + timeout
    client: Client | None = None
    while True:
        # An owner of another release retires (it finishes its jobs first) and one on its
        # way out drops the connection: until a job has started, trying again is safe.
        try:
            client = connect(timeout=timeout)
            if not _current(client):
                raise OwnerUnavailable("owner of another release is retiring")
            ident = client.start("run", job=job)
            first = client.receive(_REQUEST_TIMEOUT_S)
            if first is None:
                raise OwnerUnavailable("owner did not answer")
            if first.get("id") == ident and first.get("error") == "owner_retiring":
                raise OwnerUnavailable("owner is retiring")
            break  # accepted (`started`) or refused for good: either way, never resent
        except OwnerUnavailable:
            if client is not None:
                client.close()
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
    with client:
        cancelled = False
        pending: list[dict] = [first]
        while True:
            try:
                message = pending.pop(0) if pending else client.receive(None)
            except KeyboardInterrupt:
                if cancelled:
                    raise
                cancelled = True
                client.notify("cancel", job=ident)
                continue
            if message is None:
                continue
            if "event" not in message:
                if message.get("id") != ident:
                    continue
                if not message.get("ok"):
                    raise OwnerUnavailable(str(message.get("error") or "job refused"))
                return int(message.get("exit", 1))
            if message.get("job") != ident:
                continue
            kind = message["event"]
            if kind == "json":
                on_json(message.get("object"))
            elif kind == "text":
                on_text(str(message.get("line") or ""))
            elif kind == "panel" and on_panel is not None:
                on_panel(message.get("panel"))
            elif kind == "prompt":
                value = answer(message.get("ask") or {}) if answer is not None else None
                client.notify("answer", job=ident, prompt=message.get("prompt"), value=value)


def peek() -> dict | None:
    """The running owner's greeting plus its session snapshot, or None when none runs.
    Never starts an owner."""
    try:
        with connect(spawn=False) as client:
            return {**client.info, **client.request("snapshot")}
    except (OwnerUnavailable, OwnerIncompatible):
        return None
