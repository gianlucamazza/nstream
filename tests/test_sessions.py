"""Session-keyed playback commands: one core for cast and local, bound to the session."""

from __future__ import annotations

import json

import pytest

from nstream import headless, sessions
from nstream.cli_args import build_parser
from nstream.config import Config, PlayOpts

CFG = Config(torrentio_base="unused")
OPTS = PlayOpts(True, False, None, None, False, False)
LOCAL = {"session_id": "loc1", "title": "Film", "pid": 4242, "socket": "/run/x/mpv.sock"}
CAST = {"session_id": "cast1", "title": "Film", "device": "192.0.2.1"}


@pytest.fixture
def mpv(monkeypatch):
    """A local mpv session answering IPC commands from a property table."""
    props = {"time-pos": 100.0, "duration": 1000.0, "pause": False, "volume": 55.0, "mute": False}
    sent: list[list] = []

    def command(record, args, **_):
        assert record["session_id"] == "loc1"
        sent.append(args)
        if args[0] == "get_property":
            return props.get(args[1])
        if args[0] == "set_property":
            props[args[1]] = args[2]
        if args[:1] == ["seek"] and args[2].startswith("relative"):
            props["time-pos"] += args[1]
        if args[:2] == ["add", "sub-delay"]:
            props["sub-delay"] = props.get("sub-delay", 0.0) + args[2]
        return None

    monkeypatch.setattr(sessions.playback_session, "local_info", lambda: dict(LOCAL))
    monkeypatch.setattr(sessions.local_control, "command", command)
    monkeypatch.setattr(sessions.state, "active_cast_info", lambda: None)
    monkeypatch.setattr(sessions.state, "cast_session_info", lambda: None)
    return props, sent


def _json(capsys, argv):
    rc = headless.run(CFG, build_parser().parse_args(["--json", *argv]), OPTS)
    return rc, json.loads(capsys.readouterr().out)


def test_local_playback_is_controlled_from_json(mpv, capsys):
    """Gap 2 (ADR 0064): pause / seek / volume / status of an mpv another front-end
    started, addressed with `--local` or by its session id."""
    props, sent = mpv
    rc, out = _json(capsys, ["--local", "--pause"])
    assert rc == 0 and out["action"] == "pause" and out["target"] == "local"
    assert out["session_id"] == "loc1" and props["pause"] is True
    rc, out = _json(capsys, ["--session-id", "loc1", "--seek", "250"])
    assert rc == 0 and ["seek", 250.0, "absolute+exact"] in sent
    rc, out = _json(capsys, ["--local", "--volume", "30"])
    assert rc == 0 and props["volume"] == 30 and out["volume_percent"] == 30
    rc, out = _json(capsys, ["--local", "--status"])
    assert rc == 0 and out["player_state"] == "PAUSED" and out["position"] == 100.0
    assert out["volume_percent"] == 30 and out["title"] == "Film"
    rc, out = _json(capsys, ["--local", "--sub-shift", "0.5"])
    assert rc == 0 and out["shift"] == 0.5


def test_relative_seek_is_resolved_by_the_session(mpv, capsys, monkeypatch):
    """`--seek-by` moves from where the player IS: a client adding to a `--status` it read
    earlier raced every other command."""
    props, _ = mpv
    rc, out = _json(capsys, ["--local", "--seek-by", "-30"])
    assert rc == 0 and out["seek"] == 70.0 and ["seek", 70.0, "absolute+exact"] in mpv[1]
    rc, out = _json(capsys, ["--local", "--seek-by", "5000"])
    assert out["seek"] == 995.0  # never onto the very end: that would finish the film
    cast = sessions.Session("cast", "", "192.0.2.1")
    monkeypatch.setattr(
        sessions.caster, "status", lambda dev: {"position": 590.0, "duration": 600.0}
    )
    monkeypatch.setattr(sessions.remux, "live_seek", lambda dev, target: None)
    monkeypatch.setattr(sessions.bridge, "bridge_available", lambda: True)
    seen: list[float] = []
    monkeypatch.setattr(
        sessions.bridge, "control", lambda dev, cmd, value=0.0: seen.append(value) or True
    )
    assert sessions.seek_by(cast, 30.0) == (True, 595.0)
    assert seen == [595.0]


def test_no_local_session_is_a_named_error(monkeypatch, capsys):
    monkeypatch.setattr(sessions.playback_session, "local_info", lambda: None)
    rc, out = _json(capsys, ["--local", "--pause"])
    assert rc == 1 and out["error"] == "no_local_session"


def test_command_on_a_replaced_session_is_refused(monkeypatch):
    """Gap 3: a command names its session. Another cast now playing on the same device
    must not receive it."""
    live = dict(CAST)
    monkeypatch.setattr(sessions.state, "active_cast_info", lambda: dict(live))
    session = sessions.find("cast1")
    live["session_id"] = "cast2"  # replaced by another front-end, same device
    monkeypatch.setattr(sessions.caster, "stop", lambda dev: pytest.fail("stopped the new cast"))
    for act in (
        lambda: sessions.control(session, "pause"),
        lambda: sessions.set_volume(session, 10),
        lambda: sessions.stop(CFG, session),
    ):
        with pytest.raises(sessions.SessionError) as e:
            act()
        assert e.value.code == "session_changed"


def test_stop_retires_its_own_session_not_the_device(monkeypatch):
    """A stop clears the presence it resolved, by identity. A device-keyed clear could
    erase the cast that replaced it during the stop."""
    monkeypatch.setattr(sessions.state, "active_cast_info", lambda: dict(CAST))
    monkeypatch.setattr(sessions.caster, "status", lambda dev: {"position": 5, "duration": 9})
    monkeypatch.setattr(sessions.caster, "stop", lambda dev: True)
    monkeypatch.setattr(sessions.bridge, "bridge_available", lambda: False)
    monkeypatch.setattr(sessions.remux, "stop", lambda dev: False)
    monkeypatch.setattr(sessions.state, "update_from_receiver", lambda *a, **k: None)
    cleared: list[dict] = []
    monkeypatch.setattr(sessions.state, "clear_active_cast", lambda **k: cleared.append(k))
    assert sessions.stop(CFG, sessions.on_device("192.0.2.1")) is True
    assert cleared == [{"session_id": "cast1"}]
    # A receiver addressed by device with nothing published: nothing of ours to retire.
    monkeypatch.setattr(sessions.state, "active_cast_info", lambda: None)
    monkeypatch.setattr(sessions.state, "cast_session_info", lambda: None)
    assert sessions.stop(CFG, sessions.on_device("192.0.2.9")) is True
    assert cleared == [{"session_id": "cast1"}]
