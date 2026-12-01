# 0062. Keep HEVC out of Cast HLS MPEG-TS

- **Status:** Accepted
- **Date:** 2026-11-15
- **Deciders:** maintainer
- **Amends:** 0039, 0041, 0044, 0045

## Context

The Philips 43PUS9235/12 returned to Home during two casts of the same HEVC Main10
3840×1608 HDR10 release, at reported film positions 63 and 83 seconds. The native
daemon retained its PID and logged a Cast TLS socket failure; the host HLS producer
continued without errors. These facts establish control loss, not a daemon crash
or the receiver's internal failure mechanism.

Google explicitly excludes HEVC from Transport Stream containers. `live.argv` copies
video into MPEG-TS segments. Earlier successful starts on this TV do not establish
sustained support; `_live_head_ok` only verifies initial media properties.

## Decision

`remux.live_unavailable_reason` rejects probed HEVC (`hevc`/`h265`) before HLS
allocation. Selection feasibility, prefetch and actual delivery share this decision.
The existing complete-file MP4 remux keeps native video, writes `hvc1`/`faststart`
and delivers the audio track chosen by `cast_vet`. H.264 remains eligible for live.
Existing behavior for unknown probes, direct MP4/LAN delivery, explicit language and
quality constraints, disk/size limits and configured mirror policy is unchanged.

Cast disconnection messages describe control loss without asserting daemon death.
They preserve the last position and serving resources: a disconnect is not proof of
playback completion and must not trigger an automatic LOAD.

## Rationale

Complete MP4 reuses a supported delivery path without video re-encoding or a new
dependency. Disabling all live delivery would unnecessarily affect H.264. HLS with
fragmented MP4 could retain fast startup for HEVC, but requires a separate producer,
HTTP routing and receiver compatibility validation; it is not part of this change.

## Consequences

HEVC needing a rewrap or audio conversion may wait for the whole-file prepare and
remain subject to its existing disk/size limits. Callers needing strict fidelity
use explicit quality/audio constraints and `--no-mirror`. No defaults or config
schema change. Hardware acceptance must compare the same cached HEVC/AAC content
over MP4, twice for at least five minutes, followed by a 20-minute run with seek and
resume. Passing unit tests or a successful LOAD does not close that acceptance gate.
If MP4 also fails, compare the identical sample with catt before assigning the fault
to HLS, the sender or the receiver. Receiver-internal logs are required to prove an
internal crash cause.

## References

- [Google Cast supported media](https://developers.google.com/cast/docs/media)
- ADR 0039, ADR 0044, ADR 0045, ADR 0056
- `remux.live_unavailable_reason`, `remux.remux_to_file`, `cast_delivery.drive_bridge`
