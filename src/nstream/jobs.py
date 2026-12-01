"""A play job as data: what a client sends the session owner to run (ADR 0064).

The client parses the command line and builds `PlayOpts`; the owner runs the job. Only
plain values cross: the parsed arguments and the non-callable option fields. The prompt
callables are rebuilt on the owner side over the job's `Ask` channel (`prompts`), or left
out for a non-interactive job.

Orchestration tier: imports `headless`, never `cli`.
"""

from __future__ import annotations

import argparse
import dataclasses
from collections.abc import Callable
from typing import Any

from . import headless, log, prompts, util
from .config import ConfigError, PlayOpts, load

_log = log.get_logger("jobs")

# PlayOpts fields that are callables injected by a frontend: never serialized.
_CALLABLES = ("confirm", "choose", "choose_stream")
_PLAIN = (bool, int, float, str, type(None))


def describe(args: argparse.Namespace, opts: PlayOpts) -> dict:
    """The job a client asks the owner to run."""
    return {
        "args": dict(vars(args)),
        "opts": {
            f.name: getattr(opts, f.name)
            for f in dataclasses.fields(opts)
            if f.name not in _CALLABLES
        },
    }


def _plain(value: Any) -> bool:
    if isinstance(value, _PLAIN):
        return True
    return isinstance(value, list) and all(isinstance(item, _PLAIN) for item in value)


def parse(payload: Any) -> tuple[argparse.Namespace, dict] | None:
    """Validate a job received from a client: flat, plain values and known option names
    only. None when it is not a job."""
    if not isinstance(payload, dict):
        return None
    args, opts = payload.get("args"), payload.get("opts")
    if not isinstance(args, dict) or not isinstance(opts, dict):
        return None
    known = {f.name for f in dataclasses.fields(PlayOpts)} - set(_CALLABLES)
    if not set(opts) <= known or not all(isinstance(k, str) for k in args):
        return None
    if not all(_plain(v) for v in args.values()) or not all(_plain(v) for v in opts.values()):
        return None
    return argparse.Namespace(**args), opts


def run(
    payload: Any,
    *,
    ask: prompts.Ask | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> int:
    """Run one `--json` job in the current context (its output goes to the bound
    `jobio` sink) and return its exit code. Never raises: every failure is the JSON error
    object and exit code the command line promises."""
    parsed = parse(payload)
    if parsed is None:
        log.emit_json({"ok": False, "error": "usage", "message": "richiesta non valida"})
        return 2
    args, plain_opts = parsed
    try:
        cfg = load()
    except ConfigError as e:
        log.emit_json({"ok": False, "error": "config", "message": str(e)})
        return 1
    extra: dict = {}
    if ask is not None and plain_opts.get("interactive"):
        extra = {
            "confirm": prompts.confirm(ask),
            "choose": prompts.choose(ask),
            "choose_stream": prompts.choose_stream(ask),
        }
    try:
        opts = PlayOpts(**plain_opts, **extra)
    except TypeError:
        log.emit_json({"ok": False, "error": "usage", "message": "richiesta non valida"})
        return 2
    with util.cancel_scope(cancelled):
        return headless.run_guarded(cfg, args, opts)
