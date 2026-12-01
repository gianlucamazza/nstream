# Roadmap, non-goals, and open decisions

## Non-goals

nstream intentionally will **not**:

- Bundle Electron, a web UI, or a Node server
- Take runtime Python third-party dependencies (stdlib + external CLIs only)
- Ship a multi-user / cloud account system
- Hard-code third-party debrid or addon API tokens
- Log or emit stream URLs or debrid tokens in clear
- Replace a full Stremio marketplace (user-pasted manifests only)

## Open architectural proposals (Proposed ADRs)

Track status in [adr/README.md](adr/README.md). Review periodically: implement, defer with
date, or reject via a superseding ADR.

| ADR | Title | Notes |
| --- | ----- | ----- |
| [0008](adr/0008-castbridge-socket-activation.md) | castbridge systemd socket activation | Interim: `systemd-run` transient unit in `bridge.ensure_daemon`. Full socket activation still **Proposed** — blocked on castbridge graduating from WIP packaging. |
| [0013](adr/0013-custom-cast-receiver.md) | Custom CAF receiver | Would reduce Tier-2 remux and unlock track switching. Large external build; remains **Proposed**. |
| [0040](adr/0040-subtitles-off-the-start-path.md) | Subtitles off the cast start path | Embedded text track first; alignment from the producer pass after the start; `--sub-shift` during the cast. Phase 0: three gates on the TV. |
| [0045](adr/0045-philips-cast-volume-and-hevc-delivery.md) | Philips Cast volume + HEVC delivery | Volume CLI contract shipped (Phase 0). Phase 1 CODE: LAN Range-proxy of a remote url (`cast_lan_proxy`, default on); video native; Matroska still `-c copy` to MP4. Open: OSD photo table, board HEVC playback HEAD, JointSpace pairing. No remux-720 default. |
| [0063](adr/0063-recover-truncated-live-production.md) | Recover a truncated live production | Append in the same generation; `serve` withholds `ENDLIST` until completion. Phase 0: the receiver must cross `EXT-X-DISCONTINUITY` in a growing playlist. |

## Possible product extensions

- Bidirectional Trakt history sync / scrobble (0049 is catalogs only)
- Richer catalog addons beyond Cinemeta-shaped sources
- Packaging of castbridge / mirror binaries alongside nstream (still separate projects today)

These are ideas, not commitments. Prefer a new ADR when an extension forces an architectural
trade-off.

## Release process (maintainer)

1. Bump `__version__` in `src/nstream/__init__.py` (hatch dynamic version).
2. Keep `packaging/PKGBUILD` `pkgver` in sync.
3. Update [CHANGELOG.md](../CHANGELOG.md).
4. Tag; build Arch package via `packaging/build-local.sh` when needed.
5. Do **not** commit `packaging/pkg/`, wheels, or `*.pkg.tar.zst` (see CLAUDE packaging hygiene).
