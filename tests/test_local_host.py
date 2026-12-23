"""Only the application-published connection is readable."""
import json
import os
from pathlib import Path

import pytest

from bat_agent_connector import local_host

PIN = "ABCDEF01" * 8
URL = "wss://127.0.0.1:9876"
DESCRIPTOR = {"schema": 1, "url": URL, "fingerprint": PIN}


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
@pytest.mark.parametrize("variables", ["set", "empty", "unset"])
@pytest.mark.parametrize("old", ["directory", "file", "missing"])
@pytest.mark.parametrize("identifier_exists", [False, True])
def test_data_directory(tmp_path, platform, variables, old, identifier_exists):
    home = tmp_path / "home"
    names = ("APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
    env = {} if variables == "unset" else {
        key: str(tmp_path / key) if variables == "set" else "" for key in names}
    if platform == "win32":
        config = data = tmp_path / "APPDATA"
    elif platform == "darwin":
        config = data = home / "Library/Application Support"
    else:
        config = tmp_path / "XDG_CONFIG_HOME" if variables == "set" else home / ".config"
        data = tmp_path / "XDG_DATA_HOME" if variables == "set" else home / ".local/share"
    earlier = config / "BetterAgentTerminal"
    identifier = data / "org.tonyq.better-agent-terminal"
    config.mkdir(parents=True)
    if old == "directory":
        earlier.mkdir()
    elif old == "file":
        earlier.touch()
    if identifier_exists:
        identifier.mkdir(parents=True)

    def select(profiles=None):
        return local_host.select_data_directory(profiles, platform=platform, environment=env, home=home)

    expected = earlier if old == "directory" else identifier
    if platform == "win32" and variables != "set":
        expected = None
    if platform == "linux" and variables == "empty":
        expected = identifier  # a set XDG_CONFIG_HOME that is not absolute names no earlier directory
    for blank in (None, "", "  "):
        if blank is not None:
            env["BAT_TAURI_DATA_DIR"] = blank
        assert select() == expected
    env["BAT_TAURI_DATA_DIR"] = str(tmp_path / "explicit")
    assert select() == tmp_path / "explicit"
    assert select("~/custom/profiles") == home / "custom"
    assert select(tmp_path / "chosen/profiles") == tmp_path / "chosen"
    assert select(tmp_path / "chosen/other") is None


@pytest.mark.parametrize("profiles,variables,expected", [
    (None, {"BAT_TAURI_DATA_DIR": " {tmp}/explicit\t"}, "{tmp}/explicit"),
    (None, {"BAT_TAURI_DATA_DIR": "explicit"}, None),
    (None, {"XDG_DATA_HOME": "data", "XDG_CONFIG_HOME": "{tmp}/absent"}, "{home}/.local/share/org.tonyq.better-agent-terminal"),
    (None, {"XDG_CONFIG_HOME": "config"}, "{home}/.local/share/org.tonyq.better-agent-terminal"),
    (None, {"XDG_CONFIG_HOME": ""}, "{home}/.local/share/org.tonyq.better-agent-terminal"),
    (None, {}, "{home}/.config/BetterAgentTerminal"),
    ("~other/profiles", {}, "expanded"),
    ("~\\x\\profiles", {}, "expanded"),
    ("relative/profiles", {}, "relative"),
])
def test_data_directory_rules(tmp_path, monkeypatch, profiles, variables, expected):
    home = tmp_path / "home"
    (home / ".config/BetterAgentTerminal").mkdir(parents=True)
    work = tmp_path / "work"
    for name in ("explicit", "data/org.tonyq.better-agent-terminal", "config/BetterAgentTerminal"):
        (work / name).mkdir(parents=True)
    monkeypatch.chdir(work)
    env = {key: value.format(tmp=tmp_path) for key, value in variables.items()}
    if expected == "expanded":
        # The same home forms as the profile rule: "~\\" is the home directory,
        # "~name" expands as Path.expanduser does, an unknown name selects nothing.
        try:
            path = home / profiles[2:] if profiles.startswith("~\\") else Path(profiles).expanduser()
            expected = path.parent if path.name == "profiles" else None
        except RuntimeError:
            expected = None
    elif expected is not None:
        expected = Path(expected.format(tmp=tmp_path, home=home))
    assert local_host.select_data_directory(profiles, platform="linux", environment=env, home=home) == expected


def publish(directory, descriptor=DESCRIPTOR, token=b"test-credential"):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, data in (("local-host.json", json.dumps(descriptor).encode()), ("local-host.token", token)):
        temporary = directory / (name + ".new")
        temporary.write_bytes(data)
        temporary.chmod(0o600)
        temporary.replace(directory / name)


@pytest.mark.parametrize("token", [b"!abcdef~", b"test-credential\n", b"x" * 4096, b"x" * 4096 + b"\n"])
@pytest.mark.parametrize("port", [1, 65535])
def test_valid_files(tmp_path, token, port):
    directory = tmp_path / "bac"
    url = f"wss://127.0.0.1:{port}"
    publish(directory, {**DESCRIPTOR, "url": url}, token)
    metadata = directory / "local-host.json"
    metadata.write_bytes(metadata.read_bytes().ljust(4096))
    result = local_host.read_local_host(tmp_path)
    assert result.code == ""
    assert (result.url, result.fingerprint) == (url, PIN)
    assert result.token_path == directory / "local-host.token"
    assert token.strip().decode() not in repr(result)
    assert (directory / "local-host.token").read_bytes() == token


def test_no_data_directory():
    assert local_host.read_local_host(None).code == "LOCAL_HOST_UNAVAILABLE"


@pytest.mark.parametrize("leaf", ["local-host.json", "local-host.token"])
@pytest.mark.parametrize("problem", ["missing", "symlink", "hardlink", "public", "directory", "fifo"])
def test_unreadable(tmp_path, leaf, problem):
    directory = tmp_path / "bac"
    publish(directory)
    path = directory / leaf
    if problem in ("public", "fifo") and os.name == "nt":
        pytest.skip("POSIX permissions and named pipes")
    if problem == "public":
        path.chmod(0o640)
    elif problem == "hardlink":
        os.link(path, directory / "extra")
    else:
        target = path.rename(directory / "original")
        if problem == "symlink":
            path.symlink_to(target)
        elif problem == "directory":
            path.mkdir()
        elif problem == "fifo":
            os.mkfifo(path, 0o600)
    result = local_host.read_local_host(tmp_path)
    if leaf.endswith("token"):
        assert result.code == "LOCAL_HOST_TOKEN_UNREADABLE"
        assert (result.url, result.fingerprint) == (URL, PIN)
    else:
        assert result.code == ("LOCAL_HOST_UNAVAILABLE" if problem == "missing" else "LOCAL_HOST_INVALID")
        assert result.url is result.fingerprint is None


@pytest.mark.parametrize("contents", [
    b"{", b"\xff", b"[]", b"{}", b'{"schema":1,' + json.dumps(DESCRIPTOR).encode()[1:],
    json.dumps(DESCRIPTOR).encode().ljust(4097),
    *[json.dumps({**DESCRIPTOR, **patch}).encode() for patch in (
        {"extra": 0}, {"schema": True}, {"schema": 2}, {"schema": "1"}, {"schema": 1.0},
        {"url": None}, {"fingerprint": []}, {"fingerprint": PIN.lower()},
        {"fingerprint": ":".join(PIN)}, {"fingerprint": PIN[:-1]}, {"fingerprint": "Z" * 64},
        *({"url": url} for url in (
            "ws://127.0.0.1:1", "wss://localhost:1", "wss://[::1]:1", "wss://127.0.0.2:1",
            "wss://127.0.0.1:0", "wss://127.0.0.1:65536", "wss://127.0.0.1:01",
            "wss://user@127.0.0.1:1", URL + "/", URL + "/path", URL + "?x", URL + "#", URL + "\n")),
    )],
], ids=lambda value: str(value[:60]))
def test_invalid_descriptor(tmp_path, contents):
    publish(tmp_path / "bac")
    (tmp_path / "bac/local-host.json").write_bytes(contents)
    result = local_host.read_local_host(tmp_path)
    assert result.code == "LOCAL_HOST_INVALID"
    assert result.url is result.fingerprint is None


@pytest.mark.parametrize("contents", [b"", b"        ", b"short12", b"x" * 4097, b"x" * 4097 + b"\n",
    b"test data", b"test-credential\r\n", b"test-credential\n\n", b"test-data\x7f", b"test-data\xff"])
def test_invalid_token(tmp_path, contents):
    publish(tmp_path / "bac", token=contents)
    result = local_host.read_local_host(tmp_path)
    assert result.code == "LOCAL_HOST_TOKEN_UNREADABLE"
    assert (result.url, result.fingerprint) == (URL, PIN)
