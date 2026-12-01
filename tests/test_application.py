"""Cross-frontend local playback policy, with explicit delivery evidence."""

import pytest

from nstream import application, subs
from nstream.config import Config, PlayOpts
from nstream.playback import PlaybackError, PlaybackOutcome
from nstream.tracks import Track, Tracks


@pytest.fixture(autouse=True)
def no_embedded_tracks(monkeypatch):
    """The fixture url is never probed: by default the release carries no subtitle track."""
    monkeypatch.setattr(application.subs.tracks, "probe_tracks", lambda url: Tracks())


def _request(tmp_path, *, auto=True):
    opts = PlayOpts(
        auto=auto,
        cast=False,
        sub_mode=None,
        sub_lang=None,
        history=False,
        autoplay=False,
        audio_lang="ita",
    )
    return application.LocalRequest(
        "Fixture",
        "movie",
        "tt1",
        {"url": "https://example.test/video"},
        opts,
        str(tmp_path),
        auto=auto,
        safety_sub_lang="ita",
    )


def test_local_policy_threads_audio_and_subtitle_evidence(tmp_path):
    seen = {}
    pick = subs.SubsPick(("fixture.srt",), "hash")

    def acquire(*args, **kwargs):
        seen["sub_lang"] = kwargs["safety_sub_lang"]
        return pick

    def play(*args, **kwargs):
        seen.update(kwargs)
        return PlaybackOutcome(started=True)

    result = application.play_local(
        Config(), _request(tmp_path), backend=play, acquire_subs=acquire
    )
    assert result is not None and result.subtitles == pick
    assert seen["audio_lang"] == seen["sub_lang"] == "ita"
    assert seen["sub_paths"] == ("fixture.srt",)


def test_track_cancel_has_no_backend_effect(tmp_path):
    result = application.play_local(
        Config(),
        _request(tmp_path, auto=False),
        choose_tracks=lambda *args: None,
        backend=lambda *args, **kwargs: pytest.fail("cancelled playback launched a backend"),
    )
    assert result is None


def test_unobserved_backend_cannot_produce_success(tmp_path):
    with pytest.raises(PlaybackError):
        application.play_local(
            Config(),
            _request(tmp_path),
            acquire_subs=lambda *args, **kwargs: subs.SubsPick(),
            backend=lambda *args, **kwargs: PlaybackOutcome(),
        )


def test_local_safety_subtitles_use_the_release_own_track(tmp_path, monkeypatch):
    """2026-12-02: English-only audio, an Italian text track inside the file. The cast
    showed it; local mpv did not — its `--slang=ita,eng` with
    `--subs-with-matching-audio=no` counts English audio as "already my language". The
    track is selected explicitly, as the cast does (ADR 0042), and nothing is downloaded."""
    monkeypatch.setattr(
        application.subs.tracks,
        "probe_tracks",
        lambda url: Tracks(
            subs=[
                Track(0, "eng", "subrip"),
                Track(1, "ita", "subrip", forced=True),
                Track(2, "ita", "subrip"),
            ]
        ),
    )
    seen = {}

    def play(*args, **kwargs):
        seen.update(kwargs)
        return PlaybackOutcome(started=True)

    with application.subs.notices.capture() as bag:
        result = application.play_local(
            Config(),
            _request(tmp_path),
            backend=play,
            acquire_subs=lambda *a, **k: pytest.fail("downloaded although the file has the track"),
        )
    assert result is not None
    assert seen["sub_id"] == 3 and seen["sub_paths"] == ()  # mpv counts tracks from 1
    assert result.subtitles.match == "embedded" and result.subtitles.lang == "ita"
    assert "sottotitoli ita dal file" in [n.text for n in bag]


def test_local_without_a_subtitle_wish_selects_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        application.subs.tracks,
        "probe_tracks",
        lambda url: Tracks(subs=[Track(0, "ita", "subrip")]),
    )
    seen = {}
    request = application.LocalRequest(
        "Fixture", "movie", "tt1", {"url": "https://example.test/video"},
        PlayOpts(auto=True, cast=False, sub_mode=None, sub_lang=None, history=False, autoplay=False),
        str(tmp_path),
    )  # fmt: skip
    application.play_local(
        Config(), request,
        backend=lambda *a, **k: seen.update(k) or PlaybackOutcome(started=True),
        acquire_subs=lambda *a, **k: subs.SubsPick(),
    )  # fmt: skip
    assert seen["sub_id"] is None
