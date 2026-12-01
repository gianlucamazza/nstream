"""Prompts carried between a job and its client: same choices, no private data."""

from __future__ import annotations

import json

from nstream import menus, prompts, quality
from nstream.stream_select import StreamMenu
from nstream.types import Stream

CANARY = "https://debrid.example/SECRET-TOKEN/film.mkv"


def _ranked(n: int, reason: str | None = None) -> list[quality.RankedStream]:
    out = []
    for i in range(n):
        stream: Stream = {
            "name": f"[RD+] Torrentio\n1080p r{i}", "title": f"Film.{i}.1080p", "url": CANARY,
        }  # fmt: skip
        out.append(quality.RankedStream(stream, quality.parse_stream(stream), reason))
    return out


def _wire(script: list, sent: list):
    """An `Ask` that crosses a JSON boundary and is answered by scripted fzf picks."""
    picks = iter(script)

    def menu(rows, prompt, *, header=None):
        choice = next(picks)
        return None if choice is None else rows[choice][1]

    def ask(prompt: dict):
        wire = json.loads(json.dumps(prompt))  # only what survives serialization travels
        sent.append(wire)
        reply = prompts.answer(wire, confirm=lambda text, default: next(picks), menu=menu)
        return json.loads(json.dumps(reply))

    return ask


def _local(script: list, monkeypatch):
    picks = iter(script)

    def fzf(rows, prompt, *, header=None, **_):
        choice = next(picks)
        return None if choice is None else rows[choice][1]

    monkeypatch.setattr(menus, "fzf", fzf)


def test_remote_stream_menu_picks_what_the_local_menu_picks(monkeypatch):
    menu = StreamMenu(_ranked(6), _ranked(2, "codec non supportato"), notice="scegli", cap=3)
    for script in ([1], [3, 5], [3, 7], [None], [3, None]):  # 3 = "show all" on the capped page
        _local(list(script), monkeypatch)
        expected = menus.choose_stream(menu)
        sent: list = []
        got = prompts.choose_stream(_wire(list(script), sent))(menu)
        assert got is expected, script
        assert CANARY not in json.dumps(sent) and "SECRET" not in json.dumps(sent)


def test_uncapped_menu_is_one_page(monkeypatch):
    menu = StreamMenu(_ranked(2), [], cap=0)
    sent: list = []
    assert prompts.choose_stream(_wire([1], sent))(menu) is menu.playable[1].stream
    assert len(sent) == 1 and len(sent[0]["labels"]) == 2


def test_confirm_and_choose_round_trip():
    sent: list = []
    assert prompts.confirm(_wire([True], sent))("procedo?", False) is True
    assert sent[-1] == {"kind": "confirm", "text": "procedo?", "default": False}
    marker = object()
    rows = [("1080p", 1080), ("Auto", marker)]
    assert prompts.choose(_wire([1], sent))(rows, "qualità> ", header="h") is marker
    assert sent[-1] == {
        "kind": "menu",
        "labels": ["1080p", "Auto"],
        "prompt": "qualità> ",
        "header": "h",
    }
    assert prompts.choose_device(_wire([0], sent))([("Salotto", "192.0.2.1")]) == "192.0.2.1"


def test_no_answer_backs_out_and_never_proceeds():
    gone = lambda prompt: None  # noqa: E731 — the client went away
    assert prompts.confirm(gone)("procedo?", True) is False
    assert prompts.choose(gone)([("a", 1)], "> ") is None
    assert prompts.choose_stream(gone)(StreamMenu(_ranked(2), [], cap=0)) is None


def test_an_answer_from_another_process_is_validated():
    rows = [("a", 1), ("b", 2)]
    for bad in (5, -1, True, "1", 1.0, [0], {"i": 0}):
        assert prompts.choose(lambda prompt, bad=bad: bad)(rows, "> ") is None
