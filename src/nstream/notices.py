"""User-facing notices from the domain, visible to `--json` too (ADR 0037).

Domain modules used to `print("nstream: …", file=sys.stderr)` facts an agent needs — the P2P
gate refusing, a dub fallback, subtitles fetched but not attached — and `--json` lost them
all. `emit` keeps the stderr line byte-identical and, while a `capture()` is active, also
collects the notice; headless adds the collected list to its JSON object as `notices`.

Bottom tier (stdlib only): any module may import it. Capture and presentation are bound
to the CONTEXT, so two jobs in one process (ADR 0064) never see each other's notices. Work
handed to another thread keeps them only when it runs in a copy of the caller's context —
`util.context_thread`, or `copy_context().run` on a pool; `tests/test_architecture.py`
keeps bare threads out of job code.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Notice:
    text: str
    code: str = ""  # stable id for agents ("" = informational, no contract)
    level: str = "warn"  # "info" | "warn" | "fail"


_lock = threading.Lock()  # a bag is shared by the threads of one job
_bags: ContextVar[tuple[list[Notice], ...]] = ContextVar("notice_bags", default=())
_present: ContextVar[Callable[[str, str, str], bool] | None] = ContextVar(
    "notice_presentation", default=None
)


def emit(
    text: str, *, code: str = "", level: str = "warn", render: str | None = None, row: str = ""
) -> None:
    """Print `render` (default `nstream: <text>`) on stderr, and collect the notice for every
    active `capture()`. `row` names the interactive panel row that states the same fact, so
    a frontend showing that row does not repeat it; stderr and the capture are unchanged."""
    present = _present.get()
    if present is None or not present(text, level, row):
        print(render if render is not None else f"nstream: {text}", file=sys.stderr)
    with _lock:
        for bag in _bags.get():
            bag.append(Notice(text, code, level))


@contextmanager
def presentation(sink: Callable[[str, str, str], bool]) -> Iterator[None]:
    """Temporarily offer notices to a frontend without changing their capture contract."""
    token = _present.set(sink)
    try:
        yield
    finally:
        _present.reset(token)


@contextmanager
def capture() -> Iterator[list[Notice]]:
    """Collect the notices emitted inside the block (printing is unchanged)."""
    bag: list[Notice] = []
    token = _bags.set((*_bags.get(), bag))
    try:
        yield bag
    finally:
        _bags.reset(token)


def collected() -> list[dict] | None:
    """The innermost active capture as JSON-ready dicts, or None when nothing captures."""
    bags = _bags.get()
    if not bags:
        return None
    with _lock:
        return [asdict(n) for n in bags[-1]]
