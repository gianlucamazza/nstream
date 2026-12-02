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
    instance = sessiond.Owner(sock, idle_exit_s=3600, path=str(session_proto.socket_path()))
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
        instance = sessiond.Owner(sock, idle_exit_s=3600, path=str(session_proto.socket_path()))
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


# -- jobs ---------------------------------------------------------------------------


def _job(**args):
    from nstream import jobs
    from nstream.cli_args import build_parser
    from nstream.config import PlayOpts

    argv = ["--json"]
    for key, value in args.items():
        argv += [f"--{key.replace('_', '-')}"] + ([] if value is True else [str(value)])
    opts = PlayOpts(True, False, None, None, False, False, interactive=False)
    return jobs.describe(build_parser().parse_args(argv), opts)


def _relay(job, **kw):
    out = {"json": [], "text": [], "panel": []}
    code = session_client.run_job(
        job,
        on_json=out["json"].append,
        on_text=out["text"].append,
        on_panel=out["panel"].append,
        **kw,
    )
    return code, out


@pytest.fixture
def cfg_ok(monkeypatch):
    from nstream import jobs
    from nstream.config import Config

    monkeypatch.setattr(jobs, "load", lambda: Config(torrentio_base="unused"))


def test_a_json_command_runs_in_the_owner_and_prints_at_the_client(owner, cfg_ok, monkeypatch):
    """The whole point of the stage: same object, same stderr line, same exit code — but
    the command ran in the owner, not in the process that printed it."""
    from nstream import headless, sessions

    monkeypatch.setattr(
        sessions, "current_cast",
        lambda: sessions.Session("cast", "s1", "192.0.2.1", "Film", {"session_id": "s1"}),
    )  # fmt: skip

    def status(dev):
        import sys

        print("leggo lo stato", file=sys.stderr)
        return {
            "player_state": "PAUSED",
            "position": 7.0,
            "worker": threading.current_thread().name,
        }

    monkeypatch.setattr(sessions.caster, "status", status)
    monkeypatch.setattr(sessions.remux, "live_alignment", lambda dev: None)
    monkeypatch.setattr(sessions.state, "update_from_receiver", lambda *a, **k: None)
    job = _job(status=True, session_id="s1")
    code, out = _relay(job)
    assert code == 0 and out["text"] == ["leggo lo stato"]
    (obj,) = out["json"]
    assert obj["player_state"] == "PAUSED" and obj["device"] == "192.0.2.1"
    assert obj["worker"] == "nstream-job" and obj["notices"] == []
    assert headless is not None


def test_a_crashing_job_is_one_json_error_and_the_owner_survives(owner, cfg_ok, monkeypatch):
    from nstream import headless

    monkeypatch.setattr(headless, "run", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    code, out = _relay(_job(status=True))
    assert code == 1 and out["json"][0]["error"] == "internal"
    with session_client.connect(spawn=False) as client:
        assert client.request("ping")["ok"] is True


def test_a_job_prompt_is_answered_by_its_client(owner, cfg_ok, monkeypatch):
    from nstream import headless, jobs

    def run(cfg, args, opts):
        took = opts.confirm("procedo?", False)
        pick = opts.choose([("a", "A"), ("b", "B")], "> ")
        headless._emit_json({"ok": True, "took": took, "pick": pick})
        return 0

    monkeypatch.setattr(headless, "run", run)
    job = _job(status=True)
    job["opts"]["interactive"] = True
    asked = []

    def answer(prompt):
        asked.append(prompt["kind"])
        return True if prompt["kind"] == "confirm" else 1

    code, out = _relay(job, answer=answer)
    assert code == 0 and asked == ["confirm", "menu"]
    assert out["json"] == [{"ok": True, "took": True, "pick": "B"}]
    assert jobs is not None


def test_cancel_reaches_the_job_and_its_result_still_arrives(owner, cfg_ok, monkeypatch):
    from nstream import headless, util

    entered = threading.Event()

    def run(cfg, args, opts):
        entered.set()
        while True:
            util.check_cancelled()
            threading.Event().wait(0.02)

    monkeypatch.setattr(headless, "run", run)
    with session_client.connect(spawn=False) as client:
        ident = client.start("run", job=_job(status=True))
        assert entered.wait(2)
        client.notify("cancel", job=ident)
        seen = []
        while True:
            message = client.receive(3)
            assert message is not None
            seen.append(message)
            if message.get("id") == ident and "exit" in message:
                break
    assert seen[-1]["exit"] == 130
    assert any(m.get("event") == "json" and m["object"]["error"] == "cancelled" for m in seen)


def test_a_client_that_leaves_does_not_stop_its_job(owner, cfg_ok, monkeypatch):
    """A killed client must not take playback with it: the job runs on to its end."""
    from nstream import headless

    release, done = threading.Event(), threading.Event()

    def run(cfg, args, opts):
        release.wait(3)
        done.set()
        return 0

    monkeypatch.setattr(headless, "run", run)
    client = session_client.connect(spawn=False)
    client.start("run", job=_job(status=True))
    client.close()
    release.set()
    assert done.wait(3)


def test_a_malformed_job_is_refused(owner, cfg_ok):
    for bad in ({}, {"args": {}, "opts": {"confirm": "x"}}, {"args": {"a": {"b": 1}}, "opts": {}}):
        with session_client.connect(spawn=False) as client:
            reply = client.request("run", job=bad)
            assert reply["ok"] is False and reply["error"] == "usage"


def test_an_owner_of_another_release_retires_when_idle(tmp_path, monkeypatch, cfg_ok):
    """After an upgrade the old owner still runs old code: a newer client asks it to
    retire, it exits once nothing runs, and the client talks to a current one."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = str(session_proto.socket_path())
    started: list[sessiond.Owner] = []
    releases = iter(["0.0.1", sessiond.__version__])

    def spawn() -> None:
        sock = sessiond.listener()
        assert sock is not None
        instance = sessiond.Owner(sock, idle_exit_s=3600, release=next(releases), path=path)
        started.append(instance)
        threading.Thread(target=instance.serve_forever, args=(0.02,), daemon=True).start()

    monkeypatch.setattr(session_client, "_spawn", spawn)
    code, out = _relay(_job(history=True))
    assert len(started) == 2 and started[0]._stopping
    assert code == 0 and out["json"][0]["action"] == "history"
    started[1].stop()


def test_an_owner_on_its_way_out_leaves_its_successor_socket_alone(tmp_path, monkeypatch):
    """Found on a real run: the old owner's cleanup removed the socket file by NAME after
    a new owner had already bound it, leaving a live owner nobody could reach."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = str(session_proto.socket_path())
    old_sock = sessiond.listener()
    assert old_sock is not None
    old = sessiond.Owner(old_sock, idle_exit_s=3600, path=path)
    os.unlink(path)  # the name is taken over while the old owner is still alive
    new_sock = sessiond.listener()
    assert new_sock is not None
    new = sessiond.Owner(new_sock, idle_exit_s=3600, path=path)
    thread = threading.Thread(target=new.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    old.stop()
    old.serve_forever(0.01)  # runs its exit path
    with session_client.connect(spawn=False) as client:
        assert client.request("ping")["ok"] is True
    new.stop()
    thread.join(2)
    assert not os.path.exists(path)  # and each owner removes its own file


def test_a_long_silent_job_is_never_sent_twice(owner, cfg_ok, monkeypatch):
    """TV gate 2026-12-02: `--seek-by` on a live cast stayed silent past the client's
    answer timeout and was reported `owner_unavailable` (and could have run twice). The
    owner acknowledges a job before running it; after that the client only waits."""
    from nstream import headless

    monkeypatch.setattr(session_client, "_REQUEST_TIMEOUT_S", 0.2)
    runs = []

    def run(cfg, args, opts):
        runs.append(1)
        threading.Event().wait(0.8)  # silent for longer than the answer timeout
        headless._emit_json({"ok": True})
        return 0

    monkeypatch.setattr(headless, "run", run)
    code, out = _relay(_job(status=True))
    assert code == 0 and out["json"] == [{"ok": True}] and runs == [1]
