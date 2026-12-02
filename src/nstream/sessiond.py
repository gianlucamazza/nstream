"""The per-user session owner process (ADR 0064): `python -m nstream.sessiond`.

One process per user owns the playback sessions; the TUI, `--json` and the desktop
observer are its clients. This module is the control plane: the socket, the handshake,
the session table with its revision, event fan-out and the process lifetime. Media bytes
stay with the detached `serve` of each delivery, and the Cast sender stays castbridge —
both must survive this process.

Never imports `cli`. Started on demand by `session_client.connect`; exits when it has no
sessions and no clients. A socket inherited as `LISTEN_FDS` (systemd socket activation)
is used instead of binding one.
"""

from __future__ import annotations

import contextlib
import os
import resource
import selectors
import socket
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable

from . import __version__, jobio, jobs, log, session_proto, util

_log = log.get_logger("sessiond")

IDLE_EXIT_S = 30.0
MAX_CLIENTS = 32
# A subscriber that does not take an event within this long is dropped: it resyncs from a
# fresh snapshot when it reconnects, and the owner never blocks on one client.
SEND_TIMEOUT_S = 0.5
CAPABILITIES = ("snapshot", "subscribe", "run")
# How long a job waits for its client to answer a prompt before backing out.
PROMPT_TIMEOUT_S = 600.0
# Session fields a client may see. A session record also holds process-private state
# (stream results with debrid urls, sockets, pids): only this allowlist leaves the owner.
PUBLIC_FIELDS = ("session_id", "kind", "title", "device", "type", "video_id", "state")


class Sessions:
    """The session table. Every change bumps `revision`, so a subscriber can order a
    snapshot against the deltas that follow it."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._table: dict[str, dict] = {}
        self.revision = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._table)

    def put(self, session: dict) -> int:
        with self._lock:
            self._table[str(session["session_id"])] = dict(session)
            self.revision += 1
            return self.revision

    def remove(self, session_id: str) -> int | None:
        with self._lock:
            if self._table.pop(session_id, None) is None:
                return None
            self.revision += 1
            return self.revision

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "revision": self.revision,
                "sessions": [public(session) for session in self._table.values()],
            }


def public(session: dict) -> dict:
    return {key: session[key] for key in PUBLIC_FIELDS if key in session}


class _Client:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.decoder = session_proto.Decoder()
        self.greeted = False
        self.subscribed = False
        # Job threads write to this client too: one writer at a time, and a failed write
        # only marks it — the selector thread, which owns the connection table, drops it.
        self.lock = threading.Lock()
        self.dead = False


class _Job(jobio.Sink):
    """One running job: its output goes to the client that asked for it, its prompts are
    answered by that client, and it backs out of a prompt when the client is gone."""

    def __init__(self, owner: Owner, client: _Client, ident: object, interactive: bool):
        self.owner = owner
        self.client = client
        self.ident = ident
        self.interactive = interactive
        self.cancelled = threading.Event()
        self._answers: dict[int, object] = {}
        self._answered = threading.Condition()
        self._prompts = 0

    def _event(self, kind: str, **fields) -> bool:
        return self.owner.send(self.client, {"event": kind, "job": self.ident, **fields})

    def json(self, obj: dict) -> None:
        self._event("json", object=obj)

    def text(self, line: str) -> None:
        self._event("text", line=line)

    def panel(self, event: dict) -> bool:
        return self.interactive and self._event("panel", panel=event)

    def ask(self, prompt: dict) -> object:
        with self._answered:
            self._prompts += 1
            number = self._prompts
        if not self._event("prompt", prompt=number, ask=prompt):
            return None
        deadline = time.monotonic() + PROMPT_TIMEOUT_S
        with self._answered:
            while number not in self._answers:
                if self.client.dead or self.cancelled.is_set() or time.monotonic() > deadline:
                    return None
                self._answered.wait(0.2)
            return self._answers.pop(number)

    def answer(self, number: object, value: object) -> None:
        with self._answered:
            if isinstance(number, int) and not isinstance(number, bool):
                self._answers[number] = value
                self._answered.notify_all()


def peer_uid(sock: socket.socket) -> int | None:
    try:
        _pid, uid, _gid = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        return uid
    except (OSError, AttributeError, struct.error):
        return None


class Owner:
    def __init__(
        self,
        listener: socket.socket,
        *,
        idle_exit_s: float = IDLE_EXIT_S,
        now: Callable[[], float] = time.monotonic,
        release: str = __version__,
        path: str | None = None,
    ):
        self.listener = listener
        self.release = release
        # The socket file this owner bound (None when inherited from systemd): identified
        # by inode, so an owner on its way out never removes the file of its successor.
        self._path = path
        self._inode = os.stat(path).st_ino if path else None
        self.sessions = Sessions()
        self.idle_exit_s = idle_exit_s
        self._now = now
        self._selector = selectors.DefaultSelector()
        self._clients: dict[socket.socket, _Client] = {}
        self._jobs: dict[tuple[int, object], _Job] = {}
        self._jobs_lock = threading.Lock()
        self._retiring = False
        self._idle_since = now()
        self._stopping = False
        listener.setblocking(False)
        self._selector.register(listener, selectors.EVENT_READ)

    # -- lifetime ---------------------------------------------------------------------

    def stop(self) -> None:
        self._stopping = True

    def serve_forever(self, poll_s: float = 0.5) -> None:
        try:
            while not self._stopping:
                self.step(poll_s)
        finally:
            # Leave in this order: take the name away while it is still provably ours,
            # then stop listening — a client that finds no socket starts a new owner.
            self._release_path()
            with contextlib.suppress(OSError):
                self.listener.close()
            for sock in list(self._clients):
                self._drop(sock)
            self._selector.close()

    def _release_path(self) -> None:
        if not self._path:
            return
        with contextlib.suppress(OSError):
            if os.stat(self._path).st_ino == self._inode:
                os.unlink(self._path)

    def step(self, timeout: float) -> None:
        for key, _ in self._selector.select(timeout):
            sock = key.fileobj
            if sock is self.listener:
                self._accept()
            elif isinstance(sock, socket.socket):
                self._read(sock)
        for client in [c for c in self._clients.values() if c.dead]:
            self._drop(client.sock)
        with self._jobs_lock:
            busy = bool(self._jobs)
        if self._clients or busy or len(self.sessions):
            self._idle_since = self._now()
            if self._retiring and not busy and not len(self.sessions):
                _log.info("sessiond: sostituito da una versione più recente → esco")
                self._stopping = True
        elif self._retiring or self._now() - self._idle_since >= self.idle_exit_s:
            _log.info("sessiond: nessuna sessione né client → esco")
            self._stopping = True

    # -- connections ------------------------------------------------------------------

    def _accept(self) -> None:
        try:
            sock, _ = self.listener.accept()
        except OSError:
            return
        # The 0600 socket in a 0700 directory already keeps other users out; the peer
        # credential is the check that does not depend on the filesystem being right.
        if peer_uid(sock) != os.getuid() or len(self._clients) >= MAX_CLIENTS:
            sock.close()
            return
        sock.settimeout(SEND_TIMEOUT_S)
        self._clients[sock] = _Client(sock)
        self._selector.register(sock, selectors.EVENT_READ)

    def _drop(self, sock: socket.socket) -> None:
        if self._clients.pop(sock, None) is None:
            return
        with contextlib.suppress(KeyError, ValueError):
            self._selector.unregister(sock)
        with contextlib.suppress(OSError):
            sock.close()

    def send(self, client: _Client, message: dict) -> bool:
        """Thread-safe write. A client that cannot take it is marked dead and dropped by
        the selector thread; the caller just learns it did not arrive."""
        if client.dead:
            return False
        try:
            data = session_proto.encode(message)
        except session_proto.ProtocolError:
            _log.warning("sessiond: messaggio troppo grande, non inviato")
            return False
        with client.lock:
            try:
                client.sock.sendall(data)
                return True
            except OSError:
                client.dead = True
                return False

    def _send(self, client: _Client, message: dict) -> bool:
        return self.send(client, message)

    def _read(self, sock: socket.socket) -> None:
        client = self._clients.get(sock)
        if client is None:
            return
        try:
            data = sock.recv(65536)
            messages = client.decoder.feed(data) if data else None
        except (OSError, session_proto.ProtocolError):
            messages = None
        if messages is None:
            self._drop(sock)
            return
        for message in messages:
            if sock not in self._clients:
                return
            self._handle(client, message)

    # -- protocol ---------------------------------------------------------------------

    def _handle(self, client: _Client, message: dict) -> None:
        op = message.get("op")
        reply: dict = {"id": message.get("id")}
        if not client.greeted:
            if op != "hello" or not session_proto.compatible(message.get("version")):
                self._send(client, {**reply, "ok": False, "error": "owner_incompatible"})
                self._drop(client.sock)
                return
            client.greeted = True
            self._send(
                client,
                {
                    **reply,
                    "ok": True,
                    "version": list(session_proto.VERSION),
                    "release": self.release,
                    "capabilities": list(CAPABILITIES),
                    "pid": os.getpid(),
                },
            )
            return
        if op == "ping":
            self._send(client, {**reply, "ok": True})
        elif op == "snapshot":
            self._send(client, {**reply, "ok": True, **self.sessions.snapshot()})
        elif op == "subscribe":
            # Subscribe before the snapshot is taken: on this single thread nothing can
            # change in between, so no delta is missed and none precedes the snapshot.
            client.subscribed = True
            self._send(client, {**reply, "ok": True, **self.sessions.snapshot()})
        elif op == "run":
            self._start_job(client, message)
        elif op == "answer":
            job = self._job_of(client, message.get("job"))
            if job is not None:
                job.answer(message.get("prompt"), message.get("value"))
        elif op == "cancel":
            job = self._job_of(client, message.get("job"))
            if job is not None:
                job.cancelled.set()
            self._send(client, {**reply, "ok": job is not None})
        elif op == "retire":
            # A client of a newer release found this owner: finish what runs, then go, so
            # the next client starts current code. Nothing is interrupted.
            self._retiring = True
            self._send(client, {**reply, "ok": True})
        else:
            self._send(client, {**reply, "ok": False, "error": "unknown_op"})

    # -- jobs -------------------------------------------------------------------------

    def _job_of(self, client: _Client, ident: object) -> _Job | None:
        with self._jobs_lock:
            return self._jobs.get((id(client), ident))

    def _start_job(self, client: _Client, message: dict) -> None:
        ident = message.get("id")
        payload = message.get("job")
        parsed = None if self._retiring else jobs.parse(payload)
        if parsed is None or not isinstance(payload, dict):
            error = "owner_retiring" if self._retiring else "usage"
            self._send(client, {"id": ident, "ok": False, "error": error})
            return
        job = _Job(self, client, ident, bool(parsed[1].get("interactive")))
        with self._jobs_lock:
            self._jobs[(id(client), ident)] = job
        # Acknowledge before running: from here the client must never send the job again,
        # however long it stays silent (a seek that reloads the playlist takes seconds).
        self._send(client, {"event": "started", "job": ident})
        util.context_thread(self._run_job, job, payload, name="nstream-job").start()

    def _run_job(self, job: _Job, payload: dict) -> None:
        code = 1
        try:
            with jobio.bind(job):
                code = jobs.run(payload, ask=job.ask, cancelled=job.cancelled.is_set)
        except BaseException:  # noqa: BLE001 — a job never takes the owner down
            _log.exception("sessiond: job terminato in modo anomalo")
        finally:
            with self._jobs_lock:
                self._jobs.pop((id(job.client), job.ident), None)
            self.send(job.client, {"id": job.ident, "ok": True, "exit": code})

    def publish(self, event: str, revision: int, session: dict | None = None) -> None:
        """Fan a session change out to the subscribers (public fields only)."""
        message: dict = {"event": event, "revision": revision}
        if session is not None:
            message["session"] = public(session)
        for client in list(self._clients.values()):
            if client.subscribed:
                self._send(client, message)


def _trusted_dir(path: str) -> bool:
    """Create the control directory 0700 and verify it is ours (not a symlink, our uid,
    no group/other access): the socket's protection is this directory."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.getuid()
        and not stat.S_IMODE(st.st_mode) & 0o077
    )


def listener() -> socket.socket | None:
    """The listening socket: inherited from systemd (`LISTEN_FDS`), else bound here. None
    when another owner already listens or the control directory cannot be trusted."""
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1":
        return socket.socket(fileno=3)
    path = str(session_proto.socket_path())
    if not _trusted_dir(os.path.dirname(path)):
        _log.warning("sessiond: directory di controllo non fidata (owner/permessi)")
        return None
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.5)
        probe.connect(path)
        return None  # a live owner: this process is not needed
    except OSError:
        pass
    finally:
        probe.close()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)  # a stale socket file from an owner that died
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)
    try:
        sock.bind(path)
    except OSError as e:  # e.g. a runtime dir too long for a Unix socket path
        _log.warning("sessiond: socket di controllo non creabile (%s)", type(e).__name__)
        sock.close()
        return None
    finally:
        os.umask(previous)
    sock.listen(MAX_CLIENTS)
    return sock


def main() -> int:
    log.setup_logging()
    # The owner will hold debrid urls in memory: never write them into a core file.
    with contextlib.suppress(OSError, ValueError):
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sock = listener()
    if sock is None:
        return 0 if session_proto.socket_path().exists() else 1
    inherited = os.environ.get("LISTEN_FDS") == "1"
    _log.info("sessiond %s avvio (pid=%d)", __version__, os.getpid())
    Owner(sock, path=None if inherited else str(session_proto.socket_path())).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
