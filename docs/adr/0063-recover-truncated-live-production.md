# 0063. Recover a truncated live production instead of ending the cast

- **Status:** Proposed
- **Date:** 2026-12-01
- **Deciders:** maintainer
- **Amends:** 0039, 0053

## Context

On 2026-12-01 a live cast (H.264, 44:45) was reported `finished` by the receiver after
about 34 minutes; nstream logged nothing. The saved position was 18:50 — about where the
paced producer (`live.Producer.tick`, `AHEAD_MAX_S` / `AHEAD_RESUME_S`) would have been
resumed. The session's segments were removed at the end, so the chain is reconstructed,
not observed.

Reproduced offline: when its HTTP input ends early, ffmpeg exits 0 and closes the playlist
with `#EXT-X-ENDLIST`. `live.production_complete` read that as a completed production.
`urlproxy.copy_body` took an upstream `ConnectionResetError` for a departed client and
ended the body without resuming or logging; its resume budget also never renewed.

1.48.2 and 1.48.3 fixed the proxy (reset = upstream drop, consecutive-failure budget) and
made `tick` report a playlist closed well short of `Job.duration_s` as
`live_source_incomplete`. That error is fatal everywhere it is read: `serve` answers the
playlist with 503, `cast_delivery.drive_bridge` stops the receiver, and only a user seek
(`remux.live_seek` → `_live_restart`) starts a new producer. A source that stays down for
three consecutive resume attempts therefore ends the cast at once, discarding segments
already produced (up to `AHEAD_MAX_S`, 30 minutes).

## Decision

A truncated production continues **in the same generation**: `Producer` respawns ffmpeg at
the film time already produced, appending to the existing playlist
(`-hls_flags append_list`), and `serve` advertises `#EXT-X-ENDLIST` only once the producer
has published `completed`. The receiver keeps its session; no LOAD is issued.

Recovery is bounded: consecutive respawns that add no segment end in
`live_source_incomplete`, which then lets the receiver play out the segments it already
has before the cast is reported failed.

Not decided until Phase 0 passes (see Consequences). If the receiver refuses the
discontinuity, the fallback is a new generation plus a LOAD at the cut, driven by the
process that owns the producer.

## Rationale

| Option | Receiver session | Works with no follower | Cost |
| ------ | ---------------- | ---------------------- | ---- |
| Append in the same generation | kept | yes — `serve` owns the producer | receiver must accept `EXT-X-DISCONTINUITY` in a growing EVENT playlist |
| New generation + LOAD (`_live_restart`) | replaced, visible rebuffer | no — a fire-and-return cast has no process issuing the LOAD | `serve` would need to drive castbridge |
| Stop with the error (today) | ended | yes | loses produced media; the viewer relaunches by hand |

Appending is the only option that needs no controller: the detached `serve` already owns
the producer and outlives the CLI. Checked offline with ffmpeg n9.0.2: `append_list` on a
closed EVENT playlist continues the segment numbering, inserts `#EXT-X-DISCONTINUITY` and
rewrites the tail. The restart cost is the one a seek already pays.

## Consequences

- `serve` must filter `ENDLIST` by producer state: a receiver that fetched it once stops
  refreshing, and the respawn races the playlist poll.
- The respawned ffmpeg restarts timestamps; the subtitle rendition, the `rms` tee
  (ADR 0040) and `live.film_time_playlist` must stay consistent across the join.
- A non-fatal "degraded" producer state is new: status and the panel show it, while
  `drive_bridge` and `serve` must not treat it as a stop.
- **Phase 0 gate (hardware, Philips 43PUS9235/12):** the same H.264 sample with a forced
  mid-film cut, twice; playback must cross the discontinuity with picture, audio and
  subtitles in sync, and a seek across it must land. Unit tests do not close this gate.
- Out of scope: the stale final position reported at the end of that cast, and the
  receiver's `volume_level: 0.0` while audible. Both are open and tracked separately.

## References

- [HLS `EXT-X-DISCONTINUITY`, RFC 8216 §4.3.2.3](https://www.rfc-editor.org/rfc/rfc8216#section-4.3.2.3)
- [FFmpeg hls muxer, `append_list`](https://ffmpeg.org/ffmpeg-formats.html#hls-2)
- ADR 0039, ADR 0040, ADR 0042, ADR 0053, ADR 0056
- `live.Producer.tick`, `live.production_complete`, `urlproxy.copy_body`,
  `serve` playlist serving, `cast_delivery.drive_bridge`, `remux._live_restart`
