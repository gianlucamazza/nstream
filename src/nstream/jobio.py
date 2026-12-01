"""Where a play job's output goes (ADR 0064, first stage).

A job — one `--json` command, one TUI play — writes machine JSON through `log.emit_json`
and human lines on stderr. Both used to be the process's own stdout/stderr, which ties
the job to the terminal that started it. Binding a `Sink` to the current context routes
them elsewhere instead (a capture in tests, the owner's socket to the attached client
later), with no change to what is written.

Unbound, nothing changes: JSON goes to stdout and stderr stays stderr.

Bottom tier: stdlib only.
"""

from __future__ import annotations

import contextlib
import contextvars
import sys
import threading
from collections.abc import Iterator
from typing import TextIO


class Sink:
    """Receives one job's output. `json` gets the already-scrubbed object."""

    def json(self, obj: dict) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def text(self, line: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def panel(self, event: dict) -> bool:
        """A presentation event for an interactive panel (`tui_output`): a row update or a
        detail line, already redacted. False = this job's client has no panel, so the
        caller falls back to its plain stderr line, exactly as a non-interactive run."""
        return False


class Capture(Sink):
    """Keeps a job's output in order: `objects` (JSON), `lines` (stderr text) and, when
    `interactive`, the panel `events`."""

    def __init__(self, *, interactive: bool = False) -> None:
        self.objects: list[dict] = []
        self.lines: list[str] = []
        self.events: list[dict] = []
        self.interactive = interactive
        self._lock = threading.Lock()

    def panel(self, event: dict) -> bool:
        if not self.interactive:
            return False
        with self._lock:
            self.events.append(event)
        return True

    def json(self, obj: dict) -> None:
        with self._lock:
            self.objects.append(obj)

    def text(self, line: str) -> None:
        with self._lock:
            self.lines.append(line)


_sink: contextvars.ContextVar[Sink | None] = contextvars.ContextVar("job_sink", default=None)


def current() -> Sink | None:
    return _sink.get()


class ContextStderr:
    """A stderr that hands complete lines to the bound sink and passes everything through
    when none is bound. Installed process-wide: which job a write belongs to is decided
    by the writer's context, so concurrent jobs do not mix."""

    def __init__(self, stream: TextIO):
        self.stream = stream
        self._local = threading.local()

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, text: str) -> int:
        sink = current()
        if sink is None:
            return self.stream.write(text)
        buffer = getattr(self._local, "buffer", "") + text
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            # A `\r` progress line redraws in place: keep its final state only.
            line = line.rsplit("\r", 1)[-1]
            if line.strip():
                sink.text(line)
        self._local.buffer = buffer[-8192:]
        return len(text)

    def flush(self) -> None:
        if current() is None:
            self.stream.flush()


_install_lock = threading.Lock()
_installed = 0


@contextlib.contextmanager
def routed_stderr() -> Iterator[None]:
    """Keep `ContextStderr` installed while any job is bound (re-entrant, process-wide)."""
    global _installed
    with _install_lock:
        _installed += 1
        if _installed == 1:
            sys.stderr = ContextStderr(sys.stderr)  # type: ignore[assignment]
    try:
        yield
    finally:
        with _install_lock:
            _installed -= 1
            if _installed == 0 and isinstance(sys.stderr, ContextStderr):
                sys.stderr = sys.stderr.stream


@contextlib.contextmanager
def bind(sink: Sink) -> Iterator[Sink]:
    """Route this context's job output to `sink`. Threads started with a copy of the
    context (`contextvars.copy_context().run`) stay routed; a plain thread does not."""
    with routed_stderr():
        token = _sink.set(sink)
        try:
            yield sink
        finally:
            _sink.reset(token)


@contextlib.contextmanager
def capture(*, interactive: bool = False) -> Iterator[Capture]:
    with bind(Capture(interactive=interactive)) as sink:
        assert isinstance(sink, Capture)
        yield sink
