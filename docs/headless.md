# Headless / automation API (`--json`)

Non-interactive mode: no fzf, no TTY prompts. One JSON object on **stdout** (except
`--follow`, which streams **JSONL**). Exit code non-zero on failure paths; always parse
`ok` in the JSON.

This page is the **contract** for scripts and agents. The agent skill
[`skills/nstream/SKILL.md`](../skills/nstream/SKILL.md) is a playbook that must stay aligned
with this document.

## Guarantees

1. **No secrets in JSON** — stream URLs, debrid tokens, and resolve paths are never emitted.
   Work only with descriptive fields (`stream.resolution`, `audio_lang`, …).
2. **`ok: true` requires delivery started** for cast/play (ADR 0031). A failed hand-off is
   `ok: false` / `cast_failed`, never a success envelope.
3. **Per-invocation constraints hold on every selection path** (ADR 0021): `--quality` and
   `--audio-lang` apply through reselects (language, cast vet), not only the first pick.
4. **Explicit `--year` is hard** (ADR 0030): no soft fall-through to another year.

## Active playback transfer

Use the `session_id` from `--watch`, then call:

```sh
nstream --json --transfer-to local --session-id SESSION_ID
nstream --json --transfer-to cast --session-id SESSION_ID --device "Salotto"
```

These commands require no title or playback flags. They move the exact active video and
release, including when history is disabled. The source keeps playing during preparation;
success requires destination cursor/state verification and source retirement:
`{"ok":true,"action":"transfer","target":"local","session_id":"…","position":123.4,"source_stopped":true,"error":null}`.

The destination has an independent lifetime after the command returns. A failed resolve
leaves the source playing. Errors include `session_changed`, `session_not_transferable`,
`target_busy`, `target_unavailable`, `release_unavailable`, `edition_mismatch`,
`duration_unverified`, `target_timeout` and `transfer_incomplete`. The last means source
retirement/restoration could not be proved; inspect both players before retrying.
Legacy sessions without release metadata and mirror sessions are not transferable.
See [ADR 0060](adr/0060-transactional-playback-transfer.md).

## Invocation patterns

Always pass `--json`. Quote the title.

| Intent                            | Command                                               |
| --------------------------------- | ----------------------------------------------------- |
| Cast to TV                        | `nstream --json --cast "X"`                           |
| Local mpv                         | `nstream --json --local "X"`                          |
| Mirror cast (1080p SDR)           | `nstream --json --mirror "X"`                         |
| Suppress mirror / auto-over-remux | `nstream --json --cast --no-mirror "X"`               |
| Disambiguate year                 | `… --year 1999`                                       |
| Movies / series only              | `… --movies` or `… --series`                          |
| Episode                           | `… --season 1 --episode 3`                            |
| Device                            | `… --device "Salotto"`                                |
| Subtitles                         | `… --subs` or `… --sub-lang ita`                      |
| Sub retime                        | `… --sub-offset -2.5` / `… --sub-fps 25:23.976`       |
| Force dub                         | `… --audio-lang eng`                                  |
| Force resolution                  | `… --quality 1080` (`4k`/`2160`, `720`, `auto`, …)    |
| Probe (no play)                   | `nstream --json --probe "X"`                          |
| List episodes                     | `nstream --json --probe "Series"` (no `--episode`)    |
| Explain ranking                   | `nstream --json --explain "X"`                        |
| Continue / next                   | `nstream --json -c ["X"]`                             |
| Continue-watching + cast presence | `nstream --json --history` (local read, no network) |
| Browse catalog                    | `nstream --json --cast --browse popolari\|nuovi\|top` |
| Stop / status / pause / resume    | `--stop` / `--status` / `--pause` / `--resume`        |
| Seek / volume                     | `--seek SEC` / `--seek-by ±SEC` / `--volume N`        |
| Same controls on local mpv        | add `--local`, or `--session-id` of the local session: results carry `target: "local"` and `session_id`, `device: null`; `no_local_session` when nothing plays locally |
| Live subtitle alignment           | `--status` adds `subtitles_match: "audio"` + `subtitles_offset` once the after-start alignment (10 min of audio) accepted an offset, or `subtitles_alignment: <refusal>` |
| Subtitle shift (live cast)        | `--sub-shift ±SEC` (cumulative, + = later) → `{"action": "sub_shift", "shift": total}`; shows within ~25 s (the cues the TV fetches next), playback is never reloaded (ADR 0043); `usage` when the cast is not live |
| Clear dead denylist               | `nstream --json --forget-dead`                        |
| Clear addon circuit breakers      | `nstream --json --forget-breakers`                    |

Incompatible with `--json`: interactive-only flags such as `--sub-menu` → `error: usage`.

### Desktop observation protocol v1

`nstream --json --watch` is a dedicated, persistent JSONL command. It emits an initial
snapshot and a heartbeat every second, including while receiver I/O is slow. Each object
contains `ok`, `action: "watch"`, `api_version: 1`, `capabilities` (`watch`, `session_guard`,
`receiver_interest`, `transfer`), increasing `sequence`, Unix `captured_at`, `entries`, `prefer_cast`,
`cast_session`, `local_session` and `telemetry`. Unknown additive fields may be ignored; unsupported major
versions or missing required capabilities must disable controls with a compatibility error.

`cast_session` is null or `{session_id, title, device, transferable}`.
`local_session` is null or `{session_id, title, type, video_id, transferable}`.
The additive `transfer` capability enables transfer controls; require `transferable: true`
for that source and an unoccupied destination. Private socket paths and release descriptors
are never included in these snapshots. Its identity changes when the
cast is replaced, even on the same device. `--history` also exposes this identity and
`prefer_cast` as additive fields. History is refreshed every five seconds; presence is read
on each tick. All payloads use the normal secret-redacting JSON writer.

`telemetry` contains `connection: idle|connecting|connected|disconnected`, `sampled_at`
(Unix time of the last valid receiver sample, or null), and `status` (the last valid
`--status` fields, or null). A failed sample preserves the previous status and time;
clients must mark it stale when disconnected or older than ten seconds. Missing stream
heartbeats for five seconds also makes the observation stale. Connection loss never means
playback completed. `telemetry_connected` is also an additive field on `--status`.

A matching cached daemon terminal reason clears detached cast presence without a receiver
query; disconnected or unclassified idle does not clear it (ADR 0061).

Receiver queries are opt-in: write `{"observe":true}\n` to stdin while the panel is open,
and `{"observe":false}\n` when closed. Queries run at most once per three seconds, with
at most one in flight. Closing interest does not cancel an already running request. Input
must be newline-delimited JSON, with a Boolean `observe`, bounded to 4096 buffered bytes.
Malformed input exits 2. EOF, Ctrl-C or closed stdout ends only observation, without
STOP, media LOAD, delivery cleanup or ownership transfer. A client reconnects by starting
a new watcher and consumes its fresh initial snapshot; sequence numbers are per process.

Every `--json` command except `--watch` runs in the per-user session owner (ADR 0064); the
command line prints what it emits, and killing that process does not stop the command. When
the owner cannot be reached the result is `ok:false, error:"owner_unavailable"` (exit 1);
there is no in-process fallback. `--doctor` reports whether an owner is running.

For lifecycle commands append `--session-id ID` from the displayed snapshot (`--device IP`
is an optional extra check on a cast; the id alone names the session, cast or local).
An absent/replaced session or mismatched device returns `ok:false, error:"session_changed"`
before dispatch, and again if the session is replaced while the command runs.
`--seek-by` resolves the target where the position is known and returns it as `seek`. The guard requires a lifecycle action and is best-effort across processes,
not an atomic transaction with the receiver. Discard command responses if the displayed
session changed while awaiting the result. `ok:true` acknowledges backend acceptance;
subsequent telemetry describes the observed effect. Existing unguarded CLI commands remain
compatible. See ADR 0057.

### Fire-and-return vs `--follow`

`--json --history` returns `action: "history"`, up to 30 resumable `entries` (newest
first) and `cast_session` (`{title, device}` or `null`). Entries contain only title,
type, season/episode, position/duration and `next`: a completed series episode is
marked `next` without fetching its successor. The actual continue command resolves
that successor. Presence includes confirmed interactive casts and works with history
disabled. Followed presence ends with its owner; detached presence expires after six
hours or is cleared by a successful stop. See ADR 0054.

- Default cast is **fire-and-return** (`--no-follow`): returns when the receiver has media.
  Prefer `--stop` later so position is persisted; `-c` also probes the receiver once.
- `--follow` holds until end and emits JSONL events:
  `{"action":"cast","event":"started|playing|paused|ended|failed|disconnected", ...}` with
  `position`/`duration` on playing/ended/disconnected. Read until `ended` or `failed`.
  **`disconnected` ≠ `ended`**: telemetry lost; receiver may still play.
  Bridge `ended` events carry `end_reason: finished|stopped|interrupted`; only a confirmed
  `finished` may advance an episode. An unclassified idle event from an older daemon is
  `disconnected`. Followed HLS keeps its detached server alive when observation disconnects.

Local `--local` **blocks** until mpv closes (opens a window). For non-blocking local, run in
the background. Series default to **S01E01** when season/episode omitted; no auto-binge in
headless.

## Success shape (`ok: true`)

Common fields:

| Field                                                | Meaning                                                                                                                                                      |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `action`                                             | `cast` \| `play` \| `probe` \| `episodes` \| `explain` \| lifecycle (`stop`/`status`/`pause`/`resume`/`seek`/`volume`) \| `forget_dead` \| `forget_breakers` |
| `title`                                              | Display title                                                                                                                                                |
| `device`                                             | Cast device (when casting)                                                                                                                                   |
| `stream`                                             | Descriptive pick (`resolution`, `codec`, `codec_source`, `size_gb`, …) — **no URL**. `codec_source` is `probed` when this url was already ffprobed (LAN proxy / remux / cast vet); otherwise `release_name` (the name parse, which can lie — ADR 0051). Cache-only: reporting never starts a probe. `--json --explain` rows (`pick` / `playable` / `excluded`) also carry `codec_source` (`explain._row_data`). |
| `quality`                                            | Requested filter (`null` = none/Auto)                                                                                                                        |
| `available_resolutions`                              | Tiers on offer                                                                                                                                               |
| `audio_lang` / `available_audio` / `audio_verified`  | Dub played and alternatives                                                                                                                                  |
| `duration_verified`                                  | `true` if runtime check passed; `null` if not checkable                                                                                                      |
| `reencoded`                                          | Tier-2 remux used                                                                                                                                            |
| `delivery` | How it reached the screen: `live` (Tier-2 live HLS-TS, ADR 0039: starts in seconds, stereo AAC; ADR 0044: `ok: true` only after PLAYING/PAUSED/BUFFERING, dual-layer DV → `file`), `file` (complete remux), `lan` (ADR 0045: remote url Range-served from the host; default for a debrid http url), `direct` (WAN url handed to the TV — `cast_lan_proxy` off, or already-local), `mirror`, `local` |
| `selection`                                          | Title pick: `exact` \| `year` \| `first`                                                                                                                     |
| `subtitles` / `subtitles_match` / `subtitles_offset` | Sub lang and evidence tier                                                                                                                                   |
| `volume` / `muted` / `notice`                        | Cast audio state. `audio_lang` is the dub that started. When the preferred language would need a full-file remux and a direct MP4/WebM exists in a later `audio_langs` entry, headless starts that direct cast and `notice` says why (ADR 0035). `--audio-lang` does not take this shortcut. |
| `notices` | Domain notices of this run (ADR 0037) — what stderr says, as `[{text, code, level}]`, on every result and error object (not on `--follow` event lines). `code` is stable when set: `p2p_blocked`, `p2p_no_vpn`, `audio_lang_absent`, `remux_failed`, `subs_not_delivered`, `subs_unverified` (the track is a language guess, sync unchecked), `volume_zero`, `receiver_app_ignored` (catt cannot launch `cast_receiver_app_id`); `""` = informational. Note: `volume` in JSON is the Cast level 0–1; `volume_percent` is the rounded 0–100 CLI/catt percent. `--volume N` takes that percent. `volume_control_type: master` = device master (this Philips DMR also reports `volume_step_interval: null`). catt may quantize (14→13). TV OSD is a **different** scale — no conversion factor until an OSD photo table exists (ADR 0045). |

`--status` adds `player_state`, `position`, `duration`, `active_tracks`, `receiver_error`,
plus `volume_percent`, `volume_control_type`, `volume_step_interval`, `app_id`,
`content_type`, `stream_type` (ADR 0045; each `null` when catt omitted it). Never
`content_id`. Standalone `--volume N` emits `volume` (0–1) and `volume_percent`.

On a failed live producer, `--status` also includes `delivery_error` (ADR 0053):
`live_source_failed`, `live_source_incomplete`, `live_buffer_limit` or `live_disk_low`.
The field is absent otherwise. It describes host delivery independently of
`receiver_error`; the receiver may still be playing its buffered media. The status query's
`ok` still describes the query. A followed delivery failure prevents episode advancement.

### Subtitle evidence tiers (ADR 0020)

| `subtitles_match` | Meaning                                                                  |
| ----------------- | ------------------------------------------------------------------------ |
| `hash`            | OpenSubtitles moviehash of the exact file                                |
| `audio`           | Native alignment against local/remux media; offset in `subtitles_offset` |
| `lang`            | Language guess only                                                      |
| `embedded`        | The release's own text track, as an HLS rendition on a live cast (ADR 0042); not verified against the audio |

Manual `--sub-offset` / `--sub-fps` always win (engine steps aside). Toggle engine:
`sub_align`, `sub_align_budget_s`.

## Error codes

| `error`                   | Meaning                                                                                                                                                                  | Recovery                                                        |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------- |
| `no_result`               | No title match / empty history; with `--year`, every candidate has another year                                                                                          | Retry spelling; show `years`; `--movies`/`--series`             |
| `no_stream_sources`       | No addon configured                                                                                                                                                      | Enable Torrentio or add manifests                               |
| `no_streams`              | Title ok, catalog empty for it                                                                                                                                           | Wait / other source                                             |
| `id_untranslated`         | Catalog id (`tmdb:`, `kitsu:`, …) has no IMDb `tt` and no stream addon serves the original prefix (ADR 0047). `catalog_id` is the raw id. Never a fabricated `tt`        | Unlock the catalog addon's meta; retry; pick a Cinemeta/`tt` row |
| `no_playable_stream`      | Filters or not-ready urls (e.g. debrid still fetching). `message` carries the reason when nstream knows it — blocked P2P gate, no direct link from the debrid (ADR 0033) | Retry later; lower quality; `--local`; act on the reason        |
| `cast_failed`             | Delivery never started. When `cast_error` is `cast_never_started` **and** `notices` has `cast_unconfirmed`, a library LOAD was sent (poster intact) but playback was not observed | Do **not** recast (a second LOAD wipes metadata). Check `--status` after ~60s; `--stop` if idle |
| `sources_removed`         | All candidates proven 404/410                                                                                                                                            | Do not retry; `--local` or `--forget-dead` if believed back     |
| (slow / missing addon)    | Not an error code — Open circuit breaker (ADR 0027)                                                                                                                      | `--explain` lists Open addons; `--forget-breakers` to reset     |
| `sources_truncated`       | Duration ≪ expected runtime                                                                                                                                              | Other quality/backend; check `expected_runtime_s`               |
| `video_codec_unsupported` | Real codec not castable                                                                                                                                                  | `--local` or other quality                                      |
| `remux_infeasible`       | The pick needs a host remux (undecodable audio / .mkv) that would be refused (disk, size cap, ffmpeg) and neither the mirror nor a verified direct release can stand in; `reason` says which | Free disk; `--quality 1080`; `--local`; do not retry unchanged |
| `audio_lang_unavailable`  | Requested dub missing                                                                                                                                                    | Show `available_audio`                                          |
| `quality_unavailable`     | Requested res missing                                                                                                                                                    | Show `available_resolutions`                                    |
| `episode_not_found`       | Bad season/episode                                                                                                                                                       | Show `available`                                                |
| `series_completed`        | Past finale on continue/next                                                                                                                                             | Inform user                                                     |
| `device_not_found`        | No cast target                                                                                                                                                           | `catt scan`; `--device`                                         |
| `network`                 | Addon/API failure                                                                                                                                                        | Retry later; `message`                                          |
| `usage`                   | Bad flag combo                                                                                                                                                           | Fix command                                                     |
| `config`                  | Config/token problem (some paths)                                                                                                                                        | `nstream --settings`; stderr                                    |

Argument/config errors emit one JSON object and exit non-zero. Local playback failure
uses `player_missing` or `player_failed`; interruption emits `cancelled` and exits 130.
Ordinary commands emit one result object; existing `--cast --follow` keeps its JSONL
events followed by the final result. Backend event fields are scrubbed for URLs/tokens.

`nstream --json --doctor` reports required/optional local tools, config validity and
permissions. It runs before config loading/onboarding and does not change permissions,
start playback, or contact a provider. Its `network_tested` and `playback_tested` fields
are false by design. See [verification](verification.md).

## Stream sources (config only)

No `--addon` CLI flag. Headless uses `~/.config/nstream/config.json`:

- Built-in Torrentio when `torrentio_enabled`
- Extra manifests in `addons`
- `playback_backend` selects debrid / local / auto / native

Do not paste third-party manifest URLs that embed secrets into logs or chat.

## Scripting example

```sh
nstream --json --cast --device "TV" --quality 1080 --sub-lang ita "Dune" \
  | jq '{ok, title, action, audio_lang, reencoded, stream}'
```

## Related

- Ranking: [selection.md](selection.md)
- Cast delivery: [user/cast.md](user/cast.md)
- ADR 0021, 0029, 0030, 0031
