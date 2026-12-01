"""Prompts of a job whose client is elsewhere (ADR 0064).

The domain never prompts by itself (ADR 0037): the frontend injects `PlayOpts.confirm`,
`.choose`, `.choose_stream` and the device callbacks. When the job runs in the session
owner those callables cannot open fzf — the terminal belongs to the client. This module
builds the same callables over an `Ask` channel, and answers them on the client.

Every prompt travels as one of two plain shapes, so nothing a job holds (a `Stream` with
its debrid url, a device record) ever leaves the process:

    {"kind": "confirm", "text": str, "default": bool}              -> bool
    {"kind": "menu", "labels": [str], "prompt": str, "header": str|None}  -> index

The job keeps the values and maps the returned index back. No answer (the client went
away, or ESC) is None, which every caller already treats as "backed out".

Orchestration tier: imports the frontend `labels`, never `cli`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import log, ui
from .labels import stream_label
from .stream_select import StreamMenu
from .types import Stream

Ask = Callable[[dict], Any]


def _pick[T](ask: Ask, items: list[tuple[str, T]], prompt: str, header: str | None) -> T | None:
    if not items:
        return None
    answer = ask(
        {
            "kind": "menu",
            "labels": [log.redact(label) for label, _ in items],
            "prompt": prompt,
            "header": log.redact(header) if header else None,
        }
    )
    # The index comes from another process: accept nothing but a position in this menu.
    if isinstance(answer, bool) or not isinstance(answer, int) or not 0 <= answer < len(items):
        return None
    return items[answer][1]


def confirm(ask: Ask) -> Callable[[str, bool], bool]:
    """`PlayOpts.confirm`. No answer declines: a job never proceeds on a question nobody
    saw."""

    def run(text: str, default: bool) -> bool:
        return ask({"kind": "confirm", "text": log.redact(text), "default": bool(default)}) is True

    return run


def choose(ask: Ask) -> Callable[..., Any]:
    """`PlayOpts.choose`: one of `(label, value)` rows."""

    def run(items: list[tuple[str, Any]], prompt: str, *, header: str | None = None) -> Any:
        return _pick(ask, items, prompt, header)

    return run


def choose_stream(ask: Ask) -> Callable[[StreamMenu], Stream | None]:
    """`PlayOpts.choose_stream`: the manual stream menu of `menus.choose_stream` — the top
    `cap` playable rows plus a "show all" entry revealing the rest and the excluded ones."""

    def run(menu: StreamMenu) -> Stream | None:
        playable, excluded = menu.playable, menu.excluded

        def full() -> Stream | None:
            items = [(stream_label(r.stream, r.info), r.stream) for r in playable]
            items += [
                (f"{ui.g().warn} {r.reason}  {stream_label(r.stream, r.info)}", r.stream)
                for r in excluded
            ]
            return _pick(ask, items, "stream> ", menu.notice)

        cap = menu.cap
        if not cap or len(playable) + len(excluded) <= cap:
            return full()
        shown = playable[:cap]
        hidden = len(playable) - len(shown) + len(excluded)
        items: list[tuple[str, Stream | None]] = [
            (stream_label(r.stream, r.info), r.stream) for r in shown
        ]
        items.append((f"{ui.g().down} mostra tutti ({hidden} altri)", None))
        labels = {"kind": "menu", "prompt": "stream> ", "header": menu.notice}
        answer = ask({**labels, "labels": [log.redact(label) for label, _ in items]})
        if isinstance(answer, bool) or not isinstance(answer, int) or not 0 <= answer < len(items):
            return None
        if answer == len(items) - 1:
            return full()
        return items[answer][1]

    return run


def choose_device(ask: Ask) -> Callable[[list[tuple[str, str]]], str | None]:
    """`caster.resolve_device(picker=)`: pick by name, cast by address."""

    def run(devices: list[tuple[str, str]]) -> str | None:
        return _pick(ask, list(devices), "dispositivo> ", None)

    return run


def answer(
    prompt: dict,
    *,
    confirm: Callable[[str, bool], bool],
    menu: Callable[..., Any],
) -> Any:
    """Client side: show `prompt` with the frontend's own widgets and return what goes back
    to the job. `menu(items, prompt, header=)` is the fzf single-choice picker."""
    if prompt.get("kind") == "confirm":
        return bool(confirm(str(prompt.get("text") or ""), bool(prompt.get("default"))))
    if prompt.get("kind") == "menu":
        labels = prompt.get("labels")
        if not isinstance(labels, list) or not labels:
            return None
        rows = [(str(label), index) for index, label in enumerate(labels)]
        header = prompt.get("header")
        return menu(rows, str(prompt.get("prompt") or "> "), header=header if header else None)
    return None
