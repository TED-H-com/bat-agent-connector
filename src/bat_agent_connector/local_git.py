"""Run a host's Git scripts on this computer (Linux), for hosts configured with ``git = "local"``.

The script is the ``-c`` argument of a non-login ``/bin/sh``, so a read-back can find it with ``ps``. Nothing from a
login shell or the Connector's own environment reaches it beyond a fixed list: no ``GIT_*``, no Python path, no
preload, no shell start-up file. Its working directory is ``/`` and its search path is fixed. The process group is
owned and killed on every exit (``_bounded.process_scope``).

Readiness is one bounded probe per process, kept in a cache keyed by platform and search path. Only a constructor's
worker thread or ``asyncio.to_thread`` runs it; reading the result never starts a process.
"""
from __future__ import annotations

import asyncio
import errno
import math
import os
import re
import sys
import threading

from . import checkpoints
from ._bounded import DEVNULL, PIPE, exchange, process_scope

SHELL = "/bin/sh"
PATH = "/usr/local/bin:/usr/bin:/bin"
# Addresses and sockets the host's Git credentials and proxies need; never a program or a search path.
PASSED = ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "TMPDIR",
          "DBUS_SESSION_BUS_ADDRESS", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
          "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")
FIXED = {"LC_ALL": "C", "LANG": "C", "PYTHONNOUSERSITE": "1", "GIT_TERMINAL_PROMPT": "0"}
GIT_MIN = (2, 32)
PYTHON_MIN = (3, 10)
TOOLS = ("awk", "cat", "comm", "dirname", "env", "find", "flock", "git", "grep", "head", "mkdir", "mv", "ps", "rm",
         "sed", "sort", "tail", "tr", "wc", "python3")
PROBE_TIMEOUT_S = 5.0
PROBE_LIMIT = 64 * 1024
_MARKER = "batc-local-git-probe"
PROBE = f"""# {_MARKER}
for t in {' '.join(TOOLS)}; do command -v "$t" >/dev/null 2>&1 || echo "missing $t"; done
v=$(git --version 2>/dev/null) && echo "git $v"
v=$(python3 -I -c 'import sys, fcntl, select, subprocess, tempfile; print("%d.%d" % sys.version_info[:2])' 2>/dev/null) \\
  && echo "python3 $v"
ps -o args= -p $$ 2>/dev/null | grep -q '{_MARKER}' && echo readback
echo end
"""
_SPAWN_MISSING = {errno.ENOENT, errno.EACCES, errno.ENOTDIR, errno.ENOEXEC}
_CACHE: dict[tuple[str, str], list[str]] = {}
_CACHE_LOCK = threading.Lock()


class ToolsMissing(Exception):
    """The shell itself could not be started; nothing ran."""

    def __init__(self, missing) -> None:
        self.missing = list(missing)
        super().__init__("missing " + ", ".join(self.missing))


def environment(source=None) -> dict[str, str]:
    source = os.environ if source is None else source
    return {**{name: source[name] for name in PASSED if name in source}, "PATH": PATH, **FIXED}


def deadline(timeout_s) -> float:
    if timeout_s is None:
        return checkpoints.GIT_TIMEOUT_S
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s)
            or timeout_s <= 0):
        raise ValueError(f"a local Git script needs a positive finite deadline, not {timeout_s!r}")
    return float(timeout_s)


def _spawn_refusal(exc: OSError) -> Exception | None:
    if exc.errno == errno.E2BIG:
        return checkpoints.GitCommandFailed("local git script exceeds the argument limit")
    if exc.errno in _SPAWN_MISSING:
        return ToolsMissing(["sh"])
    return None


class LocalGitRunner:
    """Run one fixed script with ``/bin/sh -c`` on this computer."""

    async def run(self, script: str, timeout_s: float | None = None) -> str:
        limit = deadline(timeout_s)
        try:
            return await checkpoints._run((SHELL, "-c", script), limit, env=environment(), cwd="/", stdin=DEVNULL)
        except OSError as exc:
            # These errors come from starting the shell, before any script line ran.
            refusal = _spawn_refusal(exc)
            if refusal is None:
                raise
            raise refusal from None


def parse(out: str) -> list[str]:
    """Missing helper names from the probe's output; ["probe"] when it did not finish."""
    lines = out.splitlines()
    if not lines or lines[-1] != "end":
        return ["probe"]
    missing, git, python, readback = set(), None, None, False
    for line in lines[:-1]:
        word, _, rest = line.partition(" ")
        if word == "missing":
            missing.add(rest)
        elif word == "git":
            found = re.match(r"git version (\d+)\.(\d+)", rest)
            git = (int(found[1]), int(found[2])) if found else None
        elif word == "python3":
            found = re.fullmatch(r"(\d+)\.(\d+)", rest)
            python = (int(found[1]), int(found[2])) if found else None
        elif line == "readback":
            readback = True
    missing.discard("git")
    missing.discard("python3")
    if git is None or git < GIT_MIN:
        missing.add(f"git>={GIT_MIN[0]}.{GIT_MIN[1]}")
    if python is None or python < PYTHON_MIN:
        missing.add(f"python3>={PYTHON_MIN[0]}.{PYTHON_MIN[1]}")
    if not readback:
        missing.add("ps")
    return sorted(missing)


async def probe() -> list[str]:
    try:
        async with process_scope((SHELL, "-c", PROBE), stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL, cwd="/",
                                 env=environment()) as proc:
            _, out, _ = await exchange(proc, timeout_s=PROBE_TIMEOUT_S, stdout_limit=PROBE_LIMIT, stderr_limit=None)
    except OSError as exc:
        return ["sh"] if exc.errno in _SPAWN_MISSING else ["probe"]
    except (asyncio.TimeoutError, ValueError):
        return ["probe"]
    return parse(out.decode(errors="replace"))


def readiness(*, refresh: bool = False) -> list[str]:
    """Missing helper names, [] when ready. Probes once per process (again on refresh); never on the event loop."""
    key = (sys.platform, PATH)
    with _CACHE_LOCK:
        if refresh or key not in _CACHE:
            _CACHE[key] = asyncio.run(probe())
        return list(_CACHE[key])


def cached() -> list[str] | None:
    """The last probe result, without probing."""
    found = _CACHE.get((sys.platform, PATH))
    return None if found is None else list(found)
