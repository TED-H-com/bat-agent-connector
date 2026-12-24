"""Run a consumer's existing real-repository tests with the host's Git on this computer.

Importing ``here`` into a test module (it is autouse) changes how every daemon in that module's tests runs Git:
when a fixture installs its shell runner as ``ops.context["git_runner"]``, the daemon's hosts are configured with
``git = "local"`` and the daemon's own production ``HostGitRunner`` is installed instead. The fixture runner keeps
its switches (lost replies, hooks between phases, recorded scripts), but each script it would have run with
``sh -c`` is run by the production runner, which dispatches it to ``/bin/sh -c`` on this computer with the fixed
environment. Only Linux runs Git on this computer, so modules using this skip elsewhere.
"""
from __future__ import annotations

import contextvars
import dataclasses
import sys

import pytest

from bat_agent_connector import checkpoints, host_git, local_git, operations
from tests import test_checkpoints

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Git on this computer runs only on Linux")
_PRODUCTION = contextvars.ContextVar("production_run", default=None)


def on_this_computer(d):
    """Configure every host of daemon ``d`` with Git on this computer and build its production runner."""
    config = d.fleet.config
    for name, host in list(config.hosts.items()):
        config.hosts[name] = dataclasses.replace(host, git="local")
    runner = d._git_runner(config, {})
    assert all(runner.execution_binding(name)["transport"] == "local" for name in config.hosts)
    return runner


def through(fixture_runner, runner):
    """``runner`` runs every script; ``fixture_runner``'s switches still apply around each one."""
    production = runner.run

    async def run(host, script, timeout_s=None):
        token = _PRODUCTION.set(production)
        try:
            return await fixture_runner.run(host, script, timeout_s)
        finally:
            _PRODUCTION.reset(token)

    runner.run = run
    runner.fixture = fixture_runner
    return runner


class Here(dict):
    """An operation context whose installed Git runner always runs on this computer."""

    def __setitem__(self, key, value):
        daemon = self.get("daemon")
        if key == "git_runner" and value is not None and daemon is not None and not isinstance(
                value, host_git.HostGitRunner):
            value = through(value, on_this_computer(daemon))
        super().__setitem__(key, value)


def fixture_runner_classes():
    classes = [test_checkpoints.LocalRunner]
    merge = sys.modules.get("tests.test_worktree_merge_operations")
    if merge is not None:
        classes.append(merge.LocalRunner)
    return classes


@pytest.fixture(autouse=True)
def here(monkeypatch):
    """Every daemon built in this test runs Git on this computer; nothing starts the fixture shell or SSH."""
    local_git.readiness()  # off any event loop, as a daemon's start does before its first runner
    original_init = operations.OperationService.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.context = Here(self.context)

    monkeypatch.setattr(operations.OperationService, "__init__", init)
    for cls in fixture_runner_classes():
        def run(self, host, script, timeout_s=None, _original=cls.run):
            production = _PRODUCTION.get()
            if production is None:
                return _original(self, host, script, timeout_s)
            if isinstance(getattr(self, "scripts", None), list):
                self.scripts.append(script)
            return production(host, script, timeout_s)
        monkeypatch.setattr(cls, "run", run)
    started = []
    original_run = checkpoints._run

    async def recorded(argv, timeout_s=None, **kwargs):
        started.append(tuple(argv[:2]))
        return await original_run(argv, timeout_s, **kwargs)

    monkeypatch.setattr(checkpoints, "_run", recorded)
    yield started
    assert set(started) <= {("/bin/sh", "-c")}, set(started)
