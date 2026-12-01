"""Read-only local installation diagnostics; no network or backend launches."""

from __future__ import annotations

import os
import shutil
import stat
import sys

from . import __version__, bridge, log, mirror, remux, session_client
from .config import ConfigError, config_path, load


def inspect() -> dict:
    checks: list[dict] = []
    for name in ("mpv", "fzf", "ffmpeg", "ffprobe", "catt", "chafa", "vainfo"):
        checks.append(
            {
                "name": name,
                "required": name in ("mpv", "fzf"),
                "status": "ok" if shutil.which(name) else "missing",
            }
        )
    # Use the same discovery as playback (override, PATH, historical build tree).
    checks.append(
        {"name": "castbridge", "required": False,
         "status": "ok" if bridge.bridge_available() else "missing"}
    )  # fmt: skip
    # Not required, but its absence silently disables the mirror fallbacks for huge or
    # .mkv remuxes (ADR 0015/0022), so name the reason.
    why = mirror.unavailable_reason()
    mirror_check = {"name": "mirror", "required": False, "status": "missing" if why else "ok"}
    if why:
        mirror_check["detail"] = why
    checks.append(mirror_check)
    live_why = "configurazione non disponibile"
    try:
        cfg = load(secure_permissions=False)
        live_why = remux.live_requirement_refusal(cfg)
        private = stat.S_IMODE(config_path().stat().st_mode) & 0o077 == 0
        status = "ok" if private else "permissions"
    except (ConfigError, OSError, TypeError, ValueError):
        status = "invalid_or_missing"
    live_check = {"name": "cast_live", "required": False, "status": "missing" if live_why else "ok"}
    if live_why:
        live_check["detail"] = live_why
    else:
        live_check["detail"] = "requisiti locali presenti; sorgente e TV non verificate"
    checks.append(live_check)
    checks.append({"name": "config", "required": True, "status": status})
    # The session owner starts on demand and exits when idle (ADR 0064): not running is
    # normal, so it is a fact of the report, not a check. Read without starting one.
    owner = session_client.peek()
    return {
        "ok": all(c["status"] == "ok" for c in checks if c["required"]),
        "action": "doctor",
        "version": __version__,
        "python": sys.version.split()[0],
        "checks": checks,
        "session": os.environ.get("XDG_SESSION_TYPE", "unknown"),
        "session_owner": {"running": True, "sessions": len(owner["sessions"])}
        if owner
        else {"running": False},
        "p2p_privacy": "interface detection is heuristic; routing and leak protection unverified",
        "network_tested": False,
        "playback_tested": False,
    }


def run(*, json_mode: bool = False) -> int:
    report = inspect()
    if json_mode:
        log.emit_json(report)
    else:
        print(f"nstream {report['version']} — diagnostica locale")
        for check in report["checks"]:
            detail = f" ({check['detail']})" if check.get("detail") else ""
            print(f"{check['name']}: {check['status']}{detail}")
        owner = report["session_owner"]
        print(
            f"session owner: attivo ({owner['sessions']} sessioni)"
            if owner["running"]
            else "session owner: a riposo (parte a richiesta)"
        )
        print("Rete, protezione VPN e riproduzione non verificate.")
    return 0 if report["ok"] else 1
