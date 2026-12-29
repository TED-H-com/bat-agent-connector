"""The launcher's self-description and its `batc managed-runtime` form."""
import json
import os
import re
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import pytest

from bat_agent_connector import __version__, installer, updater
from bat_agent_connector import managed_runtime as runtime
from desktop.tests.managed_runtime_assertions import stable_launch

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
OPERATIONS = ("ensure", "serve", "browser", "stop", "resume", "status")


def _run(*args, home, cwd, extra=None):
    env = {key: value for key, value in os.environ.items()
           if key not in ("XDG_DATA_HOME", "LOCALAPPDATA")}
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home / "AppData" / "Local"))
    env.update(extra or {})
    return subprocess.run([sys.executable, "-m", "bat_agent_connector.managed_runtime", *args],  # noqa: S603
                          capture_output=True, text=True, cwd=cwd, env=env, timeout=60, check=False)


def test_describe_prints_one_line_and_leaves_the_file_system_untouched(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    done = _run("describe", home=home, cwd=cwd)
    assert done.returncode == 0, done.stderr
    assert done.stdout.endswith("\n") and done.stdout.count("\n") == 1
    reply = json.loads(done.stdout)
    assert list(reply) == ["protocol", "runtime_version", "features", "data_dir"]
    assert reply["protocol"] == 1 and reply["runtime_version"] == __version__
    # The served Dashboard signs in through the browser session in any webview.
    assert reply["features"] == ["embedded_dashboard", "pm_work_map_v1"]
    environment = {"LOCALAPPDATA": str(home / "AppData" / "Local")}
    assert reply["data_dir"] == runtime.standard_data_dir(sys.platform, environment, str(home))
    assert Path(reply["data_dir"]).is_absolute()
    # Nothing is created, read into place or locked: both directories stay empty.
    assert list(home.iterdir()) == [] and list(cwd.iterdir()) == []


def test_describe_follows_an_absolute_data_home(tmp_path):
    if sys.platform in ("win32", "darwin"):
        pytest.skip("only the freedesktop location reads XDG_DATA_HOME")
    home, cwd, data = tmp_path / "home", tmp_path / "cwd", tmp_path / "data"
    for path in (home, cwd):
        path.mkdir()
    done = _run("describe", home=home, cwd=cwd, extra={"XDG_DATA_HOME": str(data)})
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["data_dir"] == str(data / "io.betteragent.dashboard" / "managed-central")
    assert not data.exists()


@pytest.mark.parametrize(("platform", "environment", "home", "expected"), [
    ("win32", {"LOCALAPPDATA": "C:\\Users\\person\\AppData\\Local"}, "C:\\Users\\person",
     "C:\\Users\\person\\AppData\\Local\\io.betteragent.dashboard\\managed-central"),
    ("win32", {"LOCALAPPDATA": "C:\\Users\\person\\AppData\\Local", "XDG_DATA_HOME": "/data"}, None,
     "C:\\Users\\person\\AppData\\Local\\io.betteragent.dashboard\\managed-central"),
    ("win32", {}, "C:\\Users\\person", None),
    ("win32", {"LOCALAPPDATA": ""}, "C:\\Users\\person", None),
    ("win32", {"LOCALAPPDATA": "AppData\\Local"}, "C:\\Users\\person", None),
    ("darwin", {}, "/Users/person",
     "/Users/person/Library/Application Support/io.betteragent.dashboard/managed-central"),
    ("darwin", {"XDG_DATA_HOME": "/data"}, "/Users/person",
     "/Users/person/Library/Application Support/io.betteragent.dashboard/managed-central"),
    ("darwin", {}, None, None),
    ("linux", {}, "/home/person", "/home/person/.local/share/io.betteragent.dashboard/managed-central"),
    ("linux", {"XDG_DATA_HOME": "/data"}, "/home/person", "/data/io.betteragent.dashboard/managed-central"),
    ("linux", {"XDG_DATA_HOME": "/data"}, None, "/data/io.betteragent.dashboard/managed-central"),
    ("linux", {"XDG_DATA_HOME": "relative/data"}, "/home/person",
     "/home/person/.local/share/io.betteragent.dashboard/managed-central"),
    ("linux", {"XDG_DATA_HOME": ""}, "/home/person",
     "/home/person/.local/share/io.betteragent.dashboard/managed-central"),
    ("linux", {}, None, None),
    ("linux", {}, "relative-home", None),
    ("freebsd14", {}, "/home/person", "/home/person/.local/share/io.betteragent.dashboard/managed-central"),
])
def test_standard_location_for_each_platform(platform, environment, home, expected):
    assert runtime.standard_data_dir(platform, environment, home) == expected


def test_unknown_location_uses_the_handled_failure_shape(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "standard_data_dir", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["runtime", "describe"])
    with pytest.raises(SystemExit) as exited:
        runtime.main()
    assert exited.value.code == 1
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    failure = json.loads(out)
    assert list(failure) == ["protocol", "error", "message", "errno", "winerror", "location"]
    assert failure["protocol"] == 1 and failure["error"] == "MANAGED_RUNTIME_UNAVAILABLE"


def test_describe_refuses_a_data_location(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["runtime", "describe", "--data-dir", str(tmp_path / "x")])
    with pytest.raises(SystemExit) as exited:
        runtime.main()
    assert exited.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "not allowed with describe" in captured.err
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize("command", OPERATIONS)
def test_operations_still_require_a_data_location(command, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["runtime", command])
    with pytest.raises(SystemExit) as exited:
        runtime.main()
    assert exited.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "the following arguments are required: --data-dir" in captured.err


def test_status_reply_is_unchanged(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["runtime", "status", "--data-dir", str(tmp_path / "absent")])
    runtime.main()
    assert capsys.readouterr().out == (
        '{"protocol": 1, "lifecycle": {"state": "running", "requested_at": null, "stopped_at": null}}\n')


def test_location_matches_the_desktop_application():
    config = json.loads((ROOT / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    assert runtime.DESKTOP_IDENTIFIER == config["identifier"]
    sources = {path: path.read_text(encoding="utf-8") for path in (ROOT / "desktop/src-tauri/src").rglob("*.rs")}
    names = {name for text in sources.values() for name in re.findall(r'data_dir: app_data\.join\("([^"]+)"\)', text)}
    assert names == {runtime.INSTALLATION_DIRECTORY}
    # The desktop application passes its local application data directory as app_data.
    prepared = [match for text in sources.values() for match in re.findall(
        r"Managed::prepare\(\s*&app\.path\(\)\.resource_dir\(\)\?,\s*&app\.path\(\)\.(\w+)\(\)\?", text)]
    assert prepared == ["app_local_data_dir"]


def test_console_scripts_match_the_updater_commands():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = set(project["project"]["scripts"])
    assert scripts == set(updater.COMMANDS) == set(installer.COMMANDS), (
        "Installed updaters accept exactly the entry names in updater.COMMANDS in a candidate's tool "
        "receipt and bin/ directory (docs/design/connector-updates.md). A new console script makes an "
        "interrupted candidate install unrecoverable and gets no stable path: extend the update "
        "contract first, or add a `batc` subcommand instead.")


def _batc():
    path = Path(sysconfig.get_path("scripts")) / ("batc.exe" if os.name == "nt" else "batc")
    assert path.is_file(), "install the project so that its console scripts exist"
    return str(path)


MODULE = (sys.executable, "-m", "bat_agent_connector.managed_runtime")


def _call(prefix, *args, env=None, cwd=None):
    return subprocess.run([*prefix, *args], capture_output=True, text=True, timeout=90,  # noqa: S603
                          check=False, env=env, cwd=cwd)


def _isolated(tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    env = {key: value for key, value in os.environ.items() if key not in ("XDG_DATA_HOME", "LOCALAPPDATA")}
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home / "AppData" / "Local"))
    return home, cwd, env


def test_batc_describe_equals_the_launcher_and_touches_nothing(tmp_path):
    home, cwd, env = _isolated(tmp_path)
    through = _call((_batc(), "managed-runtime"), "describe", env=env, cwd=cwd)
    direct = _call(MODULE, "describe", env=env, cwd=cwd)
    assert through.returncode == direct.returncode == 0, through.stderr
    assert through.stdout == direct.stdout and through.stdout.count("\n") == 1
    assert list(home.iterdir()) == [] and list(cwd.iterdir()) == []


@pytest.mark.parametrize("args", [
    ("describe", "--data-dir", "unused"),
    *[(command,) for command in OPERATIONS],
    ("unknown", "--data-dir", "unused"),
    (),
])
def test_batc_usage_errors_match_the_launcher(tmp_path, args):
    _, cwd, env = _isolated(tmp_path)
    through = _call((_batc(), "managed-runtime"), *args, env=env, cwd=cwd)
    direct = _call(MODULE, *args, env=env, cwd=cwd)
    assert through.returncode == direct.returncode == 2
    assert through.stdout == direct.stdout == ""
    assert through.stderr.split(": error: ", 1)[1] == direct.stderr.split(": error: ", 1)[1]
    assert list(cwd.iterdir()) == []


def test_batc_help_lists_the_launcher():
    done = _call((_batc(),), "--help")
    assert done.returncode == 0 and "managed-runtime" in done.stdout


def test_batc_operations_reply_like_the_launcher(tmp_path):
    root = str(tmp_path / "installed")
    batc = (_batc(), "managed-runtime")

    def both(*args, first=batc, second=MODULE):
        one, two = _call(first, *args, "--data-dir", root), _call(second, *args, "--data-dir", root)
        assert one.returncode == two.returncode, (one.stdout, one.stderr, two.stdout, two.stderr)
        return one, two

    try:
        launched, reused = both("ensure", first=MODULE, second=batc)
        assert launched.returncode == 0
        assert stable_launch(json.loads(launched.stdout)) == stable_launch(json.loads(reused.stdout))
        one, two = both("browser")
        assert one.returncode == 0
        replies = [json.loads(done.stdout) for done in (one, two)]
        assert [sorted(reply) for reply in replies] == [["handoff_file", "protocol"]] * 2
        one, two = both("status")
        assert one.returncode == 0 and one.stdout == two.stdout
        one, two = both("stop")
        assert one.returncode == 0 and json.loads(one.stdout)["stopped"] is True
        assert one.stdout == two.stdout
        for command in ("ensure", "browser", "status"):
            one, two = both(command)
            assert one.stdout == two.stdout and one.stderr == two.stderr
        one, two = both("serve")
        assert one.returncode == 1 and one.stdout == two.stdout == "" and one.stderr == two.stderr
        resumed, again = both("resume", first=batc, second=MODULE)
        assert resumed.returncode == 0
        assert stable_launch(json.loads(resumed.stdout)) == stable_launch(json.loads(again.stdout))
    finally:
        if (Path(root) / "state").is_dir() and runtime._running(Path(root)):
            runtime.stop(root)


def test_batc_detaches_a_service_that_outlives_it(tmp_path):
    batc = (_batc(), "managed-runtime")
    root = tmp_path / "installed"

    def call(*args):
        done = _call(batc, *args)
        assert done.stdout.count("\n") == 1, (done.stdout, done.stderr)
        return done.returncode, json.loads(done.stdout)

    code, launch = call("ensure", "--data-dir", str(root))
    try:
        assert code == 0, launch
        # The launcher has exited; the detached service keeps answering on its endpoint.
        time.sleep(0.5)
        caps = runtime._request(launch["endpoint"], "/api/v1/capabilities", token=launch["token"])
        assert caps["actor"] == launch["actor"]
        assert runtime._running(root)
        code, stopped = call("stop", "--data-dir", str(root))
        assert code == 0 and stopped["stopped"] is True, stopped
    finally:
        if (root / "state").is_dir() and runtime._running(root):
            runtime.stop(root)
    deadline = time.monotonic() + 30
    while runtime._running(root) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not runtime._running(root)
