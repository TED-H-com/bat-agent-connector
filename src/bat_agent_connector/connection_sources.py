"""Versioned, read-only BAT source policy for the current authorized account.

Admission is the common Python/native subset. Existing Python references retain
their historical decoding rules until supported BAT writers can be audited.
No migration, key rewriting, alternate-account search or encrypted-store fallback.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Literal

from ._private_files import open_private

BAT_SOURCE_POLICY = 1
BAT_IDENTIFIER = "org.tonyq.better-agent-terminal"
DEFAULT_BAT_PROFILES_DIR = f"~/.local/share/{BAT_IDENTIFIER}/profiles"
STORE_BOUND = 1024 * 1024
TOKEN_BOUND = 64 * 1024
PROFILE_BOUND = 200
TokenState = Literal["available", "encrypted", "unavailable", "unsupported"]


class TokenMode(Enum):
    ADMISSION = "admission"
    LEGACY_RUNTIME = "legacy_python_runtime"


class SourceUnavailable(ValueError):
    """Only a fixed reason code; never a path or exception containing secrets."""


def _directory(path: Path) -> bool:
    try:
        metadata = path.stat()
        if not stat.S_ISDIR(metadata.st_mode):
            raise SourceUnavailable("DATA_DIRECTORY_INVALID")
        # stat alone can succeed for a directory whose contents cannot be read.
        with os.scandir(path):
            pass
        return True
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        raise SourceUnavailable("DATA_DIRECTORY_INVALID") from None
    except OSError:
        raise SourceUnavailable("DATA_DIRECTORY_UNREADABLE") from None


def expand_profiles_dir(profiles_dir: str | Path, home: Path) -> Path:
    """Expand the home forms of a configured profiles directory against home."""
    text = str(profiles_dir)
    return home / text[2:] if text.startswith("~/") or text.startswith("~\\") else (
        home if text == "~" else Path(text).expanduser())


def select_profiles_directory(
    profiles_dir: str | Path | None = None, *, platform: str,
    environment: Mapping[str, str], home: Path,
) -> Path:
    """Re-evaluate each call, then let the caller bind the selected source.

    Only an absent Windows data root allows the old-name fallback. A selected
    root with absent profiles/store never redirects to another source. Missing
    paths remain selected (as in Fleet); readers report the missing file later.
    """
    if profiles_dir:
        path = expand_profiles_dir(profiles_dir, home)
    elif platform == "win32":
        roaming = environment.get("APPDATA")
        if not roaming:
            raise SourceUnavailable("DATA_DIRECTORY_UNAVAILABLE")
        root = Path(roaming) / "BetterAgentTerminal"
        if not _directory(root):
            legacy = Path(roaming) / BAT_IDENTIFIER
            if _directory(legacy):
                root = legacy
        path = root / "profiles"
    elif platform == "darwin":
        path = home / "Library/Application Support" / BAT_IDENTIFIER / "profiles"
    else:
        path = home / DEFAULT_BAT_PROFILES_DIR[2:]
    _directory(path)
    return path


@dataclass(frozen=True)
class TokenResult:
    state: TokenState
    reason: str
    token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class TokenStore:
    state: TokenState
    reason: str
    mode: TokenMode
    _tokens: dict = field(default_factory=dict, repr=False)

    def lookup(self, profile_id: str) -> TokenResult:
        if self.state != "available":
            return TokenResult(self.state, self.reason)
        token = self._tokens.get(profile_id)
        if not isinstance(token, str) or not token:
            reason = "TOKEN_MISSING"
            if self.mode is TokenMode.ADMISSION and any(
                key.lower() == profile_id.lower() for key in self._tokens
            ):
                reason = "TOKEN_KEY_MISMATCH" if profile_id not in self._tokens else "TOKEN_INVALID"
            return TokenResult("unavailable", reason)
        if self.mode is TokenMode.ADMISSION:
            try:
                valid = len(token.encode("utf-8")) <= TOKEN_BOUND and "\0" not in token
            except UnicodeError:
                valid = False
            if not valid:
                return TokenResult("unsupported", "TOKEN_INVALID")
        return TokenResult("available", "TOKEN_AVAILABLE", token)


class _AmbiguousStore(ValueError):
    pass


class _ObjectPairs(list):
    """Retain overwritten values until format/Unicode/depth validation finishes."""


def _unique_object(pairs):
    # Match native strict_json's decoded, lowercase collision check at every
    # level. Lookup itself remains exact, including for non-ASCII profile IDs.
    result, seen = {}, set()
    for key, value in pairs:
        folded = key.lower()
        if folded in seen:
            raise _AmbiguousStore
        seen.add(folded)
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError


def _native_json_values(value, depth=0):
    """Admission must also fit serde_json's Unicode, number and nesting limits."""
    if isinstance(value, (dict, list)):
        # serde_json's default recursion budget refuses the 128th container.
        if depth >= 127:
            raise ValueError
        if isinstance(value, _ObjectPairs):
            for key, _ in value:
                key.encode("utf-8")
            values = (child for _, child in value)
        elif isinstance(value, dict):
            for key in value:
                key.encode("utf-8")
            values = value.values()
        else:
            values = value
        for child in values:
            _native_json_values(child, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, (int, float)) and not math.isfinite(value):
        raise ValueError


def _admission_json(contents):
    decoded = json.loads(contents, object_pairs_hook=_ObjectPairs, parse_constant=_invalid_constant)
    # Format wins even when a bad value would be overwritten by a duplicate.
    _native_json_values(decoded)

    def objects(value):
        if isinstance(value, _ObjectPairs):
            return _unique_object((key, objects(child)) for key, child in value)
        if isinstance(value, list):
            return [objects(child) for child in value]
        return value

    return objects(decoded)


def parse_token_store(contents: str, *, mode: TokenMode) -> TokenStore:
    """Decode once; all states/reasons/reprs are free of credential material."""
    strict = mode is TokenMode.ADMISSION

    def decode(value):
        if strict:
            return _admission_json(value)
        return json.loads(value)

    try:
        if len(contents.encode("utf-8")) > STORE_BOUND:
            return TokenStore("unavailable", "TOKEN_STORE_UNREADABLE", mode)
        raw = decode(contents)
        if not isinstance(raw, dict):
            return TokenStore("unsupported", "TOKEN_STORE_FORMAT", mode)
        enc = raw.get("enc")
        encrypted = enc is not False if strict else enc not in (False, None)
        if encrypted:
            return TokenStore("encrypted", "TOKEN_STORE_ENCRYPTED", mode)
        data = raw.get("data")
        if strict and not isinstance(data, str):
            return TokenStore("unsupported", "TOKEN_DATA_NOT_STRING", mode)
        if isinstance(data, str):
            data = decode(data)
        if data is not None and not isinstance(data, dict):
            return TokenStore("unsupported", "TOKEN_STORE_FORMAT", mode)
        tokens = (data or {}).get("tokens")
        if tokens is not None and not isinstance(tokens, dict):
            return TokenStore("unsupported", "TOKEN_STORE_FORMAT", mode)
        return TokenStore("available", "TOKEN_STORE_AVAILABLE", mode, tokens or {})
    except _AmbiguousStore:
        return TokenStore("unsupported", "TOKEN_STORE_AMBIGUOUS", mode)
    except (ValueError, OverflowError, RecursionError):
        return TokenStore("unsupported", "TOKEN_STORE_FORMAT", mode)


def read_token_store_bytes(directory: Path) -> bytes:
    """The token store's raw bytes: one rule for listing, connection and source fingerprints.

    The store must be the current user's private regular file within the bound and
    not a link itself. The folders above it are BAT's and are not checked here, unlike
    the Connector's own private state. Raises ``OSError`` or ``ValueError``.
    """
    fd = open_private(directory / "remote-tokens.enc.json", os.O_RDONLY, max_bytes=STORE_BOUND)
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(STORE_BOUND + 1)
    if len(data) > STORE_BOUND:
        raise ValueError("token store exceeds its size limit")
    return data


def read_token_store(directory: Path, *, mode: TokenMode) -> TokenStore:
    try:
        contents = read_token_store_bytes(directory).decode("utf-8")
    except (OSError, ValueError):
        return TokenStore("unavailable", "TOKEN_STORE_UNREADABLE", mode)
    return parse_token_store(contents, mode=mode)


@dataclass(frozen=True)
class ProfileListing:
    profiles: list[dict]
    reason: str
    skipped: list[dict]


def _profile_text(value, maximum=256):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > maximum or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise ValueError
    return value


def _remote_profile(profile):
    # Import at use time: config itself imports the token policy from this module.
    from .config import normalize_fingerprint

    ident = _profile_text(profile.get("id"))
    host = _profile_text(profile.get("remoteHost"))
    if not host.isascii():
        raise ValueError
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        if ":" not in host:
            raise ValueError
    if not host or "%" in host:
        raise ValueError
    if ":" in host:
        ipaddress.IPv6Address(host)
        url_host = f"[{host}]"
    else:
        if any(c.isspace() or c in "/\\@?#[]" for c in host):
            raise ValueError
        url_host = host
    port = profile.get("remotePort")
    # Retain bounded decimal-string inputs from the existing listing. Never
    # coerce bools/floats or depend on an interpreter's integer digit limit.
    if isinstance(port, str):
        _profile_text(port)
        if port.isascii() and port.isdecimal():
            port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    return {"id": ident, "name": _profile_text(profile.get("name") or ident),
            "endpoint": {"host": host, "port": port, "url": f"wss://{url_host}:{port}/"},
            "fingerprint": normalize_fingerprint(_profile_text(profile.get("remoteFingerprint"), 200)),
            "remote_profile_id": _profile_text(profile.get("remoteProfileId") or "default")}


@dataclass(frozen=True)
class ProfileCatalog:
    """The shared listing plus facts the listing's shared shape does not carry.

    ``ssh_routes`` names listed profiles whose ``sshTarget`` is set; the value
    itself is never read into memory beyond this boolean test.
    """

    listing: ProfileListing
    ssh_routes: frozenset[str] = frozenset()


def ssh_route(profile) -> bool:
    """Whether a raw BAT profile entry sets ``sshTarget``; never returns the value."""
    target = profile.get("sshTarget")
    return target is not None and not (isinstance(target, str) and not target.strip())


def parse_profile_index(contents: str) -> ProfileListing:
    """Listing choices, not the Kit's strict reviewed-copy drift validation.

    Additive BAT fields are ignored. Invalid/non-remote entries are skipped with
    fixed diagnostics; all competing IDs are excluded, so order cannot pick one.
    """
    return parse_profile_catalog(contents).listing


def parse_profile_catalog(contents: str) -> ProfileCatalog:
    from .errors import ConfigError

    try:
        if len(contents.encode("utf-8")) > STORE_BOUND:
            raise ValueError
        index = _admission_json(contents)
        profiles = index.get("profiles", [])
        if not isinstance(profiles, list) or len(profiles) > PROFILE_BOUND:
            raise ValueError
    except (ValueError, AttributeError, OverflowError, RecursionError):
        return ProfileCatalog(ProfileListing([], "PROFILE_INDEX_INVALID", []))
    ids: dict[str, int] = {}
    for profile in profiles:
        if isinstance(profile, dict) and isinstance(profile.get("id"), str):
            key = profile["id"].lower()
            ids[key] = ids.get(key, 0) + 1
    result, skipped, routes = [], [], set()
    for entry, profile in enumerate(profiles):
        reason = None
        if not isinstance(profile, dict) or profile.get("type") != "remote":
            reason = "PROFILE_NOT_REMOTE"
        elif isinstance(profile.get("id"), str) and ids[profile["id"].lower()] > 1:
            reason = "PROFILE_ID_AMBIGUOUS"
        else:
            try:
                result.append(_remote_profile(profile))
                if ssh_route(profile):
                    routes.add(result[-1]["id"])
            except (ValueError, TypeError, ConfigError):
                reason = "PROFILE_INCOMPLETE"
        if reason:
            skipped.append({"entry": entry, "reason": reason})
    reason = ("PROFILE_INDEX_PARTIAL" if skipped else "PROFILE_CATALOG_AVAILABLE") if result else "NO_COMPLETE_PROFILES"
    return ProfileCatalog(ProfileListing(result, reason, skipped), frozenset(routes))


def read_profile_index(directory: Path) -> ProfileListing:
    """Admission listing only. Legacy runtime token reads retain their rules."""
    return read_profile_catalog(directory).listing


# Parsed catalogs by index path, reused only while the file's identity is unchanged.
# Parsing a full index under the strict JSON rules costs milliseconds; a host that
# follows its profile reads the index before every connection.
_CATALOGS: dict[str, tuple[tuple, ProfileCatalog]] = {}
_CATALOG_LIMIT = 8


def _identity(metadata) -> tuple:
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)


def read_profile_catalog(directory: Path) -> ProfileCatalog:
    try:
        # Match native's no-descendant-link listing; never relax native admission
        # to follow a linked profiles directory. Source selection itself is unchanged.
        if directory.is_symlink():
            raise ValueError
        path = directory / "index.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > STORE_BOUND:
            raise ValueError
        key = str(path.absolute())
        cached = _CATALOGS.get(key)
        if cached and cached[0] == _identity(path.stat()):
            return cached[1]
        with path.open("rb") as stream:
            identity = _identity(os.fstat(stream.fileno()))
            contents = stream.read(STORE_BOUND + 1)
        if len(contents) > STORE_BOUND:
            raise ValueError
        catalog = parse_profile_catalog(contents.decode("utf-8"))
        if len(_CATALOGS) >= _CATALOG_LIMIT and key not in _CATALOGS:
            _CATALOGS.pop(next(iter(_CATALOGS)))
        _CATALOGS[key] = (identity, catalog)
        return catalog
    except (OSError, ValueError):
        return ProfileCatalog(ProfileListing([], "PROFILE_INDEX_UNAVAILABLE", []))


@dataclass(frozen=True)
class ProfileSource:
    """The application profile a host refers to, and whether it still matches."""

    profile_id: str
    name: str | None
    state: str
    url: str | None = None


# Announces follow_profile on hosts, source on host rows and ssh_route/hosts on profile rows.
PROFILE_FOLLOW_VERSION = 1

# Every state a following host can be refused with: the reader's own reasons
# pass through unchanged, plus the three outcomes of the comparison.
PROFILE_SOURCE_STATES = frozenset({
    "DATA_DIRECTORY_UNAVAILABLE", "DATA_DIRECTORY_INVALID", "DATA_DIRECTORY_UNREADABLE",
    "PROFILE_INDEX_UNAVAILABLE", "PROFILE_INDEX_INVALID",
    "PROFILE_MISSING", "PROFILE_ROUTE_UNSUPPORTED", "PROFILE_DRIFT",
})


def profile_reference(token_ref: str) -> str | None:
    """The application profile ID named by a ``bat-profile:`` token reference."""
    kind, _, ident = token_ref.partition(":")
    return (ident.strip() or None) if kind == "bat-profile" else None


def profile_source(host, *, catalogs: dict | None = None) -> ProfileSource | None:
    """Check the accepted pin and resolve the route, or compare the copied endpoint.

    Returns None for a host whose token does not come from a profile. Read-only:
    the directory is selected as the token reference selects it, and only the
    bounded listing is read. ``catalogs`` lets one request read each directory once.
    """
    from .config import normalize_fingerprint
    from .connection_endpoints import endpoint_address, setup_endpoint
    from .errors import ConfigError

    ident = profile_reference(host.token_ref)
    if ident is None:
        return None
    try:
        directory = select_profiles_directory(host.bat_profiles_dir or None, platform=sys.platform,
                                              environment=os.environ, home=Path.home())
    except SourceUnavailable as error:
        return ProfileSource(ident, None, str(error))
    if catalogs is None:
        catalog = read_profile_catalog(directory)
    elif directory in catalogs:
        catalog = catalogs[directory]
    else:
        catalog = catalogs[directory] = read_profile_catalog(directory)
    listing = catalog.listing
    if listing.reason in {"PROFILE_INDEX_UNAVAILABLE", "PROFILE_INDEX_INVALID"}:
        return ProfileSource(ident, None, listing.reason)
    profile = next((item for item in listing.profiles if item["id"] == ident), None)
    if profile is None:
        return ProfileSource(ident, None, "PROFILE_MISSING")
    if ident in catalog.ssh_routes:
        return ProfileSource(ident, profile["name"], "PROFILE_ROUTE_UNSUPPORTED")
    url = profile["endpoint"]["url"]
    if host.follow_profile:
        try:
            url = setup_endpoint(url)
        except ValueError:
            return ProfileSource(ident, profile["name"], "PROFILE_MISSING")
    try:
        same = (normalize_fingerprint(host.fingerprint) == profile["fingerprint"]
                and (host.follow_profile or endpoint_address(host.url) == endpoint_address(url)))
    except (ValueError, ConfigError):
        same = False
    if not same:
        return ProfileSource(ident, profile["name"], "PROFILE_DRIFT")
    return ProfileSource(ident, profile["name"], "", url if host.follow_profile else None)


def host_source(host, catalogs: dict | None = None, *, local=None) -> dict:
    """Where a configured host's connection comes from, as shown on host rows.

    For a host that refers to a profile but does not follow it, ``state`` is
    information only; nothing is refused.
    """
    source = profile_source(host, catalogs=catalogs)
    if source is None:
        from .local_host import shared_host_url

        url = shared_host_url(host, local)
        return {"kind": "manual", **({"url": url} if url else {})}
    return {"kind": "bat_profile", "profile_id": source.profile_id, "profile_name": source.name,
            "follow": host.follow_profile, "state": source.state, **({"url": source.url} if source.url else {})}
