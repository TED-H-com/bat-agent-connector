"""Read the connection explicitly shared by the local terminal application."""
from __future__ import annotations

import hashlib
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import platform_files
from .config import HostConfig, normalize_fingerprint
from .connection_endpoints import setup_endpoint
from .connection_sources import BAT_IDENTIFIER, _admission_json, expand_profiles_dir
from .errors import ConfigError

_SHARED_DIR = "bac"
_CREDENTIAL_FILE = "local-host.token"


def select_data_directory(
    profiles_dir: str | Path | None = None, *, platform: str,
    environment: Mapping[str, str], home: Path,
) -> Path | None:
    """Follow the application's order independently of saved profile references."""
    if profiles_dir:
        if Path(profiles_dir).name != "profiles":
            return None
        try:
            return expand_profiles_dir(profiles_dir, home).parent
        except RuntimeError:  # an unknown ~name
            return None
    override = environment.get("BAT_TAURI_DATA_DIR", "").strip()
    if override:
        # The application resolves a relative value against its own working directory.
        return Path(override) if Path(override).is_absolute() else None
    if platform == "win32":
        if not environment.get("APPDATA"):
            return None
        config = data = Path(environment["APPDATA"])
    elif platform == "darwin":
        config = data = home / "Library/Application Support"
    else:
        # A set XDG_CONFIG_HOME is taken as is; one that is not absolute names no earlier directory.
        config_home = environment.get("XDG_CONFIG_HOME")
        config = home / ".config" if config_home is None else (
            Path(config_home) if Path(config_home).is_absolute() else None)
        data_home = Path(environment.get("XDG_DATA_HOME", ""))
        data = data_home if data_home.is_absolute() else home / ".local/share"
    earlier = config / "BetterAgentTerminal" if config is not None else None
    try:
        return earlier if earlier is not None and earlier.is_dir() else data / BAT_IDENTIFIER
    except OSError:
        return None


@dataclass(frozen=True)
class LocalHost:
    code: str
    token_path: Path | None
    url: str | None = None
    fingerprint: str | None = None
    snapshot: dict[str, str] | None = None

    @property
    def token_ref(self) -> str | None:
        return f"file:{self.token_path}" if self.token_path else None


def _read(path: Path, limit: int) -> bytes:
    # Refuse a special file that is already here without opening it. read_private
    # opens without waiting and checks the opened file, for one swapped in meanwhile.
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError
    return platform_files.read_private(path, max_bytes=limit)


def read_local_host(directory: Path | None, *, credential_digest: Callable[[bytes], str] | None = None) -> LocalHost:
    """Keep the selected path and valid public metadata even on a later refusal."""
    if directory is None:
        return LocalHost("LOCAL_HOST_UNAVAILABLE", None)
    shared = directory.absolute() / _SHARED_DIR
    path = shared / _CREDENTIAL_FILE
    try:
        raw = _read(shared / "local-host.json", 4096)
        value = _admission_json(raw.decode("utf-8"))
        if not isinstance(value, dict) or set(value) != {"schema", "url", "fingerprint"}:
            raise ValueError
        url, pin = value["url"], value["fingerprint"]
        if (type(value["schema"]) is not int or value["schema"] != 1
                or not isinstance(url, str) or not re.fullmatch(r"wss://127\.0\.0\.1:[1-9][0-9]{0,4}", url)
                or int(url.rsplit(":", 1)[1]) > 65535
                or not isinstance(pin, str) or not re.fullmatch(r"[0-9A-F]{64}", pin)):
            raise ValueError
    except FileNotFoundError:
        return LocalHost("LOCAL_HOST_UNAVAILABLE", path)
    except (OSError, ValueError, OverflowError, RecursionError):
        return LocalHost("LOCAL_HOST_INVALID", path)
    try:
        token = _read(path, 4097)
        if not re.fullmatch(rb"[!-~]{8,4096}\n?", token):
            raise ValueError
    except (OSError, ValueError):
        return LocalHost("LOCAL_HOST_TOKEN_UNREADABLE", path, url, pin)
    snapshot = None
    if credential_digest:
        snapshot = {"directory": hashlib.sha256(bytes(shared)).hexdigest(),
                    "descriptor": hashlib.sha256(raw).hexdigest(), "credential": credential_digest(token)}
    return LocalHost("", path, url, pin, snapshot)


def shared_host_url(host: HostConfig, local: LocalHost | None = None) -> str | None:
    """Use only the share next to the saved token, even if the application directory changed."""
    kind, _, value = host.token_ref.partition(":")
    if kind != "file":
        return None
    path = Path(value.strip())
    if path.name != _CREDENTIAL_FILE or path.parent.name != _SHARED_DIR:
        return None
    try:
        if local is None or local.token_ref != host.token_ref:
            local = read_local_host(path.expanduser().parent.parent)
        if not local.code and local.fingerprint == normalize_fingerprint(host.fingerprint):
            return setup_endpoint(local.url)
    except (ConfigError, OSError, RuntimeError, ValueError):
        # A failed lookup or validation leaves the saved route in effect.
        return None
    return None
