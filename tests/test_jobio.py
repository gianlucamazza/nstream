"""A job's output is routable: same content, another destination."""

from __future__ import annotations

import contextvars
import json
import sys
import threading

from nstream import headless, jobio, log, sessions
from nstream.cli_args import build_parser
from nstream.config import Config, PlayOpts

CFG = Config(torrentio_base="unused")
OPTS = PlayOpts(True, False, None, None, False, False)


def _args(*argv):
    return build_parser().parse_args(["--json", *argv])


def _fake_cast(monkeypatch):
    monkeypatch.setattr(
        sessions, "current_cast",
        lambda: sessions.Session("cast", "s1", "192.0.2.1", "Film", {"session_id": "s1"}),
    )  # fmt: skip
    monkeypatch.setattr(
        sessions.caster, "status", lambda dev: {"player_state": "PAUSED", "position": 7.0}
    )
    monkeypatch.setattr(sessions.remux, "live_alignment", lambda dev: None)
    monkeypatch.setattr(sessions.state, "update_from_receiver", lambda *a, **k: None)


def test_unbound_output_is_unchanged(monkeypatch, capsys):
    _fake_cast(monkeypatch)
    assert headless.run(CFG, _args("--status", "--session-id", "s1"), OPTS) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["player_state"] == "PAUSED" and out["device"] == "192.0.2.1"


def test_a_bound_command_writes_to_its_sink_only(monkeypatch, capsys):
    """The same command, routed: identical object, nothing on the process's stdout."""
    _fake_cast(monkeypatch)
    assert headless.run(CFG, _args("--status", "--session-id", "s1"), OPTS) == 0
    direct = json.loads(capsys.readouterr().out)
    with jobio.capture() as job:
        assert headless.run(CFG, _args("--status", "--session-id", "s1"), OPTS) == 0
        print("riga per l'utente", file=sys.stderr)
        print("avanzamento 10%\ravanzamento 90%", file=sys.stderr)
    assert job.objects == [direct]
    assert job.lines == ["riga per l'utente", "avanzamento 90%"]
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert not isinstance(sys.stderr, jobio.ContextStderr)  # restored when no job is bound


def test_routed_json_is_still_scrubbed():
    token = "https://torrentio.strem.fun/realdebrid=SECRETKEY123/stream/x.json"
    with jobio.capture() as job:
        log.emit_json({"ok": True, "detail": token})
    assert "SECRETKEY123" not in json.dumps(job.objects)


def test_concurrent_jobs_do_not_mix(capsys):
    """Each job's lines reach its own sink, decided by the writer's context."""
    start = threading.Barrier(2)
    jobs: dict[str, jobio.Capture] = {}

    def run(name: str) -> None:
        with jobio.capture() as job:
            jobs[name] = job
            start.wait(2)
            for i in range(50):
                print(f"{name} {i}", file=sys.stderr)
                log.emit_json({"job": name, "i": i})

    threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    for name, job in jobs.items():
        assert job.lines == [f"{name} {i}" for i in range(50)]
        assert [o["job"] for o in job.objects] == [name] * 50
    assert capsys.readouterr().err == ""


def test_a_thread_keeps_the_route_only_with_a_copied_context(capsys):
    with jobio.capture() as job:
        ctx = contextvars.copy_context()
        t = threading.Thread(target=ctx.run, args=(lambda: print("dentro", file=sys.stderr),))
        t.start()
        t.join()
        u = threading.Thread(target=lambda: print("fuori", file=sys.stderr))
        u.start()
        u.join()
    assert job.lines == ["dentro"]
    assert "fuori" in capsys.readouterr().err
