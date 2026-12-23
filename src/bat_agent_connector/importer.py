"""Generate a hosts.toml from Better Agent Terminal's own profile store.

Reads ``profiles/index.json`` (host, port, pinned fingerprint). Tokens are NOT
copied: each host gets ``token_ref = "bat-profile:<id>"`` which is resolved at
connect time from BAT's ``remote-tokens.enc.json``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path

from .config import (
    DEFAULT_BAT_PROFILES_DIR,
    bat_source_message,
    format_fingerprint,
    normalize_fingerprint,
    parse_config,
)
from .connection_sources import (
    SourceUnavailable,
    TokenMode,
    profile_source,
    read_token_store,
    select_profiles_directory,
    ssh_route,
)
from .errors import ConfigError


def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def _ws_url(host: str, port: int) -> str:
    h = f"[{host}]" if ":" in host and not (host.startswith("[") and host.endswith("]")) else host
    return f"wss://{h}:{port}/"


def _safe_name(s: str) -> str:
    n = re.sub(r"[^A-Za-z0-9_.-]+", "-", s).strip("-.") or "host"
    return n[:64]


def read_bat_profiles(profiles_dir: str | Path = DEFAULT_BAT_PROFILES_DIR) -> list[dict]:
    pdir = Path(profiles_dir).expanduser()
    idx = pdir / "index.json"
    try:
        data = json.loads(idx.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read {idx}: {type(e).__name__}") from None
    out = []
    for p in data.get("profiles") or []:
        if p.get("type") != "remote":
            continue
        if not (p.get("remoteHost") and p.get("remotePort") and p.get("remoteFingerprint")):
            continue
        out.append(
            {
                "id": p["id"],
                "name": p.get("name") or p["id"],
                "host": p["remoteHost"],
                "port": int(p["remotePort"]),
                "fingerprint": normalize_fingerprint(p["remoteFingerprint"]),
                "remote_profile_id": p.get("remoteProfileId") or "default",
                "ssh_route": ssh_route(p),
            }
        )
    return out


def import_source(
    named: str | None, *, platform: str, environment: Mapping[str, str], home: Path,
) -> tuple[Path, str]:
    """The directory to read, and the text the generated file records for it.

    Without a named directory the platform's BAT location is selected, as when a token is
    resolved. The generated file names the directory the profiles were read from, so its token
    references keep reading the same store; on Linux that text is the historical default.
    """
    try:
        directory = select_profiles_directory(named, platform=platform, environment=environment, home=home)
    except SourceUnavailable as error:
        raise ConfigError(bat_source_message(str(error))) from None
    if named:
        return directory, named
    return directory, str(directory) if platform in ("win32", "darwin") else DEFAULT_BAT_PROFILES_DIR


def unresolved_tokens(directory: Path, profiles: list[dict]) -> dict[str, str]:
    """Profile ID -> reason code, for each profile whose token BAT's store cannot supply now."""
    store = read_token_store(directory, mode=TokenMode.LEGACY_RUNTIME)
    return {p["id"]: found.reason for p in profiles if (found := store.lookup(p["id"])).token is None}


def _host_fields(profile: dict) -> dict:
    return {"url": _ws_url(profile["host"], profile["port"]),
            "fingerprint": format_fingerprint(profile["fingerprint"]),
            "token_ref": "bat-profile:" + profile["id"], "profile_id": profile["remote_profile_id"]}


def follow_refusals(directory: Path, profiles: list[dict]) -> dict[str, str]:
    """Check candidates individually before duplicate host names can obscure competing profile IDs."""
    catalogs, refused = {}, {}
    for profile in profiles:
        entry = {**_host_fields(profile), "follow_profile": True, "bat_profiles_dir": str(directory)}
        host = parse_config({"hosts": {"candidate": entry}}).host("candidate")
        source = profile_source(host, catalogs=catalogs)
        if source is None or source.state:
            refused[profile["id"]] = source.state if source else "PROFILE_MISSING"
    return refused


def import_notes(
    directory: Path, available: list[dict], chosen: list[dict], unresolved: dict[str, str], *, follow: bool = False,
    refused: dict[str, str] | None = None,
) -> list[str]:
    """Lines for standard error: what is still missing before the generated hosts can connect."""
    notes = []
    if refused is None:
        refused = {p["id"]: "PROFILE_ROUTE_UNSUPPORTED" for p in chosen if follow and p.get("ssh_route")}
    for code in sorted(set(refused.values())):
        ids = ", ".join(sorted(ident for ident, state in refused.items() if state == code))
        reason = ("with an SSH route cannot be followed yet and were not imported"
                  if code == "PROFILE_ROUTE_UNSUPPORTED" else f"not imported ({code})")
        notes.append(f"note: BAT profiles {reason}: {ids}; import them without --follow to copy their address")
    if not available:
        notes.append(
            f"note: {directory / 'index.json'} has no remote profile with a host, a port and a fingerprint; "
            "local profiles are not imported. Describe the host by hand from examples/hosts.example.toml."
        )
    elif not chosen:
        notes.append("note: --only matched no remote profile; available: " + ", ".join(sorted(p["id"] for p in available)))
    for reason in sorted(set(unresolved.values())):
        ids = ", ".join(sorted(ident for ident, found in unresolved.items() if found == reason))
        notes.append(f"warning: {bat_source_message(reason)} (BAT profiles: {ids})")
    return notes


def render_hosts_toml(
    profiles: list[dict],
    *,
    profiles_dir: str = DEFAULT_BAT_PROFILES_DIR,
    rename: dict[str, str] | None = None,
    only: list[str] | None = None,
    unresolved: dict[str, str] | None = None,
    follow: bool = False,
) -> str:
    """With ``follow``, each host follows its BAT profile and profiles with an SSH route are skipped."""
    rename = rename or {}
    lines = [
        "# Generated by `batc import-bat` from BAT's profiles/index.json.",
        "# Token values are NOT stored here: token_ref points at BAT's own token store.",
        "",
        "[client]",
        'label = "BAT Agent Connector"',
        "",
        "[safety]",
        "audit_preview_chars = 0",
        "write_min_interval_s = 60",
        "max_writes_per_hour = 30",
        "",
        "[bat]",
        f"profiles_dir = {_toml_str(profiles_dir)}",
        "",
    ]
    seen = set()
    for p in profiles:
        if only and p["id"] not in only or follow and p.get("ssh_route"):
            continue
        name = _safe_name(rename.get(p["id"], p["id"]))
        if name in seen:
            raise ConfigError(f"duplicate host name {name!r}; use --rename")
        seen.add(name)
        fields = _host_fields(p)
        lines += [
            f"[hosts.{name}]",
            f"# BAT profile {_toml_str(p['name'])}",
            "url = " + _toml_str(fields["url"]),
            f"fingerprint = {_toml_str(fields['fingerprint'])}",
        ]
        if unresolved and (reason := unresolved.get(p["id"])):
            lines.append(
                f"# {reason}: BAT's token store cannot supply this token now; use \"env:NAME\" or \"file:/path/to/token\"."
            )
        lines += [
            f"token_ref = {_toml_str(fields['token_ref'])}",
            f"profile_id = {_toml_str(fields['profile_id'])}",
            "writes = false",
            *(["follow_profile = true"] if follow else []),
            "",
        ]
    return "\n".join(lines)
