"""Centralized TUI design system: terminal capability detection, the colour palette,
the glyph set (Nerd Font with a portable fallback), the fzf colour theme, ANSI helpers,
progress bars, and the small-terminal layout breakpoints.

Sits near the top of the import graph (only `util`/`config` + stdlib) so both `picker`
and the `preview` subcommand can share one source of truth without an import cycle. It
is pure presentation + detection — it must never import `api`, `picker`, `cli`,
`quality`, or `caster`.
"""

from __future__ import annotations

import contextlib
import enum
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import tui_output, util
from .config import Config

_CACHE_VERSION = 2  # v2: added the NO_COLOR-driven `color` capability

# Terminals we treat as sixel-capable (sixel support isn't reliably env-detectable, so
# this is an allowlist; NSTREAM_IMAGE_PROTO / image_mode let users override either way).
_SIXEL_TERMS = {"foot", "foot-extra", "contour", "yaft-256color"}
_SIXEL_TERM_PROGS = {"WezTerm"}


class ImageProto(enum.Enum):
    """How (and whether) poster thumbnails can be drawn in the fzf preview pane.

    All non-NONE protocols render *through* chafa (which emits the right escapes), so
    they collapse to NONE when chafa is absent. SYMBOLS = ANSI half-blocks, the always-
    safe fallback on any 256/truecolor terminal."""

    NONE = "none"
    SYMBOLS = "symbols"
    SIXEL = "sixel"
    KITTY = "kitty"
    ITERM = "iterm"


@dataclass(frozen=True)
class Caps:
    nerd_font: bool = False
    truecolor: bool = False
    image_proto: ImageProto = ImageProto.NONE
    has_chafa: bool = False
    color: bool = True  # False when NO_COLOR is set (no-color.org): no ANSI colour


# --- capability detection (cached, mirrors quality.detect_caps) -------------


def _cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "nstream" / "uicaps.json"


def _signature(cfg: Config | None) -> str:
    """Environment + config inputs that determine caps; a change re-triggers detection."""
    env = os.environ
    return "|".join(
        [
            env.get("TERM", ""),
            env.get("COLORTERM", ""),
            env.get("TERM_PROGRAM", ""),
            env.get("KITTY_WINDOW_ID", ""),
            env.get("LC_TERMINAL", ""),
            env.get("NSTREAM_IMAGE_PROTO", ""),
            env.get("NSTREAM_NERD_FONT", ""),
            # Presence (even empty) disables colour, so hash presence, not the value.
            "1" if "NO_COLOR" in env else "0",
            "1" if shutil.which("chafa") else "0",
            cfg.nerd_font if cfg else "auto",
            cfg.image_mode if cfg else "auto",
        ]
    )


def _resolve_nerd(cfg: Config | None) -> bool:
    pref = cfg.nerd_font if cfg else "auto"
    if pref == "on":
        return True
    if pref == "off":
        return False
    # Nerd Font presence can't be probed; opt in via env, otherwise portable unicode.
    return bool(os.environ.get("NSTREAM_NERD_FONT"))


def _resolve_proto(cfg: Config | None) -> ImageProto:
    env = os.environ
    if cfg and cfg.image_mode == "off":
        return ImageProto.NONE
    forced = env.get("NSTREAM_IMAGE_PROTO", "").strip().lower()
    if forced:
        with contextlib.suppress(ValueError):
            return ImageProto(forced)
    term = env.get("TERM", "")
    term_prog = env.get("TERM_PROGRAM", "")
    if term == "xterm-kitty" or env.get("KITTY_WINDOW_ID"):
        # kitty graphics misbehave inside fzf's scrolling preview pane → use half-blocks
        # unless the user explicitly forces kitty via NSTREAM_IMAGE_PROTO (handled above).
        return ImageProto.SYMBOLS
    if term_prog == "iTerm.app" or env.get("LC_TERMINAL") == "iTerm2":
        return ImageProto.ITERM
    if "sixel" in term or term in _SIXEL_TERMS or term_prog in _SIXEL_TERM_PROGS:
        return ImageProto.SIXEL
    return ImageProto.SYMBOLS


def _detect(cfg: Config | None) -> Caps:
    has_chafa = shutil.which("chafa") is not None
    proto = _resolve_proto(cfg)
    if not has_chafa:  # every protocol needs chafa to emit the escapes
        proto = ImageProto.NONE
    return Caps(
        nerd_font=_resolve_nerd(cfg),
        truecolor=os.environ.get("COLORTERM") in {"truecolor", "24bit"},
        image_proto=proto,
        has_chafa=has_chafa,
        # no-color.org: NO_COLOR present (any value) disables ANSI colour entirely.
        # Affects colour only — glyphs, layout, and poster images are unchanged.
        color="NO_COLOR" not in os.environ,
    )


def detect_caps(cfg: Config | None = None, *, use_cache: bool = True) -> Caps:
    """Detect terminal capabilities (Nerd Font, truecolor, image protocol, chafa),
    cached on disk and keyed by a signature of the relevant env + config so a terminal
    or setting change re-detects. Best-effort: cache failures never raise."""
    path = _cache_path()
    sig = _signature(cfg)
    if use_cache:
        data = util.load_json(path, {})
        with contextlib.suppress(KeyError, TypeError, ValueError):
            if data.get("version") == _CACHE_VERSION and data.get("sig") == sig:
                return Caps(
                    nerd_font=bool(data["nerd_font"]),
                    truecolor=bool(data["truecolor"]),
                    image_proto=ImageProto(data["image_proto"]),
                    has_chafa=bool(data["has_chafa"]),
                    color=bool(data["color"]),
                )

    caps = _detect(cfg)
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": _CACHE_VERSION,
                    "sig": sig,
                    "nerd_font": caps.nerd_font,
                    "truecolor": caps.truecolor,
                    "image_proto": caps.image_proto.value,
                    "has_chafa": caps.has_chafa,
                    "color": caps.color,
                }
            )
        )
    return caps


def clear_caps_cache() -> None:
    """Remove the caps cache (used by tests and a settings change)."""
    with contextlib.suppress(OSError):
        _cache_path().unlink()


_active: Caps | None = None


def set_active_caps(caps: Caps) -> None:
    """Pin the caps resolved (with config) once per run, so the picker and label builders
    share them without re-detecting (and without thrashing the cfg-aware disk cache)."""
    global _active
    _active = caps


def active_caps() -> Caps:
    """The caps pinned by `set_active_caps`, or a config-less detection as a fallback."""
    return _active if _active is not None else detect_caps()


# C0 control chars (minus \t and \n, which label builders handle explicitly) + DEL.
# ESC (0x1b) is the one that matters: it opens ANSI/OSC sequences.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def sanitize(text: str) -> str:
    """Strip terminal control characters from untrusted display text. Release names are
    attacker-chosen (anyone can name a torrent): an embedded OSC/CSI sequence would be
    interpreted by the terminal via fzf --ansi or the --explain output (title spoofing,
    OSC 52 clipboard writes). JSON output doesn't need this — json.dumps escapes them."""
    return _CONTROL.sub("", text)


# --- glyphs -----------------------------------------------------------------


@dataclass(frozen=True)
class Glyphs:
    star: str
    play: str
    movie: str
    series: str
    search: str
    fire: str
    new: str
    gear: str
    cast: str
    warn: str
    cached: str
    audio: str
    subs: str
    globe: str
    tv: str
    fail: str
    down: str
    clock: str
    calendar: str
    people: str
    folder: str
    add: str
    bar_full: str
    bar_empty: str


# Nerd Font variant uses classic FontAwesome codepoints present in every patched font.
NERD = Glyphs(
    star="",
    play="",
    movie="",
    series="",
    search="",
    fire="",
    new="",
    gear="",
    cast="",
    warn="",
    cached="",
    audio="",
    subs="",
    globe="",
    tv="",
    fail="",
    down="",
    clock="",
    calendar="",
    people="",
    folder="",
    add="",
    bar_full="█",
    bar_empty="░",
)

# Portable symbols occupy one cell and need no emoji or patched font.
PORTABLE = Glyphs(
    star="★",
    play="▶",
    movie="▣",
    series="▤",
    search="⌕",
    fire="↑",
    new="+",
    gear="⚙",
    cast="⇢",
    warn="⚠",
    cached="✓",
    audio="♪",
    subs="≡",
    globe="◎",
    tv="▤",
    fail="✗",
    down="↓",
    clock="◷",
    calendar="□",
    people="♟",
    folder="▸",
    add="+",
    bar_full="█",
    bar_empty="░",
)


def glyphs(caps: Caps) -> Glyphs:
    return NERD if caps.nerd_font else PORTABLE


def g() -> Glyphs:
    """Glyph set for the active caps — the one-call helper for non-TUI modules
    (engine/remux/caster/…) that only need a glyph in a printed message."""
    return glyphs(active_caps())


# --- colour palette + fzf theme ---------------------------------------------


@dataclass(frozen=True)
class Palette:
    """SGR parameter strings (the bit between ESC[ and m) for the accent colours."""

    accent: str  # terminal cyan
    secondary: str  # bright text
    dim: str  # muted grey
    good: str  # green
    warn: str  # amber


_TRUECOLOR = Palette(accent="36", secondary="1", dim="90", good="32", warn="33")
_256 = _TRUECOLOR
# NO_COLOR: empty SGR strings make `ansi()` a no-op everywhere.
_MONO = Palette(accent="", secondary="", dim="", good="", warn="")


def palette(caps: Caps) -> Palette:
    if not caps.color:
        return _MONO
    return _TRUECOLOR if caps.truecolor else _256


# ANSI palette indices follow the terminal theme; default foreground/background are inherited.
_FZF_COLOR_SPEC = (
    "fg:-1,bg:-1,gutter:-1,hl:6,fg+:reverse,bg+:-1,hl+:reverse,"
    "pointer:6,marker:2,prompt:6,header:8,info:8,border:8,spinner:6,query:-1"
)


def fzf_color_arg(caps: Caps) -> list[str]:
    """The `--color` flag pair inheriting the terminal palette. `caps` is
    accepted for symmetry/future tuning; the hex spec works on any colour depth.
    Under NO_COLOR, fzf's built-in monochrome theme (`bw`) replaces it."""
    return ["--color", _FZF_COLOR_SPEC if caps.color else "bw"]


def ansi(text: str, sgr: str) -> str:
    """Wrap `text` in an SGR escape (no-op if `sgr` is empty). Used only in the visible
    label field — never in the hidden index/preview fields fzf splits on."""
    return f"\x1b[{sgr}m{text}\x1b[0m" if sgr else text


def progress_bar(position: float, duration: float, *, width: int, caps: Caps) -> str:
    """A `████░░░░` bar `width` cells wide; empty string when duration is unknown."""
    if duration <= 0 or width <= 0:
        return ""
    g = glyphs(caps)
    frac = max(0.0, min(position / duration, 1.0))
    filled = round(frac * width)
    return g.bar_full * filled + g.bar_empty * (width - filled)


# --- status / progress lines (stderr, TUI-facing) ---------------------------

# kind → Glyphs field name. Unknown kinds fall back to play (generic activity).
_STATUS_GLYPH = {
    "info": "play",
    "play": "play",
    "warn": "warn",
    "fail": "fail",
    "search": "search",
    "cast": "cast",
    "tv": "tv",
    "globe": "globe",
    "audio": "audio",
    "subs": "subs",
}


def status(msg: str, *, kind: str = "info", activity: str | None = None) -> None:
    """One-shot status line on stderr: glyph + message. Readable without colour
    (glyph carries the kind; text is the state — never colour-only semantics)."""
    activity = activity or {
        "audio": "audio",
        "subs": "subs",
        "tv": "playback",
        "cast": "playback",
    }.get(kind, "activity")
    state = kind if kind in {"warn", "fail"} else "working"
    if tui_output.publish(tui_output.Update(activity, msg, state)):
        if kind in {"warn", "fail"}:
            tui_output.detail(msg, warning=True)
        return
    g = glyphs(active_caps())
    icon = getattr(g, _STATUS_GLYPH.get(kind, "play"), g.play)
    print(f"{icon} {msg}", file=sys.stderr)


def status_detail(msg: str) -> None:
    """Secondary stderr line under a `status` banner (filter notices, hints).
    No glyph prefix — indented middle-dot so it reads as a child of the phase above,
    never as a hard `nstream:` error."""
    if tui_output.detail(msg):
        # Keep the count visible; the full filter reasons remain in Details.
        summary = msg.split(" (", 1)[0]
        tui_output.publish(tui_output.Update("activity", summary, "done"))
        return
    print(f"  · {msg}", file=sys.stderr)


def message(msg: str) -> None:
    """Coordinate legacy free-form stderr lines with an active interactive panel."""
    if not tui_output.detail(msg, warning=True):
        print(msg, file=sys.stderr)


def activity(key: str, text: str, *, state: str = "working") -> bool:
    """Optional structured metadata for an interactive panel; silent in headless mode.
    True when a panel took it, so a caller can skip the stderr line saying the same."""
    return tui_output.publish(tui_output.Update(key, text, state))


def progress(
    msg: str,
    *,
    activity: str = "activity",
    completed: float | None = None,
    total: float | None = None,
) -> None:
    """In-place progress line (`\\r`) on a tty stderr; plain newline when not a tty
    so pipes/logs still see updates without control junk. Erases to EOL so a shorter
    update doesn't leave tails of a longer previous line."""
    if tui_output.publish(tui_output.Update(activity, msg, "working", completed, total)):
        return
    if sys.stderr.isatty():
        print(f"\r{msg}\x1b[K", end="", file=sys.stderr, flush=True)
    else:
        print(msg, file=sys.stderr)


def progress_done(msg: str = "", *, activity: str = "activity") -> None:
    """Finish a `progress` line: overwrite with `msg` (or just advance) on a tty.
    Uses CSI erase-to-EOL instead of space-padding so no trailing blanks remain."""
    if tui_output.publish(tui_output.Update(activity, msg or "Pronto", "done")):
        return
    if sys.stderr.isatty():
        if msg:
            print(f"\r{msg}\x1b[K", file=sys.stderr)
        else:
            print("\r\x1b[K", end="", file=sys.stderr)
            print("", file=sys.stderr)
    elif msg:
        print(msg, file=sys.stderr)


def cast_live(device: str, *, follow: bool = False, title: str = "") -> None:
    """Single 'on air' line for an active cast. Omits the title when the play session
    already printed it as the banner (pass `title` for Alt-C / standalone paths)."""
    if tui_output.publish(tui_output.Update("playback", "Attendo conferma dal ricevitore…")):
        return  # the frontend's started event, not a successful LOAD command, confirms playback
    dest = f"{title} → {device}" if title else f"→ {device}"
    if follow:
        status(f"in onda {dest}  ·  Ctrl-C: esci dal follow", kind="tv")
    else:
        status(f"in onda {dest}", kind="tv")


def key_hint(*parts: str) -> str:
    """Join keybinding discoverability fragments with a middle-dot separator
    (`Tab: …  ·  Alt-C: …`). Empty parts are dropped."""
    return "  ·  ".join(p for p in parts if p)


# --- small-terminal layout --------------------------------------------------


@dataclass(frozen=True)
class Layout:
    preview_window: str  # the exact --preview-window value
    show_poster: bool
    text_width: int  # advisory wrap width (the preview process re-reads the real dims)


def layout_for(cols: int, lines: int, caps: Caps) -> Layout:
    """Pick the preview placement, poster on/off, and text width for the current
    terminal size. Narrow terminals drop the poster and split vertically; tiny ones
    hide the preview entirely (still toggleable with ctrl-/)."""
    can_image = caps.image_proto is not ImageProto.NONE
    if lines < 20 or cols < 50:
        return Layout("hidden", False, max(20, cols - 4))
    if cols < 80:
        return Layout("down:45%:wrap", False, max(20, cols - 4))
    if cols < 100:
        return Layout("right:45%:wrap", can_image, max(24, int(cols * 0.55) - 4))
    return Layout("right:50%:wrap", can_image, max(28, cols // 2 - 4))
