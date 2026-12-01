"""Session-keyed playback commands, shared by every front-end (ADR 0064).

One implementation of stop / pause / resume / seek / volume / status / subtitle shift for
both kinds of session nstream runs: a cast on a receiver and a local mpv. The TUI
(`cast_control`), `--json` (`headless`) and the transfer transaction (`handoff`) call
these; none of them keeps its own copy. A command names the SESSION it acts on: a session
that was replaced since the caller looked refuses with `session_changed` instead of
reaching whatever now plays on the same device.

Sits below `cli` (never imports it) and below `desktop`/`headless`/`cast_control`.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field

from . import bridge, caster, local_control, remux, state, util
from .config import Config
from .state import playback_session


class SessionError(Exception):
    """A command could not be bound to its session. `code` is the public error."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Session:
    """What a command acts on. `session_id` is empty only for a receiver addressed by
    device with no published session (an explicit `--device` on a foreign cast)."""

    kind: str  # "cast" | "local"
    session_id: str
    device: str = ""
    title: str = ""
    record: dict = field(default_factory=dict, compare=False, repr=False)


def _cast_identity(raw: dict) -> str:
    """Public identity of a cast record. A legacy fire-and-return session has no id of
    its own: derive a stable one from what it records."""
    return str(
        raw.get("session_id")
        or hashlib.sha256(
            json.dumps([raw.get(k) for k in ("device", "title", "video_id", "ts")]).encode()
        ).hexdigest()
    )


def current_cast() -> Session | None:
    raw = state.active_cast_info() or state.cast_session_info()
    if not raw:
        return None
    return Session(
        "cast", _cast_identity(raw), str(raw.get("device") or ""), str(raw.get("title") or ""), raw
    )


def current_local() -> Session | None:
    raw = playback_session.local_info()
    if not raw:
        return None
    return Session("local", str(raw["session_id"]), "", str(raw.get("title") or ""), raw)


def find(session_id: str) -> Session:
    """The live session with this identity, cast or local."""
    for session in (current_cast(), current_local()):
        if session is not None and session.session_id == session_id:
            return session
    raise SessionError("session_changed")


def on_device(device: str) -> Session:
    """The published cast on `device`, or the bare receiver when none is published."""
    session = current_cast()
    if session is not None and session.device == device:
        return session
    return Session("cast", "", device)


def check(session: Session) -> None:
    """Refuse when the session was replaced or ended since it was resolved."""
    if not session.session_id:
        return
    live = current_cast() if session.kind == "cast" else current_local()
    if live is None or live.session_id != session.session_id:
        raise SessionError("session_changed")


def _local(session: Session, args: list):
    try:
        return local_control.command(session.record, args)
    except local_control.LocalUnavailable as e:
        raise SessionError(
            "session_changed" if str(e) == "session_changed" else "control_failed"
        ) from None


def control(session: Session, cmd: str, value: float = 0.0) -> bool:
    """`pause` / `play` / `seek` (absolute seconds). Cast: a long jump on a live cast is a
    re-LOAD at the target (ADR 0039); otherwise castbridge, then catt."""
    if cmd not in ("pause", "play", "seek"):
        raise ValueError(cmd)
    check(session)
    if session.kind == "local":
        args = (
            ["seek", value, "absolute+exact"]
            if cmd == "seek"
            else ["set_property", "pause", cmd == "pause"]
        )
        _local(session, args)
        return True
    dev = session.device
    reloaded = remux.live_seek(dev, value) if cmd == "seek" else None
    if reloaded is not None:
        return reloaded
    if bridge.bridge_available() and bridge.control(dev, cmd, value):
        return True
    catt_args = ["seek", str(int(value))] if cmd == "seek" else [cmd]
    res = util.run_cmd(["catt", "-d", dev, *catt_args], timeout=util.CATT_INFO_TIMEOUT)
    return bool(res and res.returncode == 0)


# A relative jump never lands on the very end: that would finish the media instead of
# leaving the viewer just before it.
_END_MARGIN_S = 5.0


def seek_by(session: Session, delta: float) -> tuple[bool, float]:
    """Relative seek, resolved where the position is known: (ok, target seconds). A
    client computing `status + delta` itself raced every other command on the session."""
    check(session)
    if session.kind == "local":
        pos = _local(session, ["get_property", "time-pos"])
        dur = _local(session, ["get_property", "duration"])
    else:
        st = caster.status(session.device)
        pos, dur = st.get("position"), st.get("duration")
    position = float(pos) if isinstance(pos, int | float) else 0.0
    duration = float(dur) if isinstance(dur, int | float) else 0.0
    target = max(0.0, position + delta)
    if duration > 0:
        target = min(target, max(0.0, duration - _END_MARGIN_S))
    return control(session, "seek", target), target


def set_volume(session: Session, percent: int) -> bool:
    """Volume 0–100: the receiver's Cast percent, or mpv's own volume."""
    check(session)
    percent = caster.clamp_volume_percent(percent)
    if session.kind == "local":
        _local(session, ["set_property", "volume", percent])
        return True
    return caster.set_volume(session.device, percent)


def status(cfg: Config, session: Session) -> dict:
    """The session's playback state. A cast also merges the receiver position into the
    fire-and-return history entry (no-op without one) and reports the live subtitle
    alignment."""
    check(session)
    if session.kind == "local":
        try:
            st = local_control.snapshot(session.record)
        except local_control.LocalUnavailable:
            raise SessionError("control_failed") from None
        volume = _local(session, ["get_property", "volume"])
        if isinstance(volume, int | float) and math.isfinite(volume):
            st["volume_percent"] = caster.clamp_volume_percent(volume)
            st["volume"] = st["volume_percent"] / 100.0
        st["muted"] = bool(_local(session, ["get_property", "mute"]))
        return {**st, "title": session.title}
    dev = session.device
    st = caster.status(dev)
    state.update_from_receiver(
        cfg, dev, st.get("position") or 0.0, st.get("duration") or 0.0, title=st.get("title")
    )
    align = remux.live_alignment(dev) or {}
    if "offset" in align:  # the live cast's subtitles were aligned to its audio
        st = {**st, "subtitles_match": "audio", "subtitles_offset": align["offset"]}
    elif align.get("reason"):
        st = {**st, "subtitles_alignment": align["reason"]}
    return st


def sub_shift(session: Session, delta: float) -> float | None:
    """Move the subtitles by `delta` seconds (+ = later); the new total, or None when the
    session cannot shift them (a cast that is not a live delivery)."""
    check(session)
    if session.kind == "local":
        _local(session, ["add", "sub-delay", delta])
        total = _local(session, ["get_property", "sub-delay"])
        return round(float(total), 3) if isinstance(total, int | float) else None
    return remux.live_sub_shift(session.device, delta)


def stop_local(record: dict) -> bool:
    """Quit an mpv nstream owns and retire its presence. False when it would not exit."""
    try:
        local_control.command(record, ["quit"])
    except local_control.LocalUnavailable:
        if util.pid_alive(record.get("pid")):
            return False
    deadline = time.monotonic() + 3
    while util.pid_alive(record.get("pid")) and time.monotonic() < deadline:
        time.sleep(0.05)
    if util.pid_alive(record.get("pid")):
        return False
    playback_session.clear_local(record["session_id"])
    return True


def stop(cfg: Config, session: Session, *, also_stopped: bool = False) -> bool:
    """Stop the session and reclaim what serves it. `also_stopped` = the caller already
    stopped something of the same cast (a mirror sender): it counts as a stop."""
    check(session)
    if session.kind == "local":
        return stop_local(session.record)
    dev = session.device
    # Read the receiver position BEFORE stopping: it is the resume point of a
    # fire-and-return cast, merged into history below.
    st = caster.status(dev)
    # Status can block while another process replaces playback: recheck before STOP.
    check(session)
    ok = caster.stop(dev)
    # A castbridge cast lives in the daemon (not in catt), so stop that session too.
    if bridge.bridge_available():
        ok = bridge.stop(dev) or ok
    # A detached Tier-2 server and its temp file: reclaiming them is a real stop even
    # when the TV is already unreachable.
    ok = remux.stop(dev) or ok
    ok = ok or also_stopped
    if ok and session.record.get("session_id"):
        state.clear_active_cast(session_id=session.record["session_id"])
    state.update_from_receiver(
        cfg, dev, st.get("position") or 0.0, st.get("duration") or 0.0,
        title=st.get("title"), clear=True,
    )  # fmt: skip
    return ok
