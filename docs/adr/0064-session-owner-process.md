# 0064. A per-user session owner process

- **Status:** Accepted (implementation staged; see Consequences)
- **Date:** 2026-12-01
- **Deciders:** maintainer
- **Supersedes:** 0054 (when cast sessions move to the owner)
- **Amends:** 0055, 0057, 0060, 0061

## Context

The Omarchy plugin, the interactive TUI and `nstream --json` share a cast only through
per-slot runtime files (`util.RunState`) and polling. Four gaps follow from it:

1. A cast started in the TUI loses its presence when that terminal exits, although the TV
   keeps playing: `state.active_cast.active_cast_info` rejects a followed record whose
   `pid` is dead, and position is saved only by the follower's `on_save` closure.
2. Local mpv is a child of the blocking process in `player.play`; `local_control.command`
   is used only by `handoff` and `player._watch_transfer`.
3. `cast_control` and `clear_active_cast(device=…)` are keyed by device;
   `headless._session_matches` is read-then-act (ADR 0057 calls the guard best-effort); a
   new cast replaces a followed session without any check; `util.state_update` catches
   `OSError`, so a busy `util.file_lock` drops the write silently.
4. Dub switching (`CastTask.results`) and episode advance (`series.binge`) are process
   memory. Stream `results` carry debrid URLs and may never be persisted.

One cause: a session has no owner whose lifetime equals the session's. Session state lives
in the stack frame of the front-end that called `cast_flow.run_cast` or `player.play`; the
runtime files are a lossy projection of that frame.

castbridge already broadcasts `media-status` and `session` events to every IPC client, so
an event channel needs a persistent listener, not a native change.

## Decision

nstream runs one per-user owner process, `python -m nstream.sessiond`. It starts playback,
holds session identity, serializes commands per session, persists position, continues to
the next episode and keeps stream `results` in memory. The TUI, `--json` and
`desktop.watch` are clients.

- **Transport:** a Unix socket `$XDG_RUNTIME_DIR/nstream/control.sock` (directory 0700,
  socket 0600, peer uid checked). NDJSON; a `hello` carries version and capabilities;
  `subscribe` returns a snapshot with its `revision`, then deltas.
- **Lifetime:** spawned on demand under a lock, as `bridge.ensure_daemon` does; exits with
  no sessions and no clients. It also accepts an inherited `LISTEN_FDS` socket.
- **Busy target:** a start on a target with a live session fails with `target_busy` and
  the incumbent `session_id`. Replacement is explicit: a TUI prompt or `--replace`.
- **Protocol visibility:** private. `nstream --json` remains the only public contract and
  the plugin stays on it.
- **One runtime mode:** no in-process fallback and no adoption of a session a front-end
  started itself.

Unchanged: the detached `serve` per delivery carries the media (ADR 0056), and castbridge
is the Cast sender.

## Rationale

| Option | Gaps closed | Cost |
| ------ | ----------- | ---- |
| Owner process | all four | a new process, a private protocol, a large refactor of the start paths |
| Transactional files + MPRIS | 2 and part of 3 | no process alive to save position or advance; `results` cannot be stored; D-Bus breaks zero dependencies |
| One owner per session | 1, 2, 4 | no single arbiter for replacement; binge spans sessions |
| Ownership in castbridge | — | external C++, unaware of mpv, history and addons |

A private protocol keeps one stable public surface; the cost is one interpreter start per
plugin command, to be revisited only if measured as a problem. Refusing a busy target is
the only policy under which one front-end cannot end another's session by accident.

## Consequences

- New modules: `session_proto` (bottom tier), `session_client`, `sessions` (transport-free
  core), `sessiond` (orchestration; never imports `cli`). Front-ends stop importing
  `bridge`, `caster` control, `remux` and `local_control`; `tests/test_architecture.py`
  enforces it.
- `state.active_cast`, `state.cast_session`, `state.playback_session` files and
  `reconcile_terminal` are removed as their sessions move to the owner. A single-writer
  journal (`sessions.json`: ids, release identity, receiver ids, pids — never URLs) lets a
  restarted owner re-adopt live sessions.
- **Contract change:** `--json --cast` no longer replaces a playing session silently
  (`target_busy`, `--replace`). A killed blocking `--local` client no longer kills mpv.
- `desktop.watch` v1 stays byte-compatible as a projection of owner state; a v2 stream
  replaces the one-second tick, and v1 is removed on a dated deprecation.
- ADR 0057's "observers never own playback" holds; its "no extra daemon" rationale and
  best-effort guard are superseded. ADR 0060's transfer becomes an owner transaction; ADR
  0061's snapshot peek remains only for re-adoption after an owner crash.
- Children (mpv, `serve`, TorrServer) must not share the owner's kill scope.
- Staged: the superseded ADRs keep their status until the step that replaces them ships.
- Hardware gates on the Philips TV: control and position saving after the starting
  terminal closes, with the next episode starting; dub switch with no TUI running; the
  owner killed mid-cast and the session re-adopted.

## References

- ADR 0029, 0037, 0054–0061, 0063
- `state.active_cast.track_cast`, `tui_cast.CastTask`, `handoff.Endpoint`,
  `headless._session_matches`, `cast_control`, `local_control.command`, `desktop.watch`,
  `util.state_update`, `bridge.ensure_daemon`
