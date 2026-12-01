"""The session owner's control plane: socket, handshake, table, events, lifetime."""

from __future__ import annotations

import os
import socket
import threading

import pytest

from nstream import session_client, session_proto, sessiond


@pytest.fixture
def owner(tmp_path, monkeypatch):
    """A real owner on a real Unix socket in an isolated runtime dir, served on a thread."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("LISTEN_FDS", raising=False)
    sock = sessiond.listener()
    assert sock is not None
    instance = sessiond.Owner(sock, idle_exit_s=3600)
    thread = threading.Thread(target=instance.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield instance
    instance.stop()
    thread.join(2)
    sock.close()


def test_socket_is_private_to_the_user(owner):
    path = session_proto.socket_path()
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700


def test_hello_then_snapshot(owner):
    with session_client.connect(spawn=False) as client:
        assert client.info["version"] == list(session_proto.VERSION)
        assert "subscribe" in client.info["capabilities"] and client.info["pid"] == os.getpid()
        assert client.request("snapshot") == {"id": 2, "ok": True, "revision": 0, "sessions": []}
        assert client.request("nope")["error"] == "unknown_op"


def test_another_protocol_major_is_refused(owner):
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw.connect(str(session_proto.socket_path()))
    raw.sendall(session_proto.encode({"id": 1, "op": "hello", "version": [99, 0]}))
    reply = session_proto.Decoder().feed(raw.recv(4096))[0]
    assert reply == {"id": 1, "ok": False, "error": "owner_incompatible"}
    assert raw.recv(16) == b""  # and the connection is closed
    raw.close()


def test_commands_before_hello_are_refused(owner):
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw.connect(str(session_proto.socket_path()))
    raw.sendall(session_proto.encode({"id": 1, "op": "snapshot"}))
    assert session_proto.Decoder().feed(raw.recv(4096))[0]["error"] == "owner_incompatible"
    raw.close()


def test_a_peer_of_another_user_is_dropped(owner, monkeypatch):
    monkeypatch.setattr(sessiond, "peer_uid", lambda sock: os.getuid() + 1)
    with pytest.raises(session_client.OwnerUnavailable):
        session_client.connect(spawn=False)


def test_oversized_and_invalid_frames_drop_the_client(owner):
    for junk in (b"x" * (session_proto.MAX_FRAME + 2), b"not json\n", b"[1,2]\n"):
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(2)
        raw.connect(str(session_proto.socket_path()))
        raw.sendall(junk)
        assert raw.recv(16) == b""
        raw.close()
    with session_client.connect(spawn=False) as client:  # the owner itself is unharmed
        assert client.request("ping")["ok"] is True


def test_subscribe_orders_the_snapshot_before_its_deltas(owner):
    """`subscribe` returns the table at a revision; every later change arrives as an
    event with a higher one — a client never has to guess what it missed."""
    record = {"session_id": "s1", "kind": "cast", "title": "Film", "device": "tv"}
    with session_client.connect(spawn=False) as client:
        assert client.request("subscribe")["revision"] == 0
        revision = owner.sessions.put(record)
        owner.publish("session_changed", revision, record)
        event = next(client.events(timeout=2))
        assert event["revision"] == 1 and event["session"]["session_id"] == "s1"
        assert client.request("snapshot")["sessions"] == [event["session"]]


def test_private_session_state_never_leaves_the_owner(owner):
    """A session record holds stream results with debrid urls and local socket paths.
    Only the public allowlist is ever put on the wire."""
    canary = "https://debrid.example/SECRET-TOKEN/file.mkv"
    record = {
        "session_id": "s1", "kind": "local", "title": "Film",
        "results": [{"url": canary}], "socket": "/run/user/1000/x/mpv.sock", "pid": 4242,
    }  # fmt: skip
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw.settimeout(2)
    raw.connect(str(session_proto.socket_path()))
    raw.sendall(session_proto.encode({"id": 1, "op": "hello", "version": [1, 0]}))
    raw.sendall(session_proto.encode({"id": 2, "op": "subscribe"}))
    seen = b""
    while seen.count(b"\n") < 2:
        seen += raw.recv(65536)
    owner.publish("session_changed", owner.sessions.put(record), record)
    while seen.count(b"\n") < 3:
        seen += raw.recv(65536)
    raw.sendall(session_proto.encode({"id": 3, "op": "snapshot"}))
    while seen.count(b"\n") < 4:
        seen += raw.recv(65536)
    raw.close()
    assert b"SECRET-TOKEN" not in seen and b"mpv.sock" not in seen and b"4242" not in seen
    assert b'"session_id":"s1"' in seen


def test_owner_exits_when_idle_but_not_with_a_session_or_a_client(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    clock = [0.0]
    sock = sessiond.listener()
    assert sock is not None
    instance = sessiond.Owner(sock, idle_exit_s=30, now=lambda: clock[0])
    instance.sessions.put({"session_id": "s1", "kind": "cast"})
    clock[0] = 1000.0
    instance.step(0)
    assert not instance._stopping  # a session keeps it alive with no client at all
    instance.sessions.remove("s1")
    instance.step(0)
    clock[0] = 1029.0
    instance.step(0)
    assert not instance._stopping
    clock[0] = 1031.0
    instance.step(0)
    assert instance._stopping
    sock.close()


def test_a_second_owner_does_not_take_over_a_live_socket(owner):
    assert sessiond.listener() is None
    with session_client.connect(spawn=False) as client:
        assert client.request("ping")["ok"] is True


def test_a_stale_socket_file_is_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = session_proto.socket_path()
    path.parent.mkdir(mode=0o700)
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(path))
    dead.close()  # the file stays, nobody listens
    sock = sessiond.listener()
    assert sock is not None
    sock.close()


def test_an_untrusted_control_directory_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    session_proto.control_dir().mkdir(mode=0o755)
    assert sessiond.listener() is None


def test_concurrent_clients_start_exactly_one_owner(tmp_path, monkeypatch):
    """The spawn race: every client finds no owner at once; the lock lets one start it."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    started: list[sessiond.Owner] = []
    threads: list[threading.Thread] = []

    def spawn() -> None:
        sock = sessiond.listener()
        assert sock is not None
        instance = sessiond.Owner(sock, idle_exit_s=3600)
        started.append(instance)
        thread = threading.Thread(target=instance.serve_forever, args=(0.02,), daemon=True)
        threads.append(thread)
        thread.start()

    monkeypatch.setattr(session_client, "_spawn", spawn)
    pids: list[int] = []

    def client() -> None:
        with session_client.connect() as c:
            pids.append(c.info["pid"])

    workers = [threading.Thread(target=client) for _ in range(8)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(10)
    assert len(pids) == 8 and len(started) == 1
    started[0].stop()
    threads[0].join(2)


def test_no_owner_and_no_spawn_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert session_client.peek() is None
    with pytest.raises(session_client.OwnerUnavailable):
        session_client.connect(spawn=False)
