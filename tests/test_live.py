"""Live HLS-TS producer (ADR 0039): argv, playlist timeline, disk policy, and its route."""

from __future__ import annotations

import json
import os
import signal
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, cast

import pytest

from nstream import live, serve, srt


def _playlist(d: Path, n: int, seg: float = 6.0) -> None:
    lines = ["#EXTM3U", "#EXT-X-PLAYLIST-TYPE:EVENT"]
    for i in range(n):
        lines += [f"#EXTINF:{seg:.6f},", f"index{i}.ts"]
        (d / f"index{i}.ts").write_bytes(b"\x47" * 188)
    (d / live.PLAYLIST).write_text("\n".join(lines) + "\n")


class _Proc:
    def __init__(self):
        self.signals: list[int] = []
        self.rc = None

    def poll(self):
        return self.rc

    def send_signal(self, sig):
        self.signals.append(sig)


def test_producer_cmd_is_token_free_stereo_hls_ts(tmp_path):
    cmd = live.producer_cmd("http://127.0.0.1:1/route", str(tmp_path), live.Job("http://x"))
    joined = " ".join(cmd)
    assert "http://x" not in joined  # the job url never reaches the argv
    assert cmd[cmd.index("-i") + 1] == "http://127.0.0.1:1/route"
    assert cmd[cmd.index("-c:v") : cmd.index("-c:v") + 2] == ["-c:v", "copy"]
    assert "-ac 2" in joined and "aac" in joined  # AAC 5.1 stalls this receiver in HLS
    assert "-hls_segment_type mpegts" in joined and "-hls_playlist_type event" in joined
    assert "temp_file" in joined  # never serve a half-written segment


def test_job_roundtrip():
    job = live.Job("http://x", "0:a:2", ("-c:a", "copy"), head_s=1036.0, max_bytes=123456)
    assert live.Job.from_dict(job.to_dict()) == job


def test_timeline_and_produced(tmp_path):
    _playlist(tmp_path, 3, seg=6.0)
    assert live.timeline(str(tmp_path)) == [(0, 0.0, 6.0), (1, 6.0, 6.0), (2, 12.0, 6.0)]
    assert live.produced_s(str(tmp_path)) == 18.0
    assert live.produced_s(str(tmp_path / "missing")) == 0.0


def test_event_retains_every_advertised_segment(tmp_path):
    _playlist(tmp_path, 103)
    p = live.Producer(str(tmp_path), cast(Any, _Proc()))
    p.on_request("index102.ts")  # beyond the old ten-minute retention window
    left = sorted(int(f.stem[5:]) for f in tmp_path.glob("index*.ts"))
    assert left == list(range(103))
    for index, _, _ in live.timeline(str(tmp_path)):
        assert (tmp_path / live.segment_name(0, index)).exists()
    p.on_request("index2.ts")  # a backward request never moves the head back
    assert p.newest_s == 612.0


def test_partial_output_does_not_mask_failed_producer(tmp_path):
    _playlist(tmp_path, 2)
    proc = _Proc()
    proc.rc = 1
    p = live.Producer(str(tmp_path), cast(Any, proc))
    assert p.failed()
    p.tick()
    assert live.producer_error(str(tmp_path)) == "live_source_failed"


def test_failed_health_write_is_best_effort_and_retried(tmp_path, monkeypatch):
    proc = _Proc()
    proc.rc = 1
    p = live.Producer(str(tmp_path), cast(Any, proc))
    write = live.util.atomic_write_bytes
    attempts = []

    def flaky(*a, **k):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("read-only")
        return write(*a, **k)

    monkeypatch.setattr(live.util, "atomic_write_bytes", flaky)
    p.tick()
    assert p.failed() and live.producer_error(str(tmp_path)) is None
    p.tick()
    assert live.producer_error(str(tmp_path)) == "live_source_failed"


def test_explicit_restart_clears_previous_generation_failure(tmp_path, monkeypatch):
    _playlist(tmp_path, 2)
    proc = _Proc()
    proc.rc = 1
    p = live.Producer(str(tmp_path), cast(Any, proc), job=live.Job("u"))
    p.tick()
    assert live.producer_error(str(tmp_path))
    monkeypatch.setattr(live, "_spawn", lambda *a: _Proc())
    monkeypatch.setattr(live, "_terminate", lambda proc: None)
    assert p.restart(600, 1)
    assert not p.error and not p.failed()
    assert live.producer_error(str(tmp_path), 1) is None
    assert json.loads((tmp_path / live.HEALTH_FILE).read_text())["gen"] == 1


def test_completed_and_incomplete_exit_are_distinct(tmp_path):
    _playlist(tmp_path, 2)
    proc = _Proc()
    proc.rc = 0
    p = live.Producer(str(tmp_path), cast(Any, proc))
    p.tick()
    assert live.producer_error(str(tmp_path)) == "live_source_incomplete"
    with (tmp_path / live.PLAYLIST).open("a") as f:
        f.write("#EXT-X-ENDLIST\n")
    p = live.Producer(str(tmp_path), cast(Any, proc))
    p.tick()
    data = json.loads((tmp_path / live.HEALTH_FILE).read_text())
    assert data["state"] == "completed" and not data["error"]


@pytest.mark.parametrize("low_disk", [True, False])
def test_disk_guard_stops_without_deleting_advertised_segments(tmp_path, monkeypatch, low_disk):
    _playlist(tmp_path, 2)
    (tmp_path / "index2.ts.tmp").write_bytes(b"x" * 1024)
    proc = _Proc()
    p = live.Producer(
        str(tmp_path), cast(Any, proc), job=live.Job("u", max_bytes=10_000 if low_disk else 1000)
    )
    monkeypatch.setattr(live.util, "free_gib", lambda _: 0.1 if low_disk else 10.0)
    stopped = []
    monkeypatch.setattr(live, "_terminate", lambda p: stopped.append(p))
    p.tick()
    assert stopped == [proc]
    assert p.failed()
    assert live.producer_error(str(tmp_path)) == (
        "live_disk_low" if low_disk else "live_buffer_limit"
    )
    assert (tmp_path / "index0.ts").exists()


def test_tick_pauses_far_ahead_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "AHEAD_MAX_S", 30.0)
    monkeypatch.setattr(live, "AHEAD_RESUME_S", 15.0)
    _playlist(tmp_path, 10)  # 60 s produced
    proc = _Proc()
    p = live.Producer(str(tmp_path), cast(Any, proc))
    p.tick()
    assert p.paused and proc.signals == [signal.SIGSTOP]
    p.on_request("index8.ts")  # head at 48 s → 12 s ahead
    p.tick()
    assert not p.paused and proc.signals[-1] == signal.SIGCONT


def test_resume_head_lets_the_producer_reach_it(tmp_path, monkeypatch):
    """A resume at 1036 s must not pause the producer at AHEAD_MAX before reaching it."""
    monkeypatch.setattr(live, "AHEAD_MAX_S", 30.0)
    _playlist(tmp_path, 10)
    proc = _Proc()
    p = live.Producer(str(tmp_path), cast(Any, proc), newest_s=1036.0)
    p.tick()
    assert proc.signals == []


@pytest.fixture
def hls_server(tmp_path):
    _playlist(tmp_path, 4)
    (tmp_path / "ffmpeg.log").write_text("diag")
    server, port, _t = serve.serve_file(None, "127.0.0.1", hls_dir=str(tmp_path))
    seen: list[int] = []

    class _P:
        def on_request(self, i):
            seen.append(i)

    server.producer = cast(Any, _P())
    base = f"http://127.0.0.1:{port}{serve.hls_url_path(server.token)}"
    yield base, seen
    server.shutdown()


def test_hls_route_serves_playlist_and_segments(hls_server):
    base, seen = hls_server
    with urllib.request.urlopen(base + live.PLAYLIST, timeout=5) as r:
        assert r.headers["Content-Type"] == "application/vnd.apple.mpegurl"
        assert r.headers["Cache-Control"] == "no-cache"
        assert b"index3.ts" in r.read()
    with urllib.request.urlopen(base + "index2.ts", timeout=5) as r:
        assert r.headers["Content-Type"] == "video/mp2t"
        r.read()
    assert (
        seen[-1] == "index2.ts"
    )  # the segment request reached the producer (it ignores the playlist)


def test_failed_live_producer_returns_503_not_an_endless_playlist(hls_server, tmp_path):
    base, _ = hls_server
    (tmp_path / live.HEALTH_FILE).write_text(
        json.dumps({"gen": 0, "state": "failed", "error": "live_source_failed"})
    )
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(base + live.PLAYLIST, timeout=5)
    assert e.value.code == 503
    with urllib.request.urlopen(base + "index0.ts", timeout=5) as r:
        assert r.read()  # published segments remain available even after producer failure
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(base + live.HEALTH_FILE, timeout=5)
    assert e.value.code == 404


@pytest.mark.parametrize("name", ["ffmpeg.log", "../index0.ts", "index0.ts.tmp", "x.m3u8"])
def test_hls_route_whitelists_names(hls_server, name):
    base, _ = hls_server
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(base + name, timeout=5)
    assert e.value.code == 404


def test_spawn_detached_passes_the_job_on_stdin(monkeypatch, tmp_path):
    seen = {}

    class _Pipe:
        def __init__(self):
            self.buf = ""

        def write(self, s):
            self.buf += s

        def close(self):
            seen["stdin"] = self.buf

    class _Popen:
        pid = 4242

        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.stdin = _Pipe()
            self.stdout = iter_lines(["PORT=45001\n", "TOKEN=tok\n"])

    class iter_lines:  # noqa: N801 — a readline-able stand-in for the child's stdout
        def __init__(self, lines):
            self.lines = lines

        def readline(self):
            return self.lines.pop(0)

    monkeypatch.setattr(serve.subprocess, "Popen", _Popen)
    out = serve.spawn_detached(
        "10.0.0.2", hls_dir=str(tmp_path), job=live.Job("http://debrid/realdebrid=SECRET/f")
    )
    assert out == (4242, 45001, "tok")
    assert "SECRET" not in " ".join(seen["cmd"]) and "--hls" in seen["cmd"]
    assert "SECRET" in seen["stdin"]


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg missing")
def test_real_producer_turns_ac3_mkv_into_aac_hls(tmp_path):
    """End to end with the real ffmpeg: an AC-3 MKV (the case the DMR plays mute) becomes
    MPEG-TS segments with AAC stereo audio and a growing EVENT playlist."""
    import subprocess
    import time

    src = tmp_path / "src.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "14",
         "-ac", "6", "-c:v", "libx264", "-g", "50", "-c:a", "ac3", str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "live"
    out.mkdir()
    p = live.Producer.start(live.Job(str(src)), str(out))
    assert p is not None
    deadline = time.monotonic() + 30
    while p.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)
    assert p.proc.returncode == 0, p.failure_reason()
    assert live.produced_s(str(out)) == pytest.approx(14.0, abs=1.0)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name,channels", "-of", "csv=p=0", str(out / "index0.ts")],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert probe.stdout.split()[0] == "aac,2"
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in (out / live.PLAYLIST).read_text()
    p.stop()
    assert not out.exists()


def test_producer_cmd_fast_resume_seeks_input_and_keeps_timestamps(tmp_path):
    cmd = live.producer_cmd("http://127.0.0.1:1/r", str(tmp_path), live.Job("u", ss_s=4520.0))
    assert cmd[cmd.index("-ss") + 1] == "4520.000" and cmd.index("-ss") < cmd.index("-i")
    assert "-noaccurate_seek" in cmd and "-copyts" in cmd
    plain = live.producer_cmd("http://127.0.0.1:1/r", str(tmp_path), live.Job("u"))
    assert "-ss" not in plain and "-copyts" not in plain


def test_restart_moves_to_a_new_generation(tmp_path, monkeypatch):
    """Seek anywhere: generation N+1 starts at the requested film time; the old
    generation stays while the receiver still plays it (removing it first sent the TV
    IDLE (ERROR)) and goes at the first request of the new one; stale requests are
    ignored."""
    _playlist(tmp_path, 3)
    spawned = []

    def fake_spawn(job, out_dir, gen):
        spawned.append((job.ss_s, gen))
        return _Proc()

    monkeypatch.setattr(live, "_spawn", fake_spawn)
    monkeypatch.setattr(live, "_terminate", lambda proc: None)
    p = live.Producer(str(tmp_path), cast(Any, _Proc()), job=live.Job("u"), newest_s=100.0)
    assert p.restart(4000.0, 1) is True
    assert spawned == [(4000.0, 1)] and p.gen == 1 and p.newest_s == 0.0
    assert (tmp_path / live.PLAYLIST).exists() and len(list(tmp_path.glob("index*.ts"))) == 3
    assert p.restart(10.0, 1) is False  # a stale/duplicate request never goes back
    p.on_request("index2.ts")  # the old generation: ignored, and still kept
    assert p.newest_s == 0.0 and len(list(tmp_path.glob("index*.ts"))) == 3
    (tmp_path / live.playlist_name(1)).write_text("#EXTM3U\n#EXTINF:6.0,\ng1_0.ts\n")
    (tmp_path / "g1_0.ts").write_bytes(b"x")
    p.on_request("g1_0.ts")  # the receiver moved on: the old generation goes
    assert not (tmp_path / live.PLAYLIST).exists() and not list(tmp_path.glob("index*.ts"))
    assert (tmp_path / "g1_0.ts").exists()


def test_generation_names():
    assert live.playlist_name(0) == "index.m3u8" and live.playlist_name(2) == "g2.m3u8"
    assert live.segment_id("g2_14.ts") == (2, 14) and live.segment_id("index3.ts") == (0, 3)
    assert live.segment_id("g2_14.ts.tmp") is None and not live.is_playlist_name("x.m3u8")


def test_serve_restart_request_reaches_the_producer(tmp_path):
    seen = []

    class _P:
        def request_restart(self, ss, gen):
            seen.append((ss, gen))

    (tmp_path / serve.RESTART_REQUEST).write_text('{"ss": 1200.5, "gen": 2}')
    serve._restart_from_request(cast(Any, _P()), str(tmp_path))
    (tmp_path / serve.RESTART_REQUEST).write_text("garbage")
    serve._restart_from_request(cast(Any, _P()), str(tmp_path))  # logged, not raised
    assert seen == [(1200.5, 2)]


def test_restart_runs_on_the_long_lived_pacing_thread(tmp_path, monkeypatch):
    """PR_SET_PDEATHSIG follows the spawning thread: the restart must run on the pacing
    thread (alive as long as the producer), never on the short signal-handler thread."""
    import threading
    import time

    _playlist(tmp_path, 3)
    threads = []
    monkeypatch.setattr(
        live, "_spawn", lambda job, out, gen: threads.append(threading.current_thread()) or _Proc()
    )
    monkeypatch.setattr(live, "_terminate", lambda proc: None)
    p = live.Producer(str(tmp_path), cast(Any, _Proc()), job=live.Job("u"))
    pacing = p.run_pacing(interval=0.05)
    p.request_restart(1800.0, 1)
    deadline = time.monotonic() + 2
    while not threads and time.monotonic() < deadline:
        time.sleep(0.02)
    p._stopped = True
    assert threads == [pacing] and p.gen == 1


def test_film_time_playlist_prepends_a_gap_up_to_the_base():
    """The TV showed 0:00 after every resume/seek (field 2026-10-02): the served playlist
    starts with an EXT-X-GAP covering 0..base, so its timeline is film time."""
    text = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXT-X-PLAYLIST-TYPE:EVENT\n"
        "#EXTINF:10.4,\ng2_0.ts\n#EXTINF:2.6,\ng2_1.ts\n"
    )
    out = live.film_time_playlist(text, 1795.606).splitlines()
    i = out.index("#EXT-X-GAP")
    assert out[i : i + 5] == [
        "#EXT-X-GAP",
        "#EXTINF:1795.606,",
        "gap.ts",
        "#EXT-X-DISCONTINUITY",
        "#EXTINF:10.4,",
    ]
    assert "#EXT-X-VERSION:8" in out and out.index("#EXT-X-PLAYLIST-TYPE:EVENT") < i
    assert live.film_time_playlist(text, 1.4) == text  # from the start: mux delay only


def test_served_live_playlist_is_film_time(hls_server, monkeypatch):
    base, _ = hls_server
    monkeypatch.setattr(serve, "_start_pts", lambda segment: 600.0)
    with urllib.request.urlopen(base + live.PLAYLIST, timeout=5) as r:
        body = r.read().decode()
    assert "#EXT-X-GAP" in body and "#EXTINF:600.000," in body


def test_subtitle_generation_names_and_whitelist():
    assert live.load_name(2, subs=True) == "s2master.m3u8"
    assert live.playlist_name(2, subs=True) == "s2v0.m3u8"
    assert live.segment_id("s2v0_14.ts") == (2, 14) and live.vtt_id("s2v014.vtt") == (2, 14)
    assert live.is_playlist_name("s2v0_vtt.m3u8") and live.is_master_name("s2master.m3u8")
    assert live.first_segment_name("s2v0_vtt.m3u8") == "s2v0_0.ts"
    assert live.first_segment_name("g3.m3u8") == "g3_0.ts"
    assert live.vtt_id("../s2v01.vtt") is None and not live.is_playlist_name("s2x.m3u8")


def test_producer_cmd_with_a_subtitle_rendition(tmp_path):
    job = live.Job("u", sub_map="0:s:1", sub_lang="ita")
    cmd = live.producer_cmd("http://127.0.0.1:1/r", str(tmp_path), job, gen=2)
    j = " ".join(cmd)
    assert "-map 0:s:1" in j and "-c:s webvtt" in j and "-copyts" in j
    assert "-master_pl_name s2master.m3u8" in j and "language:ita" in j
    assert cmd[-1].endswith("s2v%v.m3u8")


@pytest.mark.parametrize(
    ("text", "codecs", "expected"),
    [
        (
            "#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1x1\nv0.m3u8\n",
            "hvc1.1.4.L120.B0,mp4a.40.2",
            '#EXT-X-STREAM-INF:CODECS="hvc1.1.4.L120.B0,mp4a.40.2",BANDWIDTH=1',
        ),
        ('#EXT-X-STREAM-INF:CODECS="x",BANDWIDTH=1\n', "y", 'CODECS="x"'),
    ],
)
def test_master_with_codecs(text, codecs, expected):
    assert expected in live.master_with_codecs(text, codecs)


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg missing")
def test_real_producer_writes_a_subtitle_rendition(tmp_path):
    """End to end: an MKV with a forced and a full ita subrip track → the master playlist,
    a WebVTT rendition with real cues, and CODECS derived from the first segment."""
    import subprocess
    import time

    srt_full = tmp_path / "full.srt"
    srt_full.write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nCiao\n\n2\n00:00:08,000 --> 00:00:10,000\nDi nuovo\n"
    )
    srt_forced = tmp_path / "forced.srt"
    srt_forced.write_text("1\n00:00:05,000 --> 00:00:06,000\n[cartello]\n")
    src = tmp_path / "src.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-i", str(srt_forced),
         "-i", str(srt_full), "-t", "14", "-map", "0", "-map", "1", "-map", "2", "-map", "3",
         "-c:v", "libx264", "-g", "50", "-c:a", "ac3", "-c:s", "srt",
         "-metadata:s:s:0", "language=ita", "-disposition:s:0", "forced",
         "-metadata:s:s:1", "language=ita", str(src)],
        check=True,
    )  # fmt: skip
    from nstream import subs, tracks

    pick = subs.embedded_pick(tracks._parse_ffprobe(json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-of", "json", "-show_entries",
         "stream=index,codec_type,codec_name,channels:stream_tags=language,title"
         ":stream_disposition=default,forced", str(src)],
        capture_output=True, text=True, check=True).stdout)), ["ita"])  # fmt: skip
    assert pick == (1, "ita")
    out = tmp_path / "live"
    out.mkdir()
    p = live.Producer.start(live.Job(str(src), sub_map=f"0:s:{pick[0]}", sub_lang="ita"), str(out))
    assert p is not None
    deadline = time.monotonic() + 30
    while p.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)
    assert p.proc.returncode == 0, p.failure_reason()
    master = (out / "s0master.m3u8").read_text()
    assert "TYPE=SUBTITLES" in master and 'LANGUAGE="ita"' in master
    cues = "".join(f.read_text() for f in out.glob("s0v0*.vtt"))
    assert "Ciao" in cues and "Di nuovo" in cues and "cartello" not in cues
    assert live.segment_codecs(str(out / "s0v0_0.ts")).startswith("avc1.")
    assert live.produced_s(str(out), 0, subs=True) == pytest.approx(14.0, abs=1.0)
    p.stop()


def test_served_vtt_follows_the_sub_shift(hls_server, tmp_path):
    base, _ = hls_server
    (tmp_path / "s0v03.vtt").write_text("WEBVTT\n\n00:10.000 --> 00:12.000\nCiao\n")
    (tmp_path / serve.SUB_SHIFT).write_text("2.5")
    with urllib.request.urlopen(base + "s0v03.vtt", timeout=5) as r:
        body = r.read().decode()
    assert "00:00:12.500 --> 00:00:14.500" in body


def _rms_file(path: Path, speech: list[tuple[float, float]], t0: float, t1: float) -> None:
    lines = []
    t = t0
    i = 0
    while t < t1:
        loud = any(a <= t < b for a, b in speech)
        lines.append(f"frame:{i} pts:{i} pts_time:{t:.1f}")
        lines.append(f"lavfi.astats.Overall.RMS_level={-20.0 if loud else -60.0}")
        t += 0.1
        i += 1
    path.write_text("\n".join(lines) + "\n")


def test_aligner_measures_late_rendition_subtitles(tmp_path):
    """ADR 0040 point 2: 10+ min of teed speech vs the rendition's cues 2 s late → offset
    −2, written for serve to apply; one attempt per generation."""
    import random

    rng = random.Random(7)
    t0, t1 = 3000.0, 3700.0
    speech, t = [], t0 + 2.0
    while t < t1 - 5:
        d = rng.uniform(0.8, 3.5)
        speech.append((t, t + d))
        t += d + rng.uniform(0.6, 4.0)
    _rms_file(tmp_path / "rms0.txt", speech, t0, t1)
    cues = "\n\n".join(
        f"{i}\n{srt._fmt_ts(a + 2.0)} --> {srt._fmt_ts(b + 2.0)}\nx"
        for i, (a, b) in enumerate(speech, 1)
    )
    (tmp_path / "s0v07.vtt").write_text("WEBVTT\n\n" + cues.replace(",", ".") + "\n")
    (tmp_path / "s1v07.vtt").write_text("WEBVTT\n\n00:50:01.000 --> 00:50:09.000\nold gen\n")
    p = live.Producer(str(tmp_path), cast(Any, _Proc()), job=live.Job("u", rms=True))
    a = live.Aligner(p)
    a.tick()
    verdict = live.alignment(str(tmp_path))
    assert verdict["reason"] == "aligned" and verdict["offset"] == pytest.approx(-2.0, abs=0.1)
    (tmp_path / live.ALIGN_FILE).unlink()
    a.tick()  # one attempt per generation
    assert live.alignment(str(tmp_path)) == {}


def test_aligner_waits_for_enough_audio(tmp_path):
    _rms_file(tmp_path / "rms0.txt", [(10.0, 12.0)], 0.0, 120.0)
    p = live.Producer(str(tmp_path), cast(Any, _Proc()), job=live.Job("u", rms=True))
    live.Aligner(p).tick()
    assert live.alignment(str(tmp_path)) == {}


def test_served_vtt_adds_the_accepted_alignment(hls_server, tmp_path):
    base, _ = hls_server
    (tmp_path / "s0v03.vtt").write_text("WEBVTT\n\n00:10.000 --> 00:12.000\nCiao\n")
    (tmp_path / live.ALIGN_FILE).write_text('{"reason": "aligned", "offset": -1.0}')
    (tmp_path / serve.SUB_SHIFT).write_text("0.5")
    with urllib.request.urlopen(base + "s0v03.vtt", timeout=5) as r:
        assert "00:00:09.500 --> 00:00:11.500" in r.read().decode()


def test_producer_cmd_downloaded_subtitle_is_the_generation_input(tmp_path):
    """A downloaded subtitle rides the rendition too (ADR 0042): the generation's cue file
    is the second input, mapped as the subtitle stream, timestamps kept."""
    job = live.Job("u", ss_s=600.0, sub_map="1:0", sub_lang="ita", sub_file="/d/sub_input.vtt")
    cmd = live.producer_cmd("http://127.0.0.1:1/r", str(tmp_path), job, gen=3)
    i = cmd.index("http://127.0.0.1:1/r")
    assert cmd[i + 1 : i + 3] == ["-i", str(tmp_path / "sub3.vtt")]
    assert "-map 1:0" in " ".join(cmd) and "-copyts" in cmd
    assert live.Job.from_dict(job.to_dict()) == job


def test_generation_sub_input_keeps_only_cues_from_its_start(tmp_path):
    full = tmp_path / "sub_input.vtt"
    full.write_text(
        "WEBVTT\n\n00:05.000 --> 00:07.000\nPrima\n\n"
        "00:19.000 --> 00:21.000\nA cavallo\n\n00:31.000 --> 00:33.000\nDopo\n"
    )
    job = live.Job("u", ss_s=20.0, sub_map="1:0", sub_file=str(full))
    assert live._write_sub_input(job, str(tmp_path), 2)
    Path(live.rms_path(str(tmp_path), 2)).write_text("")
    assert srt.cue_spans(live.sub_input_path(str(tmp_path), 2)) == ((19.0, 21.0), (31.0, 33.0))
    live._remove_generation(str(tmp_path), 2)
    assert not os.path.exists(live.sub_input_path(str(tmp_path), 2)) and full.exists()
    assert not os.path.exists(live.rms_path(str(tmp_path), 2))


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg missing")
def test_real_producer_keeps_a_downloaded_subtitle_in_film_time(tmp_path):
    """Phase 0 gate 3 as a test: a fast resume at 20 s with the SRT as a second input →
    the rendition carries exactly the file's cues from the resume point, in film time."""
    import subprocess
    import time

    from nstream import remux

    sub = tmp_path / "dl.srt"
    sub.write_text(
        "1\n00:00:05,000 --> 00:00:07,000\nPrima\n\n"
        "2\n00:00:24,250 --> 00:00:26,500\nDopo\n\n"
        "3\n00:00:31,000 --> 00:00:33,000\nAncora\n"
    )
    src = tmp_path / "src.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "40",
         "-c:v", "libx264", "-g", "50", "-c:a", "aac", str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "live"
    out.mkdir()
    vin = remux._live_sub_input(str(sub), str(out))
    assert vin
    job = live.Job(str(src), ss_s=20.0, sub_map="1:0", sub_lang="ita", sub_file=vin)
    p = live.Producer.start(job, str(out))
    assert p is not None
    deadline = time.monotonic() + 30
    while p.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)
    assert p.proc.returncode == 0, p.failure_reason()
    got = set()
    for f in out.glob("s0v0*.vtt"):
        got |= set(srt.cue_spans(str(f)))
    assert got == {(24.25, 26.5), (31.0, 33.0)}
    p.stop()


def test_producer_cmd_tees_speech_activity(tmp_path):
    cmd = " ".join(
        live.producer_cmd(
            "http://l/r", str(tmp_path), live.Job("u", audio_map="0:a:1", rms=True, rms_channels=6)
        )
    )
    assert "-map 0:a:1 -af pan=mono|c0=FC" in cmd and f"file={tmp_path}/rms0.txt" in cmd
    assert cmd.endswith("-f null -")


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg missing")
def test_real_producer_tees_parsable_speech_activity(tmp_path):
    import subprocess
    import time

    from nstream import subalign

    src = tmp_path / "src.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "14",
         "-ac", "6", "-c:v", "libx264", "-g", "50", "-c:a", "ac3", str(src)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "live"
    out.mkdir()
    p = live.Producer.start(live.Job(str(src), rms=True, rms_channels=6), str(out))
    assert p is not None
    deadline = time.monotonic() + 30
    while p.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.2)
    assert p.proc.returncode == 0, p.failure_reason()
    series = subalign.parse_rms((out / "rms0.txt").read_text())
    assert len(series) > 100 and series[-1][0] > 12.0
    p.stop()


def test_endlist_short_of_the_runtime_is_an_incomplete_source(tmp_path):
    """2026-12-01: an upstream cut mid-film makes ffmpeg exit 0 and close the playlist
    (ENDLIST); the TV then FINISHED at 34 of 45 minutes with nothing reported. A closed
    playlist far short of the probed runtime is a truncated source, not a completion."""
    _playlist(tmp_path, 10)  # 60 s produced
    with (tmp_path / live.PLAYLIST).open("a") as f:
        f.write("#EXT-X-ENDLIST\n")
    proc = _Proc()
    proc.rc = 0
    p = live.Producer(str(tmp_path), cast(Any, proc), job=live.Job("u", duration_s=2685.0))
    p.tick()
    assert live.producer_error(str(tmp_path)) == "live_source_incomplete"
    # The whole runtime (a fast resume counts from `ss_s`) and an unknown runtime complete.
    for job in (live.Job("u", duration_s=2700.0, ss_s=2640.0), live.Job("u")):
        p = live.Producer(str(tmp_path), cast(Any, proc), job=job)
        p.tick()
        assert not p.error
